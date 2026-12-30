"""Директорский журнал заказов. Суммы и версия записи приходят из базы."""

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests
import streamlit as st

_Secret = Callable[[str], str]
_Row = dict[str, Any]
_PAGE = 20
_LABELS = {
    "payment": "Оплата от клиента",
    "payout": "Выплата партнёру",
    "refund": "Возврат клиенту",
}
_CONFIRMATIONS = {
    "payment": "Подтверждаю, что деньги уже поступили от клиента.",
    "payout": "Подтверждаю, что лично перевела эти деньги партнёру.",
    "refund": "Подтверждаю, что деньги уже возвращены клиенту.",
}
_ERRORS = {
    "conflict": "Данные изменились. Обновите список и проверьте историю.",
    "excess": "Сумма превышает доступный остаток. Проверьте сумму и историю.",
    "invalid": "Проверьте вид операции, сумму и номер квитанции.",
}
_BERLIN = ZoneInfo("Europe/Berlin")


def _amount(raw: str) -> int:
    """Разрешаем запятую или точку. Ни округления ввода, ни двоичных дробей."""
    match = re.fullmatch(r"([0-9]{1,7})(?:[,.]([0-9]{1,2}))?", raw.strip())
    if not match:
        raise ValueError
    cents = int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))
    if not 1 <= cents <= 100_000_000:
        raise ValueError
    return cents


def _eur(cents: int) -> str:
    value = abs(cents)
    euros = f"{value // 100:,}".replace(",", " ")
    return f"{'−' if cents < 0 else ''}{euros},{value % 100:02d} €"


