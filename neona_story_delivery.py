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
    encrypted_text = storage._encrypt_json({"text": text})
    try:
        message_id = await _send(owner_id, session, api, item, text, random_id)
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
