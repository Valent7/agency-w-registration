"""Prepare one authorized Telegram turn for review or confirmed automatic delivery."""

from dataclasses import replace
from datetime import datetime
import os

import requests

import neona_telegram_dialogs as core


def dedicated_config(config, *, draft_only=True):
    key = os.getenv("NEONA_OPENAI_API_KEY", "").strip()
    if not key:
        raise core.DialogError("Не настроен защищённый ключ Неоны.")
    return replace(
        config,
        openai_api_key=key,
        transcription_api_key=os.getenv("NEONA_TRANSCRIPTION_OPENAI_API_KEY", "").strip(),
        draft_only=draft_only,
    )


def _save_attempt(config, state, context, **progress):
    version = state.get("updated_at")
    if not version:
        raise core.DialogError("Отсутствует версия состояния диалога.")
    response = requests.patch(
        f"{config.supabase_url}/rest/v1/agency_dialog_states",
        headers=core._headers(config, "return=representation"),
        params={
            "owner_telegram_id": f"eq.{int(state['owner_telegram_id'])}",
            "contact_telegram_id": f"eq.{int(state['contact_telegram_id'])}",
            "updated_at": f"eq.{version}",
        },
        json={**progress, "context": context, "updated_at": datetime.now(core.UTC).isoformat()},
        timeout=20,
    )
    response.raise_for_status()
    rows = response.json()
    if len(rows) != 1:
        raise core.DialogError("Состояние диалога изменилось. Повтор не запущен.")
    return rows[0]


async def prepare_existing_dialog_draft(
    config, *, owner_id, owner_name, contact_id, first_name, username,
    source, message_id, message_dt, read_text, recent_text="",
):
    """Claim the exact message before paid work. A lost result consumes the claim."""
    import neona_dialog_policy_v3 as policy

    if source not in {"telegram", "instagram"} or not message_id:
        raise core.DialogError("Требуется идентификатор входящего сообщения.")
    config = dedicated_config(config)
    state = core._dialog_state(config, owner_id, contact_id)
    if not state:
        raise core.DialogError("Для приёмки нужен существующий диалог.")
    context = dict(state.get("context") or {})
    if str(context.get("channel") or "telegram") != source:
        raise core.DialogError("Канал не совпадает с сохранённым диалогом.")
    if source == "telegram":
        from neona_inbound_finance import InboundFinance

        # A receipt is positive authorization. Old allowlists and dialog
        # records alone do not authorize a new acceptance run.
        if not followup_allowed(state, contact_id):
            raise core.DialogError("Сопровождение этого диалога не разрешено.")
        fence = max(int(context.get("confirmed_outbound_id") or 0),
                    int(state.get("last_incoming_message_id") or 0))
        if not context.get("confirmed_outbound_id") or int(message_id) <= fence:
            raise core.DialogError("Сообщение не новее подтверждённой границы диалога.")
        config = replace(config, inbound_finance=InboundFinance(owner_id, contact_id, message_id))
    attempts = dict(context.get("inbound_draft_attempts") or {})
    event = str(message_id)
    if event in attempts:
        return attempts[event]

    attempts[event] = {"status": "attempted"}
    claimed = _save_attempt(config, state, {**context, "inbound_draft_attempts": attempts})
    text = (await read_text(config)).strip()
    if not text:
        raise core.DialogError("Содержание входящего сообщения не получено.")

    policy.apply_policy()
    reply, _, _, _ = core._process_message(
        config, owner_id, owner_name, contact_id, first_name, username,
        text[:4000], message_dt,
        {**state, "context": {**context, "recent_dialog_text": recent_text}} if recent_text else state,
    )
    draft = core._sanitize_outbound_reply(reply)
    attempts[event] = {"status": "draft" if draft else "no_reply", "text": draft}
    _save_attempt(config, claimed, {**context, "inbound_draft_attempts": attempts})
    return attempts[event]


