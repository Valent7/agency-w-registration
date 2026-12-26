"""Owner-initiated Telegram Story replies with a durable send receipt."""
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.functions.messages import SendMessageRequest
from telethon.tl.types import InputPeerUser, InputReplyToStory, UpdateMessageID, UpdateShortSentMessage

import telegram_scout_worker as storage
from neonia_pilot_daily import TASK_TABLE, _find_telegram_wait, _save_telegram_wait

SEND_TASK = "neona_story_reply_send"


def _filters(owner_id, item):
    task = uuid5(NAMESPACE_URL, f"agency-w:story-reply:{owner_id}:{item['telegram_id']}:{item['story_id']}")
    return {"id": f"eq.{task}", "owner_telegram_id": f"eq.{owner_id}", "task_kind": f"eq.{SEND_TASK}"}


def stored_replies(owner_id, items):
    if not items:
        return {}
    ids = ",".join(_filters(owner_id, item)["id"][3:] for item in items)
    return {row["id"]: row for row in storage._sb_get(TASK_TABLE, {
        "id": f"in.({ids})", "owner_telegram_id": f"eq.{owner_id}",
        "task_kind": f"eq.{SEND_TASK}", "select": "id,status,result",
    })}


def reply_state(owner_id, item, stored):
    return stored.get(_filters(owner_id, item)["id"][3:])


async def _transmit(client, peer, item, text, random_id):
    result = await client(SendMessageRequest(
        peer=peer, message=text, random_id=random_id, no_webpage=True,
        reply_to=InputReplyToStory(peer=peer, story_id=int(item["story_id"])),
    ))
    if isinstance(result, UpdateShortSentMessage):
        message_id = result.id
    else:
        message_id = next((
            item.id for item in getattr(result, "updates", [])
            if isinstance(item, UpdateMessageID) and item.random_id == random_id
        ), 0)
    if int(message_id) <= 0:
        raise RuntimeError("Telegram не вернул подтверждение отправки.")
    return int(message_id)


async def _send(owner_id, session, api, item, text, random_id):
    client = TelegramClient(
        StringSession(session), *api, receive_updates=False, flood_sleep_threshold=0,
        request_retries=0, connection_retries=0, auto_reconnect=False,
    )
    try:
        await client.connect()
        peer = await client.get_input_entity(item["username"])
        if not isinstance(peer, InputPeerUser) or peer.user_id != int(item["telegram_id"]):
            raise RuntimeError("Telegram не подтвердил автора Story.")
        from neona_telegram_contact_boundaries import check_telegram_outreach_allowed

        check_telegram_outreach_allowed(owner_id, peer.user_id, storage._sb_get)
        return await _transmit(client, peer, item, text, random_id)
    finally:
        await client.disconnect()


async def send_story_reply(owner_id, item, text, session, api):
    text = text.strip()
    now = datetime.now(timezone.utc)
    if not text or len(text) > 3000 or not item.get("username"):
        raise ValueError("Введите текст ответа до 3000 знаков.")
    if not item.get("expire_date") or datetime.fromisoformat(item["expire_date"]) <= now:
        raise ValueError("Срок действия Story истёк.")
    _find_telegram_wait(owner_id, now)
    from story_dismissals import stored_dismissals
    if int(item["telegram_id"]) in stored_dismissals(owner_id):
        raise ValueError("Этот автор исключён из подбора сторис.")
    return await _deliver_once(owner_id, item, text,
                               lambda rid: _send(owner_id, session, api, item, text, rid))


async def _deliver_once(owner_id, item, text, transmit):
    encrypted_text = storage._encrypt_json({"text": text})
    filters = _filters(owner_id, item)
    task_id = filters["id"][3:]
    # A stable random ID protects the one approved send across server restarts.
    random_id = int(task_id.replace("-", "")[:15], 16)
    if not storage._sb_post(TASK_TABLE, {
        "id": task_id, "owner_telegram_id": owner_id, "task_kind": SEND_TASK,
        "assignment": "Ответ владельца на Story", "status": "В работе",
        "result": {"recipient": item["telegram_id"], "story_id": item["story_id"]},
    }, prefer="resolution=ignore-duplicates,return=representation"):
        raise RuntimeError("Ответ уже отправлен или ожидает подтверждения Telegram.")
    try:
        message_id = await transmit(random_id)
    except FloodWaitError as exc:
        _save_telegram_wait(owner_id, exc.seconds)
        raise
    receipt = {"recipient": item["telegram_id"], "story_id": item["story_id"],
               "message_id": message_id, "sent_at": datetime.now(timezone.utc).isoformat(),
               "encrypted_text": encrypted_text}
    if not storage._sb_patch(TASK_TABLE, {**filters, "status": "eq.В работе"},
                             {"status": "Выполнено", "result": receipt}):
        raise RuntimeError("Telegram принял ответ, но сохранение квитанции не подтверждено.")
    return receipt


