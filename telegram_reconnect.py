"""Partner's own work account only. The site login is independent of this panel."""
import asyncio
import base64
import hashlib
import io
import re
import time
from types import SimpleNamespace

import streamlit as st
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError, PasswordHashInvalidError, PhoneCodeExpiredError,
    PhoneCodeInvalidError, PhoneNumberInvalidError, SessionPasswordNeededError,
)
from telethon.sessions import StringSession


def normalize_phone(value):
    phone = re.sub(r"[\s()\-]", "", value)
    if phone.startswith("00"):
        phone = "+" + phone[2:]
    if not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone):
        raise ValueError
    return phone


def _fingerprint(value):
    return hashlib.sha256(value.encode()).digest()


def _qr_image(url):
    # Keep Telegram's short-lived QR token in this browser session. No public image host.
    import qrcode
    stream = io.BytesIO()
    qrcode.make(url, box_size=7, border=4).save(stream, format="PNG")
    return "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode("ascii")


async def _scan(uid, api, draw):
    client = TelegramClient(StringSession(), *api.credentials(), device_model="Agency W",
                            connection_retries=1, request_retries=1, flood_sleep_threshold=0)
    try:
        await client.connect()
        login = await client.qr_login()
        image = _qr_image(login.url)
        try:
            # Install Telegram's update handler before displaying the image.
            waiting = asyncio.create_task(login.wait())
            try:
                await asyncio.sleep(0)
                draw(image)
                user = await waiting
            finally:
                if not waiting.done():
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
        except SessionPasswordNeededError:
            return dict(needs_password=True, pending_session=api.encrypt(client.session.save()))
        if not user or int(user.id) != uid:
            if user:
                await client.log_out()  # only this brand new, mismatched QR session
            return dict(mismatch=True)
        return dict(telegram_id=uid, session_string=client.session.save())
    finally:
        await client.disconnect()


def _remaining(flow):
    return max(0, int(flow.get("until", 0)) - int(time.time()))


def _pause(flow, seconds):
    flow["until"] = max(flow.get("until", 0), int(time.time()) + max(1, int(seconds or 60)))


def _reset(flow, step="home"):
    deadline = flow.get("until", 0)
    blocked = flow.get("blocked", False) and _remaining(flow) > 0
    verified = flow.get("verified")
    revision = flow.get("revision", 0) + 1
    flow.clear()
    flow.update(step=step, until=deadline, revision=revision, verified=verified, blocked=blocked)


def _remember_code(flow, result, phone):
    if result.get("needs_password") and result.get("pending_session"):
        _reset(flow, "password")
        flow.update(pending=result["pending_session"], expires=time.time()+300)
        return
    if not result.get("pending_session") or not result.get("phone_code_hash"):
        raise ValueError("Missing Telegram login attempt")
    flow.update(step="code", phone=phone, pending=result["pending_session"], blocked=False,
                code_hash=result["phone_code_hash"], delivery=result.get("delivery_type"),
                next_type=result.get("next_type"), revision=flow.get("revision", 0)+1)
    _pause(flow, result.get("timeout"))


def _finish(uid, api, flow, result):
    if result.get("needs_password"):
        if not result.get("pending_session"):
            raise ValueError("Missing second factor")
        _reset(flow, "password")
        flow.update(pending=result["pending_session"], expires=time.time()+300)
        return
    if result.get("mismatch") or int(result.get("telegram_id") or 0) != uid:
        _reset(flow, "phone")
        flow["error"] = "Это другой аккаунт. Выберите тот, с которым вы вошли в кабинет."
        return
    raw = result.get("session_string")
    if not raw:
        raise ValueError("Missing new session")
    _reset(flow, "save")
    flow.update(pending=api.encrypt(raw), expires=time.time()+300)
    _save(uid, api, flow)