def _date(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(_BERLIN).strftime("%d.%m.%Y в %H:%M")


def _text(value: str | None) -> str:
    # Не вставлять присланные строки в Markdown или в подписи виджетов.
    return re.sub(r"[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", " ", value or "")


def _rpc(secret: _Secret, method: str, payload: _Row) -> Any:
    url = secret("SUPABASE_URL").strip().rstrip("/")
    key = secret("SUPABASE_SECRET_KEY").strip()
    if not re.fullmatch(r"https://[a-z0-9-]+\.supabase\.co", url) or not key:
        raise ValueError
    reply = requests.post(
        f"{url}/rest/v1/rpc/{method}",
        headers={"apikey": key, "Content-Type": "application/json"},
        json=payload, timeout=(5, 15), allow_redirects=False,
    )
    if reply.status_code != 200:
        raise ValueError
    return reply.json()


def _write(secret: _Secret, method: str, args: _Row, prefix: str) -> None:
    try:
        # При таймауте не делаем автоматических повторов финансовых операций.
        result = _rpc(secret, method, args)["result"]
    except (requests.exceptions.RequestException, ValueError, KeyError, TypeError):
        st.error("Нет подтверждения записи. Обновите список и сверьте историю. "
                 "При повторе используйте тот же номер квитанции.")
        return
    if result in ("ok", "duplicate"):
        if result == "duplicate":
            message = "Такая пометка уже использована. Проверьте историю. Второй записи нет."
        elif method == "aw_site_test_clear":
            message = "Пробная заявка удалена."
        else:
            message = "Операция записана. Остаток обновлён."
        st.session_state[prefix + "notice"] = (result, message)
        st.rerun()
    else:
        st.warning(_ERRORS.get(str(result), "Обновите список и проверьте данные заявки."))


def _entry(secret: _Secret, director: int, row: _Row, prefix: str) -> None:
    number, revision, test = row["number"], row["revision"], row["test"]
    # Старая кнопка в другой вкладке не должна записать сумму на новой версии.
    key = f"{prefix}{number}_{revision}_"
    base = {"p_director": director, "p_number": number, "p_revision": revision}
    if test:
        st.info("Пробная заявка. Все суммы условные и не входят в реальные выплаты.")
    else:
        st.caption("Здесь фиксируются уже проведённые операции. Сайт не переводит деньги.")
    kind = st.radio("Что вы хотите записать?", list(_LABELS),
                    format_func=_LABELS.__getitem__, key=key + "kind")
    with st.form(key + kind):
        amount = st.text_input("Сумма в евро", placeholder="Например, 50,00", max_chars=12)
        reference = st.text_input("Номер квитанции или уникальная пометка",
                                  max_chars=80, placeholder="Например, заказ-42-взнос-1")
        st.caption("От 3 до 80 символов. Не вводите банковские реквизиты. "
                   "Для каждого нового платежа нужна отдельная пометка.")
        checked = st.checkbox("Подтверждаю пробную операцию." if test else _CONFIRMATIONS[kind])
        save = st.form_submit_button("Записать пробную операцию" if test else "Записать операцию")
    if save:
        ref = reference.strip()
        try:
            cents = _amount(amount)
        except ValueError:
            st.warning("Укажите сумму от 0,01 до 1 000 000,00 € без пробелов, не более двух знаков после запятой.")
        else:
            if not 3 <= len(ref) <= 80 or not ref.isprintable():
                st.warning("Введите номер квитанции или уникальную пометку от 3 до 80 символов.")
            elif not checked:
                st.warning("Для записи поставьте галочку подтверждения.")
            else:
                _write(secret, "aw_site_record", {
                    **base, "p_kind": kind, "p_cents": cents, "p_ref": ref, "p_test": test,
                }, prefix)
    if test:
        with st.form(key + "clear"):
            confirm = st.checkbox(f"Удалить пробную заявку № {number} вместе с её тестовыми записями")
            remove = st.form_submit_button("Удалить пробную заявку")
        if remove:
            if confirm:
                _write(secret, "aw_site_test_clear", base, prefix)
            else:
                st.warning("Подтвердите удаление пробной заявки галочкой.")


def _card(secret: _Secret, director: int, row: _Row, prefix: str) -> None:
    num = row["number"]
    amount_due = row["commission_cents"] - row["settled_cents"]
    test = row["test"]
    with st.container(border=True):
        st.markdown(f"#### {'Пробная заявка' if test else 'Заявка'} № {num}")
        st.caption(_date(row["created_at"]) + " · Берлин · " + (
            "Уведомление в Telegram отправлено" if row["notified"]
            else "Доставка в Telegram пока не подтверждена"))
        st.text("Партнёр — " + _text(row["partner_name"]))
        st.text("Сайт — " + _text(row["domain"]))
        st.text("Клиент — " + _text(row["client_name"]))
        st.text("Связь — " + _text(row["contact"]))
        if row.get("message"):
            st.text("Сообщение клиента")
            st.text(_text(row["message"]))
        # Начисления и учёт возвратов едины для всех партнёров на сервере.
        st.text("Получено с учётом возвратов — " + _eur(row["paid_cents"]))
        st.text("Партнёру 20% — " + _eur(row["commission_cents"]))
        st.text("Уже выплачено — " + _eur(row["settled_cents"]))
        label = "Переплата партнёру" if amount_due < 0 else "Осталось выплатить"
        st.markdown(f"**{'Условно · ' if test else ''}{label} — {_eur(abs(amount_due))}**")
        if st.checkbox("История и запись операций", key=f"{prefix}edit_{num}"):
            events = row.get("events") or []
            if not events:
                st.caption("По этой заявке ещё нет записей.")
            for event in events:
                st.text(f"{_date(event['created_at'])} · {_LABELS[event['kind']]} · "
                        f"{_eur(event['cents'])} · {_text(event['ref'])}")
            _entry(secret, director, row, prefix)


def render_site_orders(telegram_id: int | str, secret: _Secret, is_owner: Callable[[int], bool]) -> None:
    """Проверяем обе привязки при каждом действии, включая повторный запуск формы."""
    try:
        key = str(telegram_id)
        if (not re.fullmatch(r"[1-9][0-9]{0,18}", key)
                or key != secret("AGENCY_ORDERS_DIRECTOR_ID").strip()
                or not is_owner(int(key))):
            st.error("Журнал заявок доступен только директору.")
            return
        director = int(key)
    except Exception:
        st.error("Не удалось проверить доступ. Попробуйте позже.")
        return
    st.markdown("### Заявки на сайты")
    st.caption("Здесь видно, кто привёл клиента. Каждому партнёру положено 20% "
               "от полученных оплат с учётом возвратов. Деньги вы переводите сами.")
    root = f"agency_orders_{director}_"
    st.caption("В Telegram приходят номер заявки, имя партнёра и сайт. "
               "Контакты клиента видны здесь. Для проверки включите «Пробные заявки».")
    # Ссылка меняет только начальный фильтр и никогда не даёт прав директора.
    trial_link = st.query_params.get("site_order_mode") == "test"
    test = st.checkbox("Пробные заявки", value=trial_link, key=root + ("trial_link" if trial_link else "test"))
    prefix = root + ("trial_" if test else "live_")
    page = prefix + "offset"
    if st.button("Обновить список", key=prefix + "refresh"):
        st.session_state[page] = 0
    offset = st.session_state.get(page, 0)
    try:
        # Не кешируем сведения о клиентах и платежах между сеансами.
        rows = _rpc(secret, "aw_site_orders", {
            "p_director": director, "p_test": test, "p_offset": offset,
        })
        if not isinstance(rows, list) or not all(
            isinstance(row, dict) and row.get("test") is test
            and type(row.get("number")) is int and type(row.get("revision")) is int
            for row in rows
        ):
            raise ValueError
        notice = st.session_state.pop(prefix + "notice", None)
        if notice:
            (st.success if notice[0] == "ok" else st.warning)(notice[1])
        if not rows:
            st.info("Здесь пока нет заявок." if not offset else "Это конец списка.")
        for row in rows:
            _card(secret, director, row, prefix)
        if offset and st.button("← Более новые", key=prefix + "back"):
            st.session_state[page] = max(0, offset - _PAGE)
            st.rerun()
        if len(rows) == _PAGE and st.button("Более ранние →", key=prefix + "next"):
            st.session_state[page] = offset + _PAGE
            st.rerun()
    except (requests.exceptions.RequestException, TypeError, KeyError, ValueError, OverflowError):
        st.error("Не удалось получить заявки. Нажмите «Обновить список» через минуту.")