class DeliveryUncertain(RuntimeError):
    """The unique reservation may already exist. Never resend automatically."""


async def send_partner_reply(owner_id, item, text, session, api):
    from telethon.tl.functions.stories import GetStoriesByIDRequest
    from telethon.tl.types import StoryItem
    from neona_telegram_dialogs import _dialog_state, load_config
    from partner_story_confirmation import ConfirmationProblem, check_state, check_workspace

    contact, sid = int(item["telegram_id"]), int(item["story_id"])
    text = text.strip()
    if not text or len(text) > 3000:
        raise ConfirmationProblem("Введите ответ длиной от 1 до 3000 знаков.")
    if (not item.get("expire_date")
            or datetime.fromisoformat(item["expire_date"]) <= datetime.now(timezone.utc)):
        raise ConfirmationProblem("Срок действия этой сторис истёк.")

    def guard():
        _find_telegram_wait(owner_id, datetime.now(timezone.utc))
        workspace = check_workspace(owner_id, contact, sid)
        state = _dialog_state(load_config(), owner_id, contact)
        check_state(state, contact, sid)
        ctx = (state or {}).get("context") or {}
        if (int(ctx.get("story_id") or 0) == sid and ctx.get("story_reply_message_id")) or any(
            isinstance(row, dict) and (row.get("action") == "replied" or row.get("kind") == "story_reply")
            and int(row.get("telegram_id") or 0) == contact and int(row.get("story_id") or 0) == sid
            for key in ("sent_log", "story_rotation_history") for row in workspace.get(key, [])
        ):
            raise ConfirmationProblem("Ответ уже зарегистрирован. Повтор отключён.")

    guard()
    if reply_state(owner_id, item, stored_replies(owner_id, [item])):
        raise DeliveryUncertain()
    client = TelegramClient(StringSession(session), *api, receive_updates=False,
                            flood_sleep_threshold=0, request_retries=0,
                            connection_retries=0, auto_reconnect=False)
    try:
        await client.connect()
        if not await client.is_user_authorized() or (await client.get_me()).id != owner_id:
            raise ConfirmationProblem("Проверьте подключение своего аккаунта Telegram в кабинете.")
        # Feed access hashes stay only in this owner's Streamlit session.
        if item.get("_peer_hash"):
            peer = InputPeerUser(user_id=contact, access_hash=int(item["_peer_hash"]))
        elif item.get("username"):
            peer = await client.get_input_entity("@" + item["username"].lstrip("@"))
        else:
            peer = None
            async for dialog in client.iter_dialogs(limit=100):
                if dialog.is_user and dialog.id == contact:
                    peer = dialog.input_entity
                    break
        if not isinstance(peer, InputPeerUser) or peer.user_id != contact:
            raise ConfirmationProblem("Telegram не подтвердил автора. Откройте сторис в Telegram.")
        result = await client(GetStoriesByIDRequest(peer=peer, id=[sid]))
        story = next((x for x in result.stories if isinstance(x, StoryItem) and x.id == sid), None)
        if not story or not story.expire_date or story.expire_date <= datetime.now(timezone.utc):
            raise ConfirmationProblem("Сторис удалена, недоступна или срок её действия истёк.")
        # Include replies sent manually outside the cabinet, even with other text.
        async for message in client.iter_messages(peer, limit=100):
            header = getattr(message, "reply_to", None)
            if message.out and (getattr(header, "story_id", 0) or
                                getattr(header, "reply_to_story_id", 0)) == sid and (
                    getattr(getattr(header, "peer", None), "user_id", contact) == contact):
                raise ConfirmationProblem("В Telegram уже есть ответ на эту сторис. Выберите проверку ответа.")
        guard()
        if story.expire_date <= datetime.now(timezone.utc):
            raise ConfirmationProblem("Срок действия сторис истёк.")
        try:
            return await _deliver_once(owner_id, item, text,
                lambda rid: _transmit(client, peer, item, text, rid))
        except Exception as exc:
            raise DeliveryUncertain() from exc
    except FloodWaitError as exc:
        _save_telegram_wait(owner_id, exc.seconds)
        raise
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass  # A teardown failure cannot change a confirmed delivery.