async def prepare_telegram_draft(
    config, client, *, owner_id, owner_name, contact_id, message_id, expected_kind,
):
    """Read one known, inbound message from an authorized owner's contact."""
    me = await client.get_me()
    if not me or int(me.id) != int(owner_id):
        raise core.DialogError("Сессия Telegram не принадлежит кабинету.")
    contact = core._allowed_contacts(config, int(owner_id)).get(int(contact_id))
    if not contact:
        raise core.DialogError("Контакт отсутствует в разрешённой переписке.")
    message = await client.get_messages(int(contact_id), ids=int(message_id))
    if not message or not message.is_private or message.out or message.sender_id != int(contact_id):
        raise core.DialogError("Входящее сообщение контакта не найдено.")

    kind = core._telegram_message_kind(message)
    if kind != expected_kind and (expected_kind != "voice" or kind != "audio"):
        raise core.DialogError("Тип входящего сообщения не совпадает с контрольным сценарием.")

    if not await _latest_is(client, contact_id, message_id):
        raise core.DialogError("Диалог уже продолжился после выбранного входящего.")

    async def read_text(scoped_config):
        return await core._incoming_message_text(scoped_config, message)

    state = core._dialog_state(config, owner_id, contact_id)
    if not followup_allowed(state, contact_id):
        raise core.DialogError("Сопровождение этого диалога не разрешено.")
    recent = await _recent_context(client, contact_id, state, message_id)

    return await prepare_existing_dialog_draft(
        config, owner_id=owner_id, owner_name=owner_name, contact_id=contact_id,
        first_name=str(contact.get("recipient_name") or ""), username="",
        source="telegram", message_id=message_id, message_dt=message.date,
        read_text=read_text, recent_text=recent,
    )

async def _latest_is(client, entity, message_id):
    messages = await client.get_messages(entity, limit=1)
    return bool(messages and not messages[0].out and int(messages[0].id) == int(message_id))


async def _recent_context(client, entity, state, message_id):
    start = int(state["context"]["confirmed_outbound_id"])
    messages = await client.get_messages(entity, limit=12, min_id=start - 1, max_id=message_id + 1)
    return core._recent_telegram_dialog_text(
        messages, activation_message_id=start, current_message_id=message_id,
    )


def followup_allowed(state, contact_id):
    context = (state or {}).get("context") or {}
    excluded = {item.strip() for item in os.getenv("NEONA_TELEGRAM_EXCLUDED_CONTACT_IDS", "").split(",")}
    previous_reply = str(context.get("last_reply_text") or "").casefold()
    return (
        str(contact_id) not in excluded
        and not any(phrase in previous_reply for phrase in (
            "больше не буду вас беспокоить", "больше не буду вас отвлекать",
            "не буду больше вас беспокоить", "больше не буду продолжать беседу",
            "общаться только с самой валентиной",
        ))
        and context.get("channel") == "telegram"
        and context.get("telegram_followup_mode") == "allowed"
        and int(context.get("confirmed_outbound_id") or 0) > 0
        and state.get("stage") != "contact_closed"
        and not context.get("contact_dialog_closed")
        and context.get("contact_boundary") not in {"do_not_contact", "owner_only"}
    )


