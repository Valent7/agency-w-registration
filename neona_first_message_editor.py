"""Owner-controlled first outreach for candidates from the selected Telegram source."""
from hashlib import sha256
import json
import os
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


def _record(owner_id, scope, contact_id=0):
    record_id = str(uuid5(NAMESPACE_URL, f"agency-w:neona:{scope}:{owner_id}:{contact_id}"))
    return {"id": f"eq.{record_id}", "owner_telegram_id": f"eq.{owner_id}",
            "task_kind": f"eq.{scope}"}


def _get(filters):
    rows = storage._sb_get(TASK_TABLE, {**filters, "limit": 1})
    return rows[0]["result"] if rows else None


def _insert(filters, title, result):
    return storage._sb_post(TASK_TABLE, {
        **{key: int(value[3:]) if key == "owner_telegram_id" else value[3:]
           for key, value in filters.items()},
        "assignment": title, "status": "В работе", "result": result,
    }, prefer="resolution=ignore-duplicates,return=representation")


def _digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def read_wishes(owner_id):
    row = _get(_record(owner_id, "neona_first_message_wishes"))
    return storage._decrypt_json(row["encrypted"])["text"] if row else ""


def save_wishes(owner_id, text):
    filters = _record(owner_id, "neona_first_message_wishes")
    return storage._sb_post(TASK_TABLE, {
        "id": filters["id"][3:], "owner_telegram_id": owner_id, "task_kind": "neona_first_message_wishes",
        "assignment": "Пожелания к первым сообщениям", "status": "Выполнено",
        "result": {"encrypted": storage._encrypt_json({"text": text})},
    }, prefer="resolution=merge-duplicates,return=representation")


def render_control_draft(owner_id):
    """Show the most recent saved acceptance draft in the existing owner chat."""
    from neonia_delegation_policy import PILOT_OWNER
    if int(owner_id) != PILOT_OWNER:
        return
    try:
        rows = storage._sb_get("agency_dialog_states", {
            "owner_telegram_id": f"eq.{int(owner_id)}",
            "context->>telegram_followup_mode": "eq.allowed",
            "context->inbound_draft_attempts": "not.is.null",
            "select": "context,stage",
            "order": "updated_at.desc",
            "limit": 10,
        })
    except (requests.RequestException, RuntimeError):
        return
    for row in rows:
        context = row["context"]
        if (row.get("stage") == "contact_closed" or context.get("contact_dialog_closed")
                or context.get("contact_boundary") in {"do_not_contact", "owner_only"}):
            continue
        drafts = [(int(event), record["text"]) for event, record in
                  (context.get("inbound_draft_attempts") or {}).items()
                  if event.isdecimal() and record.get("status") == "draft" and record.get("text")]
        if drafts:
            st.caption("Контрольный ответ Неоны · не отправлен")
            st.text(max(drafts)[1])
            return


def render_owner_chat(owner_id, ask_openai, knowledge_for_owner):
    st.markdown("### 💬 Чат с Неоной")
    st.caption("Поставьте галочку перед отправкой, если хотите, чтобы Неона постоянно учитывала эти требования.")
    history_key = f"neona_owner_secretary_{owner_id}"
    history = st.session_state.get(history_key, [])
    for role, text in history:
        with st.chat_message(role):
            st.markdown(text)

    with st.form(f"{history_key}_form", clear_on_submit=True, enter_to_submit=False):
        written = st.text_area("Задание Неоне", max_chars=4000)
        audio = st.audio_input("Микрофон для задания Неоне")
        remember = st.checkbox("Запомнить мои пожелания для всех будущих первых сообщений")
        submitted = st.form_submit_button("Отправить задание Неоне")
    if not submitted:
        return
    if not written.strip() and audio is None:
        st.warning("Напишите или запишите задание Неоне.")
        return

    try:
        wishes = read_wishes(owner_id)
        spoken = voice_text(owner_id, 0, audio, transcribe_instruction, action="owner_chat_audio") if audio else ""
        instruction = "\n".join(filter(None, (written.strip(), spoken)))
        dialogue = history[-10:] + [("user", instruction)]
        if remember:
            previous = wishes.strip()
            additions = [line for line in instruction.splitlines() if line and line not in previous.splitlines()]
            combined = "\n".join(filter(None, (previous, *dict.fromkeys(additions))))
            if len(combined) > 3000:
                raise ValueError("Общие пожелания занимают более 3000 символов. Сократите новое пожелание.")
            if combined != previous and not save_wishes(owner_id, combined):
                raise RuntimeError("Хранилище не подтвердило запись пожеланий.")
            answer = "Ваши пожелания сохранены. Неона будет учитывать их при подготовке следующих сообщений"
        else:
            try:
                marketing_knowledge = knowledge_for_owner(owner_id, "neona")
            except Exception:
                marketing_knowledge = None
            answer = ask_openai(
                "Ты Неона, секретарь-референт Агентства W. Отвечай владельцу по существу. "
                "Готовь черновики и помогай организовать работу. Не обещай внешних действий "
                "и не утверждай, что сообщение отправлено или встреча назначена.",
                json.dumps({"dialogue": dialogue, "approved_marketing_context": marketing_knowledge,
                            "first_message_owner_wishes": wishes}, ensure_ascii=False),
                project_key_env="NEONA_OPENAI_API_KEY",
            )
        st.session_state[history_key] = (dialogue + [("assistant", answer)])[-12:]
        st.rerun()
    except requests.RequestException:
        st.error("Не удалось распознать запись или загрузить пожелания. Попробуйте новое задание.")
    except (RuntimeError, ValueError) as exc:
        st.warning(str(exc))