def _save(uid, api, flow):
    # On a transient database failure retry only storage, never request another code.
    if flow["step"] != "save" or flow["expires"] <= time.time():
        _reset(flow)
        flow["error"] = "Подтверждение устарело. Подключите Telegram ещё раз."
        return
    try:
        raw = api.decrypt(flow["pending"])
        if not raw or api.save(uid, raw) is not True:
            raise RuntimeError
        if api.load(uid) != raw:
            raise RuntimeError
    except Exception:
        flow["error"] = "Не удалось проверить сохранение. Повторите сохранение без нового кода."
        return
    _reset(flow)
    flow["verified"] = _fingerprint(raw)
    flow["success"] = True


def _action(api, flow, operation):
    try:
        operation()
    except PhoneNumberInvalidError:
        flow["error"] = "Проверьте номер вместе с кодом страны."
    except PhoneCodeInvalidError:
        flow["error"] = "Код не подошёл. Введите последний код, полученный для этого входа."
    except PhoneCodeExpiredError:
        _reset(flow, "phone")
        flow["error"] = "Срок действия кода истёк. Запросите новый код."
    except PasswordHashInvalidError:
        flow["error"] = "Пароль не подошёл. Проверьте раскладку клавиатуры."
    except FloodWaitError as exc:
        _pause(flow, exc.seconds)
        flow["blocked"] = True
        flow["error"] = "Telegram ограничил попытки. Дождитесь окончания паузы."
    except asyncio.TimeoutError:
        if flow.get("requesting"):
            _pause(flow, 60)
        flow["error"] = "Время ожидания вышло. Повторите попытку или выберите вход по номеру."
    except Exception as exc:
        if api.unavailable(exc):
            flow["next_type"] = ""
            _pause(flow, 60)
            flow["error"] = "Сейчас Telegram не может выслать ещё один код. Проверьте последний код."
        else:
            flow["error"] = "Не удалось завершить подключение. Проверьте связь и попробуйте позже."
    flow.pop("requesting", None)
    st.rerun()


def _run(coro, timeout=40):
    async def bounded():
        return await asyncio.wait_for(coro, timeout)
    return asyncio.run(bounded())


def _open_qr(uid, api, flow):
    st.write("В Telegram на телефоне откройте «Настройки» → «Устройства» → «Подключить устройство».")
    st.caption("Наведите камеру из Telegram на этот код. Подтвердите вход в свой кабинет. Не пересылайте изображение.")
    place = st.empty()

    def draw(src):
        place.html(f'<img width="245" style="max-width:100%" alt="QR-код входа в Telegram" src="{src}">')

    try:
        result = _run(_scan(uid, api, draw), 65)
    finally:
        place.empty()
    _finish(uid, api, flow, result)


def _phone(uid, api, flow, key):
    st.caption("Если кабинет открыт на телефоне, введите номер. Если на компьютере, можно войти по QR-коду.")
    with st.form(key+"phone"):
        number = st.text_input("Номер телефона с кодом страны", placeholder="+7… или +49…",
                               autocomplete="tel", max_chars=32)
        request = st.form_submit_button("Получить код", type="primary", use_container_width=True)
    if request:
        try:
            phone = normalize_phone(number)
        except ValueError:
            st.warning("Начните номер со знака + и кода страны.")
        else:
            flow["requesting"] = True
            _action(api, flow, lambda: _remember_code(flow, _run(api.request(phone)), phone))
    if st.button("Показать QR-код для входа с компьютера", key=key+"qr", use_container_width=True):
        _action(api, flow, lambda: _open_qr(uid, api, flow))