async def process_telegram_turn(config, client, entity, state, message, owner_name):
    """Called from the existing worker with the same dialog row used by acceptance."""
    from secrets import randbits
    from telethon.tl.functions.messages import SendMessageRequest
    from telethon.tl.types import UpdateMessageID, UpdateShortSentMessage
    from neona_inbound_finance import InboundFinance

    contact_id = int(entity.id)
    owner_id = int(state["owner_telegram_id"])
    if not followup_allowed(state, contact_id):
        return False
    context = dict(state["context"])
    message_id = int(message.id)
    fence = max(int(context["confirmed_outbound_id"]), int(state.get("last_incoming_message_id") or 0))
    cutover = core.telegram_automatic_cutover(owner_id)
    if cutover is None or message_id <= fence or message.date < cutover:
        return False
    if message.out or not message.is_private or message.sender_id != contact_id:
        return False
    if not await _latest_is(client, entity, message_id):
        return False

    attempts = dict(context.get("inbound_draft_attempts") or {})
    event = str(message_id)
    if event in attempts:
        return False
    context["recent_dialog_text"] = await _recent_context(client, entity, state, message_id)
    attempts[event] = {"status": "attempted"}
    claimed = _save_attempt(config, state, {**context, "inbound_draft_attempts": attempts})
    scoped = replace(dedicated_config(config, draft_only=False),
                     inbound_finance=InboundFinance(owner_id, contact_id, message_id))
    text = (await core._incoming_message_text(scoped, message)).strip()
    if not text:
        return False
    name = core._first_name(entity, str(context.get("recipient_name") or ""))
    reply, stage, greeted, updated = core._process_message(
        scoped, owner_id, owner_name, contact_id, name, str(getattr(entity, "username", "") or ""),
        text[:4000], message.date, {**state, "context": context},
    )
    reply = core._sanitize_outbound_reply(reply)
    if not reply:
        attempts[event] = {"status": "no_reply"}
        _save_attempt(config, claimed, {**context, **updated, "inbound_draft_attempts": attempts},
                      stage=stage, greeted=greeted, last_incoming_message_id=message_id)
        return False

    attempts[event] = {"status": "ready", "text": reply}
    prepared = _save_attempt(config, claimed, {**context, "inbound_draft_attempts": attempts})
    if not await _latest_is(client, entity, message_id):
        return False
    current = core._dialog_state(config, owner_id, contact_id)
    if not followup_allowed(current, contact_id) or current.get("updated_at") != prepared["updated_at"]:
        return False
    attempts[event] = {"status": "sending", "text": reply}
    sending = _save_attempt(config, prepared, {**context, "inbound_draft_attempts": attempts})
    peer = await client.get_input_entity(entity)
    if not await _latest_is(client, entity, message_id):
        return False
    random_id = randbits(63)
    receipt = await client(SendMessageRequest(
        peer=peer, message=reply, random_id=random_id, no_webpage=True,
    ))
    reply_id = receipt.id if isinstance(receipt, UpdateShortSentMessage) else next((
        item.id for item in getattr(receipt, "updates", [])
        if isinstance(item, UpdateMessageID) and item.random_id == random_id
    ), 0)
    if not reply_id or not await core._verified_sent_message(client, entity, contact_id, reply_id):
        raise core.DialogError("Отправка ответа Неоны не подтверждена.")
    attempts[event] = {"status": "sent", "reply_id": reply_id}
    _save_attempt(config, sending, {
        **context, **updated, "inbound_draft_attempts": attempts,
        "last_reply_id": reply_id, "last_reply_text": reply, "last_reply_verified": True,
    }, stage=stage, greeted=greeted, last_incoming_message_id=message_id)
    return True


async def _run_telegram_acceptance(args):
    from agency_access_control import is_agency_access_revoked

    owner_id = core.telegram_acceptance_owner_id()
    if owner_id is None or is_agency_access_revoked(owner_id):
        raise core.DialogError("Контрольный кабинет Telegram не настроен.")
    config = core.load_config(draft_only=True)
    session = core._get_telegram_session(config, owner_id)
    if not session:
        raise core.DialogError("Сохранённая авторизация Telegram отсутствует.")
    client = core.TelegramClient(
        core.StringSession(session), config.telegram_api_id, config.telegram_api_hash,
        flood_sleep_threshold=0, request_retries=0, receive_updates=False,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise core.DialogError("Сохранённая авторизация Telegram недоступна.")
        return await prepare_telegram_draft(
            config, client, owner_id=owner_id, owner_name=args.owner_name,
            contact_id=args.contact_id, message_id=args.message_id, expected_kind=args.kind,
        )
    finally:
        await client.disconnect()


if __name__ == "__main__":
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description="Prepare one Telegram draft without delivery.")
    parser.add_argument("--owner-name", required=True)
    parser.add_argument("--contact-id", type=int, required=True)
    parser.add_argument("--message-id", type=int, required=True)
    parser.add_argument("--kind", choices=("text", "voice", "video"), required=True)
    try:
        result = asyncio.run(_run_telegram_acceptance(parser.parse_args()))
    except Exception as exc:
        wait = core._flood_wait_seconds(exc)
        if wait:
            raise SystemExit(f"FloodWait: {wait} seconds") from None
        raise SystemExit(f"Acceptance failed: {type(exc).__name__}") from None
    print(f"Draft status: {result['status']}")
    raise SystemExit(0 if result["status"] == "draft" else 1)