def transcribe_instruction(audio_bytes, mime):
    key = os.getenv("NEONA_TRANSCRIPTION_OPENAI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Выделенный ключ транскрипции Неоны недоступен.")
    response = requests.post(
        "https://api.openai.com/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("instruction.wav", audio_bytes, mime or "audio/wav")},
        data={"model": "gpt-4o-mini-transcribe", "language": "ru"},
        timeout=30,
    )
    response.raise_for_status()
    return str(response.json().get("text") or "").strip()


def _metered_owner_voice(owner_id, contact_id, fingerprint, payload, mime):
    from io import BytesIO
    from types import SimpleNamespace
    import wave
    from neona_inbound_finance import InboundFinance

    with BytesIO(payload) as audio:
        try:
            with wave.open(audio, "rb") as wav:
                seconds = wav.getnframes() / wav.getframerate()
        except (wave.Error, EOFError, ZeroDivisionError) as exc:
            raise RuntimeError("Длительность записи не подтверждена.") from exc
        if not 0 < seconds <= 30:
            raise RuntimeError("Запишите указание длительностью до 30 секунд.")
        audio.seek(0)
        config = SimpleNamespace(
            openai_api_key=os.getenv("NEONA_OPENAI_API_KEY", "").strip(),
            transcription_api_key=os.getenv("NEONA_TRANSCRIPTION_OPENAI_API_KEY", "").strip(),
        )
        finance = InboundFinance(owner_id, contact_id, fingerprint, source="director-cabinet-voice")
        result = finance.request_audio_file(config, "instruction.wav", audio,
                                            "gpt-4o-mini-transcribe", mime or "audio/wav")
    return str(result.get("text") or "").strip()


def voice_text(owner_id, contact_id, audio, transcribe, *, action, prefix=b""):
    payload = audio.getvalue()
    if not 0 < len(payload) <= 2_500_000:
        raise RuntimeError("Запишите более короткое голосовое указание.")
    from neonia_delegation_policy import PILOT_OWNER
    fingerprint = sha256(prefix + payload).hexdigest()
    if int(owner_id) == PILOT_OWNER:
        text = _metered_owner_voice(owner_id, contact_id, f"{action}:{fingerprint}", payload, audio.type)
    else:
        claim(owner_id, contact_id, action, fingerprint)
        text = transcribe(payload, audio.type).strip()
    if not text:
        raise RuntimeError("Не удалось распознать голосовое указание.")
    return text


def load_editor(owner_id, contact_id, draft):
    filters = _record(owner_id, "neona_first_message_editor", contact_id)
    row = _get(filters)
    if row is None:
        text = draft["message"]
        initial = {"state": "sent" if draft.get("sent") else "ready",
                   "revision": max(1, int(draft.get("revision") or 1)),
                   "hash": _digest(text), "encrypted": storage._encrypt_json({"text": text})}
        if draft.get("sent"):
            initial["message_id"] = draft.get("telegram_message_id")
            initial["sent_at"] = draft.get("sent_at")
        _insert(filters, "Редактор первого сообщения Неоны", initial)
        row = _get(filters)
    if row is None:
        raise RuntimeError("Хранилище не подтвердило загрузку редактора.")
    return row


def _transition(owner_id, contact_id, base, result):
    filters = _record(owner_id, "neona_first_message_editor", contact_id)
    return storage._sb_patch(TASK_TABLE, {
        **filters, "result->>revision": f"eq.{base['revision']}", "result->>hash": f"eq.{base['hash']}",
        "result->>state": f"eq.{base['state']}",
    }, {"result": result})