def _code(uid, api, flow, key):
    route = api.delivery(flow["delivery"])
    st.info(route[:1].upper() + route[1:] + ".")
    st.caption("Введите код для номера •••• " + flow["phone"][-4:] +
               ". Если код пришёл в Telegram, откройте служебный чат Telegram и вернитесь сюда.")
    with st.form(key+"code", clear_on_submit=True):
        value = st.text_input("Код подтверждения", type="password", autocomplete="one-time-code", max_chars=32)
        ok = st.form_submit_button("Подтвердить код", type="primary", use_container_width=True)
    if ok:
        code = value.strip()
        if code:
            _action(api, flow, lambda: _finish(uid, api, flow, _run(
                api.code(flow["phone"], code, flow["pending"], flow["code_hash"]))))
        else:
            st.warning("Введите код из сообщения.")
    if flow.get("next_type"):
        if _remaining(flow):
            _wait(flow, key)
        elif st.button("Код не пришёл. Запросить ещё раз", key=key+"again", use_container_width=True):
            _action(api, flow, lambda: _remember_code(flow, _run(
                api.resend(flow["phone"], flow["pending"], flow["code_hash"])), flow["phone"]))


def _password(uid, api, flow, key):
    st.caption("Telegram запросил пароль двухэтапной защиты. Это ваш облачный пароль Telegram.")
    with st.form(key+"password", clear_on_submit=True):
        value = st.text_input("Пароль Telegram", type="password", autocomplete="off")
        ok = st.form_submit_button("Завершить подключение", type="primary", use_container_width=True)
    if ok:
        if value:
            _action(api, flow, lambda: _finish(uid, api, flow, _run(api.password(flow["pending"], value))))
        else:
            st.warning("Введите пароль двухэтапной защиты.")


def _wait(flow, key):
    st.caption(f"Следующий запрос доступен через {_remaining(flow)} сек.")
    if st.button("Проверить время ожидания", key=key+"timer"):
        st.rerun()


def render_work_telegram(uid, **callbacks):
    uid = int(uid)
    api = SimpleNamespace(**callbacks)
    flow = st.session_state.setdefault(f"work_telegram_{uid}", {"step":"home"})
    if flow.get("expires") and time.time() >= flow["expires"]:
        _reset(flow)
        flow["error"] = "Время подтверждения истекло. Начните заново."
    key = f"work_tg_{uid}_{flow.get('revision',0)}_"
    with st.container(border=True):
        st.markdown("#### Рабочий Telegram")
        if flow.get("error"):
            st.warning(flow.pop("error"))
        if flow["step"] == "home":
            try:
                saved = api.load(uid)
            except Exception:
                st.warning("Не удалось проверить запись Telegram. Остальные разделы кабинета доступны.")
                if st.button("Проверить ещё раз", key=key+"reload"):
                    st.rerun()
                return False
            verified = bool(saved and flow.get("verified") == _fingerprint(saved))
            if verified and flow.pop("success", False):
                st.success("Telegram подтвердил ваш аккаунт. Подключение сохранено.")
                st.caption("Неона проверит подключение автоматически. Это может занять несколько минут.")
            elif saved:
                st.caption("Подключение сохранено. Если Неона перестала отвечать, подключите Telegram заново.")
            else:
                st.caption("Подключите Telegram для работы Неоны и Неонии.")
            title = "Подключить Telegram заново" if saved else "Подключить Telegram"
            if st.button(title, key=key+"open", use_container_width=True):
                _reset(flow, "phone")
                st.rerun()
            return verified
        st.caption("Подключайте только свой аккаунт. Никому не пересылайте код или пароль.")
        if _remaining(flow) and (flow["step"] == "phone" or flow.get("blocked")):
            _wait(flow, key)
        elif flow["step"] == "phone":
            _phone(uid, api, flow, key)
        elif flow["step"] == "code":
            _code(uid, api, flow, key)
        elif flow["step"] == "password":
            _password(uid, api, flow, key)
        elif flow["step"] == "save":
            if st.button("Повторить сохранение", key=key+"save", type="primary"):
                _save(uid, api, flow)
                st.rerun()
        if flow["step"] in {"password","code"} and st.button("Изменить номер", key=key+"number"):
            _reset(flow, "phone")
            st.rerun()
        if st.button("Отменить", key=key+"cancel"):
            _reset(flow)
            st.rerun()
    return False
