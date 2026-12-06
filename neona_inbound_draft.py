"""One-message acceptance path. Existing delivery loops do not call this module."""

from dataclasses import replace
from datetime import datetime
import os

import requests

import neona_telegram_dialogs as core


def dedicated_config(config):
    key = os.getenv("NEONA_OPENAI_API_KEY", "").strip()
    if not key:
        raise core.DialogError("Не настроен защищённый ключ Неоны.")
    return replace(
        config,
        openai_api_key=key,
        transcription_api_key=os.getenv("NEONA_TRANSCRIPTION_OPENAI_API_KEY", "").strip(),
        draft_only=True,
    )


def _save_attempt(config, state, context):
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
        json={"context": context, "updated_at": datetime.now(core.UTC).isoformat()},
        timeout=20,
    )
    response.raise_for_status()
    rows = response.json()
    if len(rows) != 1:
        raise core.DialogError("Состояние диалога изменилось. Повтор не запущен.")
    return rows[0]


async def prepare_existing_dialog_draft(
    config, *, owner_id, owner_name, contact_id, first_name, username,
    source, message_id, message_dt, read_text,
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
        if context.get("telegram_followup_mode") != "allowed" or (
            state.get("stage") == "contact_closed"
            or context.get("contact_dialog_closed")
            or context.get("contact_boundary") in {"do_not_contact", "owner_only"}
        ):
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
        text[:4000], message_dt, state,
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

    if kind not in {"text", "voice", "audio"}:
        raise core.DialogError("Для этой контрольной проверки доступен текст или короткое голосовое.")
    if kind in {"voice", "audio"}:
        media = getattr(message, "voice", None) or getattr(message, "audio", None)
        seconds = next((getattr(attribute, "duration", 0)
                        for attribute in getattr(media, "attributes", ())
                        if getattr(attribute, "duration", 0)), 0)
        if not 0 < seconds <= 60:
            raise core.DialogError("Длительность голосового не подтверждена или превышает минуту.")

    async def read_text(scoped_config):
        return await core._incoming_message_text(scoped_config, message)

    return await prepare_existing_dialog_draft(
        config, owner_id=owner_id, owner_name=owner_name, contact_id=contact_id,
        first_name=str(contact.get("recipient_name") or ""), username="",
        source="telegram", message_id=message_id, message_dt=message.date,
        read_text=read_text,
    )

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
