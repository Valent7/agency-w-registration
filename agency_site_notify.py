"""Доставка заявок на сайт директору. Не обрабатывает деньги или контакты клиента."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

import requests


_POLL_SECONDS = 40
_CABINET = "https://agency-w-web.onrender.com/?site_orders=1"
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_State = Literal["sent", "retry", "uncertain"]


@dataclass(frozen=True)
class _Settings:
    director: int
    url: str
    key: str = field(repr=False)
    tokens: tuple[str, ...] = field(repr=False)

    @classmethod
    def load(cls) -> _Settings:
        # Идентификатор получателя не берём ни из формы, ни из текста заявки.
        director = os.environ.get("AGENCY_ORDERS_DIRECTOR_ID", "").strip()
        url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
        key = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
        bots = (os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
                os.environ.get("AGENCY_W_PUBLISHER_BOT_TOKEN", "").strip())
        if (not re.fullmatch(r"[1-9][0-9]{0,17}", director)
                or not re.fullmatch(r"https://[a-z0-9-]+\.supabase\.co", url)
                or not key or not bots[0]
                or any(not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", x) for x in bots if x)):
            raise ValueError("configuration")
        return cls(int(director), url, key, tuple(dict.fromkeys(x for x in bots if x)))


def _rpc(cfg: _Settings, rpc: str, **fields: Any) -> Any:
    response = requests.post(
        f"{cfg.url}/rest/v1/rpc/{rpc}",
        headers={"apikey": cfg.key, "Content-Type": "application/json"},
        json={"p_director": cfg.director, **fields}, timeout=(4, 12), allow_redirects=False,
    )
    if response.status_code != 200:
        raise RuntimeError("database")
    return response.json()


def _message(row: dict[str, Any]) -> str:
    name = row["partner_name"]
    domain = row["domain"]
    if not isinstance(name, str) or not isinstance(domain, str) or type(row["test"]) is not bool:
        raise ValueError("notice")
    # Только подпись партнёра и домен. Запрошенные в форме контакты сюда не попадают.
    name = " ".join("".join(c if c.isalpha() or c in ".-'’" else " " for c in name).split())[:80]
    domain = domain.strip().lower()
    if not name or len(domain) > 253 or not _DOMAIN.fullmatch(domain):
        raise ValueError("source")
    url = _CABINET + ("&site_order_mode=test" if row["test"] else "")
    header = "ПРОБА · Без начислений и выплат.\n" if row["test"] else ""
    terms = ("Условия после запуска — 20 % с поступившей оплаты."
             if row["test"] else "20 % с поступившей оплаты.")
    return (
        f"{header}Новая заявка на сайт № {row['number']}\n"
        f"Партнёр — {name}\nСайт — {domain}\n"
        f"{terms}\nПодробности в Агентстве W → Заявки на сайты\n{url}"
    )


def _send(cfg: _Settings, text: str) -> tuple[_State, int]:
    for token in cfg.tokens:
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": cfg.director, "text": text,
                      "link_preview_options": {"is_disabled": True}},
                timeout=(4, 12), allow_redirects=False,
            )
            data = response.json()
            status = response.status_code
            if (status == 200 and data.get("ok") is True
                    and data["result"]["chat"]["id"] == cfg.director):
                return "sent", 0
            # При потере ответа сообщение уже могло дойти. Не дублируем.
            if data.get("ok") is not False or data.get("error_code") != status:
                return "uncertain", 0
            reason = str(data.get("description", "")).lower()
            if status == 429:
                delay = data.get("parameters", {}).get("retry_after", 0)
                return "retry", delay if type(delay) is int else 0
            # Только явный отказ именно этому боту позволяет попробовать второй.
            if (status == 401 or (status == 400 and "chat not found" in reason)
                    or (status == 403 and ("bot was blocked" in reason
                                           or "bot can't initiate conversation" in reason
                                           or "bot is blocked" in reason))):
                continue
            return ("retry" if 400 <= status < 500 else "uncertain"), 0
        except Exception:
            # Тексты сетевых исключений могут содержать адрес с токеном.
            return "uncertain", 0
    return "retry", 0


def process_one(cfg: _Settings) -> int:
    """Обработать одну бронь очереди. Не повторять sendMessage при потере подтверждения."""
    row = _rpc(cfg, "aw_site_notice_next")
    if not row:
        return 0
    number = row["number"]
    if type(number) is not int or number < 1:
        raise ValueError("number")
    lease = str(UUID(row["lease"]))
    try:
        text = _message(row)
    except (ValueError, KeyError, TypeError):
        state, delay = "uncertain", 0
    else:
        state, delay = _send(cfg, text)
    # Повторить можно только фиксацию исхода с прежней бронью, не саму доставку.
    for _ in range(2):
        try:
            accepted = _rpc(cfg, "aw_site_notice_done", p_number=number, p_lease=lease, p_state=state)
            print("AW_SITE_NOTICE", number, state if accepted is True else "lease_closed", flush=True)
            return delay
        except Exception:
            continue
    print("AW_SITE_NOTICE", number, "ack_unknown", flush=True)
    return delay


def run_forever() -> None:
    """Автономно от сессий Streamlit. Сбой канала не прерывает работу кабинета."""
    ready = False
    while True:
        delay = 0
        try:
            delay = process_one(_Settings.load())
            if not ready:
                print("AW_SITE_NOTICE ready", "standalone" if __name__ == "__main__" else "session", flush=True)
                ready = True
        except Exception:
            ready = False
            print("AW_SITE_NOTICE unavailable", flush=True)
        time.sleep(max(_POLL_SECONDS, delay))


if __name__ == "__main__":
    run_forever()