def save_revision(owner_id, contact_id, base, text):
    result = {**base, "revision": base["revision"] + 1,
              "hash": _digest(text), "encrypted": storage._encrypt_json({"text": text})}
    if not _transition(owner_id, contact_id, base, result):
        raise RuntimeError("Версия изменилась в другой вкладке. Откройте карточку заново.")
    return result


def send_reviewed(owner_id, contact_id, base, text, transport):
    if base["state"] != "ready" or not text.strip():
        raise RuntimeError("Отправка уже выполнена или ожидает проверки.")
    # Keep the existing cross-version deduplication token even across a rollback.
    if _get(_record_legacy_send(owner_id, contact_id)):
        raise RuntimeError("Для этого контакта уже есть попытка отправки. Повтор заблокирован.")
    intent = {**base, "state": "sending", "revision": base["revision"] + 1,
              "hash": _digest(text), "encrypted": storage._encrypt_json({"text": text}),
              "dispatched_at": datetime.now(timezone.utc).isoformat()}
    if not _transition(owner_id, contact_id, base, intent):
        raise RuntimeError("Открыта устаревшая редакция. Проверьте текущий текст и нажмите отправку заново.")
    claim(owner_id, contact_id, "send")
    receipt = transport(text)
    if int(receipt.get("message_id") or 0) <= 0:
        raise RuntimeError("Telegram не подтвердил отправку.")
    final = {**intent, "state": "sent", "message_id": int(receipt["message_id"]),
             "sent_at": receipt["sent_at"]}
    if not _transition(owner_id, contact_id, intent, final):
        raise RuntimeError("Сообщение принято Telegram, но квитанция не сохранена. Повтор заблокирован.")
    return receipt


def _record_legacy_send(owner_id, contact_id):
    operation = str(uuid5(NAMESPACE_URL, f"agency-w:neona:{owner_id}:{contact_id}:send:"))
    return {"id": f"eq.{operation}", "owner_telegram_id": f"eq.{owner_id}",
            "task_kind": "eq.neona_first_message_action"}


def render_editor(owner_id, contact_id, draft, save, revise, validate, transport, on_sent):
    row = load_editor(owner_id, contact_id, draft)
    key = f"neona_chat_first_v2_{owner_id}_{contact_id}_{row['revision']}"
    if st.session_state.pop(key + "_notice", False):
        st.success("Изменение сохранено. Проверьте итоговый текст в поле.")
    original = storage._decrypt_json(row["encrypted"])["text"]
    if row["state"] != "ready":
        st.text_area("Первое сообщение Неоны", value=original, key=key, height=160, disabled=True)
        if row["state"] == "sent":
            st.success("Сообщение отправлено. Повторная отправка недоступна.")
        else:
            st.warning("Отправка ожидает сверки с Telegram. Повтор заблокирован.")
        return

    with st.form(key, enter_to_submit=False):
        text = st.text_area("Первое сообщение Неоны", value=original, height=160, max_chars=3500)
        instruction = st.text_area("Что необходимо изменить?", max_chars=1600)
        audio = st.audio_input("Голосовое указание")
        edit = st.form_submit_button("Изменить сообщение")
        submit = st.form_submit_button("Отправить сообщение", type="primary")

    if edit:
        try:
            if not text.strip():
                raise RuntimeError("Исходное сообщение пусто.")
            spoken = voice_text(owner_id, contact_id, audio, transcribe_instruction, action="revise_audio",
                                prefix=f"{row['revision']}:{text}".encode()) if audio else ""
            request = "\n".join(filter(None, (instruction.strip(), spoken)))
            if request:
                token = _digest(f"{row['revision']}:{text}\n{request}")
                claim(owner_id, contact_id, "revise", token)
                text = revise(text, request)
            saved = save_revision(owner_id, contact_id, row, text)
            save(text, revision=saved["revision"])
            st.session_state[f"neona_chat_first_v2_{owner_id}_{contact_id}_{saved['revision']}_notice"] = True
            st.rerun()
        except (RuntimeError, ValueError, requests.RequestException) as exc:
            st.warning(str(exc) if isinstance(exc, (RuntimeError, ValueError)) else "Сервис корректировки не подтвердил результат.")
        return

    if submit:
        if instruction.strip() or audio:
            st.warning("Сначала примените указание и проверьте исправленный текст. Сообщение не отправлено.")
            return
        try:
            validate(text)
            receipt = send_reviewed(owner_id, contact_id, row, text, transport)
            on_sent(text, receipt)
            st.rerun()
        except RuntimeError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Отправка не подтверждена. Проверьте Telegram перед повтором.")
