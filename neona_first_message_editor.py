"""Owner-controlled first outreach for candidates from the selected Telegram source."""
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

import requests
import streamlit as st
from telethon import TelegramClient
from telethon.sessions import StringSession

import telegram_scout_worker as storage
from neonia_pilot_daily import TASK_TABLE, _find_telegram_wait, _save_telegram_wait, TelegramSearchPaused
from telethon.errors import FloodWaitError
from datetime import datetime, timezone


def claim(owner_id, contact_id, action, fingerprint=""):
    """A lost response must not trigger a repeat model call or send."""
    operation = str(uuid5(NAMESPACE_URL, f"agency-w:neona:{owner_id}:{contact_id}:{action}:{fingerprint}"))
    if not storage._sb_post(TASK_TABLE, {
        "id": operation, "owner_telegram_id": owner_id, "task_kind": "neona_first_message_action",
        "assignment": "Действие с первым сообщением Неоны", "status": "В работе",
        "result": {"action": action, "contact_id": contact_id},
    }, prefer="resolution=ignore-duplicates,return=representation"):
        raise RuntimeError("Это действие уже запускалось. Повторный запрос заблокирован.")


async def private_history(owner_id, contact, *, after=0):
    """Read only one exact peer, with no view receipts or Telegram sends."""
    _find_telegram_wait(owner_id, datetime.now(timezone.utc))
    from telegram_stories_ui import _load_session, _api_credentials

    client = TelegramClient(StringSession(_load_session(owner_id)), *_api_credentials(),
                            receive_updates=False, flood_sleep_threshold=0, request_retries=0,
                            connection_retries=0, auto_reconnect=False)
    try:
        await client.connect()
        account = await client.get_me()
        peer = await client.get_entity(contact["username"])
        if account.id != owner_id or peer.id != int(contact["telegram_id"]):
            raise RuntimeError("Telegram не подтвердил нужный кабинет и контакт.")
        messages = [m async for m in client.iter_messages(peer, limit=8, min_id=after,
                                                          reverse=bool(after))]
        if not after:
            messages.reverse()
        return [{"id": m.id, "text": m.raw_text.strip()[:500], "outgoing": bool(m.out)}
                for m in messages if m.raw_text and (not after or not m.out)]
    except FloodWaitError as exc:
        _save_telegram_wait(owner_id, exc.seconds)
        raise TelegramSearchPaused("Telegram временно приостановил чтение переписки.") from exc
    finally:
        await client.disconnect()


def render_editor(owner_id, contact_id, draft, save, revise, transcribe, send):
    key = f"neona_chat_first_{owner_id}_{contact_id}_{draft.get('revision', 1)}"
    prev = st.session_state.pop(key + "_notice", "")
    if prev:
        st.success(prev)

    def save_manual():
        text = st.session_state[key].strip()
        if text and text != draft["message"]:
            try:
                save(text, new_revision=False)
            except Exception:
                st.session_state[key + "_error"] = "Не удалось подтвердить сохранение черновика."

    message = st.text_area("Первое сообщение Неоны", value=draft["message"], key=key,
                           height=160, max_chars=3500, on_change=save_manual,
                           disabled=bool(draft.get("sent")))
    error = st.session_state.pop(key + "_error", "")
    if error:
        st.error(error)
    if draft.get("sent"):
        st.success("Сообщение отправлено владельцем.")
        return
    instruction = st.text_area("Что необходимо изменить?", key=key + "_instruction", max_chars=1600)
    audio = st.audio_input("Голосовое указание", key=key + "_audio")
    if st.button("Изменить сообщение", key=key + "_revise", disabled=not (instruction.strip() or audio)):
        payload = audio.getvalue() if audio else b""
        if len(payload) > 2_500_000:
            st.warning("Запишите более короткое голосовое указание.")
            return
        if not message.strip():
            st.warning("Исходное сообщение пусто.")
            return
        try:
            fingerprint = sha256((message + "\n" + instruction).encode() + payload).hexdigest()
            claim(owner_id, contact_id, "revise", fingerprint)
            spoken = transcribe(payload, audio.type) if payload else ""
            if payload and not spoken.strip():
                raise RuntimeError("Не удалось распознать голосовое указание.")
            updated = revise(message, "\n".join(filter(None, (instruction.strip(), spoken.strip()))))
            revision = save(updated, new_revision=True)
            st.session_state[f"neona_chat_first_{owner_id}_{contact_id}_{revision}_notice"] = "Изменение сохранено."
            st.rerun()
        except (RuntimeError, ValueError, requests.RequestException) as exc:
            st.warning(str(exc) if isinstance(exc, (RuntimeError, ValueError)) else "Сервис корректировки не подтвердил результат.")
    if st.button("Отправить сообщение", key=key + "_send", type="primary", disabled=not message.strip()):
        try:
            send(message.strip())
        except RuntimeError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Отправка не подтверждена. Проверьте Telegram перед повтором.")
