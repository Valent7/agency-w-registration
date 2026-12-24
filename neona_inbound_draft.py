"""Prepare one authorized Telegram turn for review or confirmed automatic delivery."""

from dataclasses import replace
from datetime import datetime
import os
import re

import requests

import neona_telegram_dialogs as core
import neona_conversation as dialogue
import neona_representative as rep
from neona_scan_health import provider_failure
from neona_media import MediaError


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


def _remember_media(context, mid, text):
    if text.startswith(("[Видео.", "[Фото.")):
        return core._video_cache_put(context, mid, status="ok", text=text[:3200])
    if text.startswith("[Голосовое/аудио сообщение."):
        return core._voice_cache_put(context, mid, status="ok", text=text[:3200])
    return context


def _spoken_stop(text):
    return text.startswith("[Голосовое/аудио сообщение.") and stop_requested(text.partition("\n")[2])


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

    if source == "telegram" and text.startswith(("[Видео.", "[Фото.", "[Голосовое/аудио сообщение.")):
        context = _remember_media(context, message_id, text)
        claimed = _save_attempt(config, claimed, {**context, "inbound_draft_attempts": attempts})
        state = claimed

    if source == "telegram" and not text.startswith(("[Видео.", "[Фото.")) and (stop_requested(text) or _spoken_stop(text)):
        save_stop(config, claimed, {**context, "inbound_draft_attempts": attempts}, message_id)
        return {"status": "no_reply", "text": ""}

    if source == "telegram" and not text.startswith(("[Фото.", "[Видео.")) and _declines_meeting(text):
        draft = "" if context.get("telegram_meeting_declined") else "Понимаю. Спасибо за ответ."
    else:
        policy.apply_policy()
        reply, stage, _, updated = core._process_message(
            config, owner_id, owner_name, contact_id, first_name, username,
            text[:4000], message_dt,
            {**state, "context": {**context, "recent_dialog_text": recent_text}} if recent_text else state,
        )
        draft = core._sanitize_outbound_reply(reply)
        if source == "telegram":
            if stage == "contact_closed" or updated.get("contact_dialog_closed"):
                save_stop(config, claimed, {**context, "inbound_draft_attempts": attempts}, message_id)
                return {"status": "no_reply", "text": ""}
            draft = _communication_reply(draft, text, context, stage, updated)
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
    state = await inspect_telegram_boundaries(config, client, contact_id, state)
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


def stop_requested(text):
    value = core._normalize_intent_text(text).replace("’", "'")
    # A preference for a human is distinct from an instruction never to write.
    if rep.request_signal(text, {}) or re.search(r"\b(?:соедините|свяжите|передайте|позовите)\b", value):
        value = re.sub(r"\bне хочу общаться с (?:ии|ботом|роботом|искусственным интеллектом|нейросетью)\b", " ", value)
    if re.fullmatch(r"(?:пожалуйста[, ]+|please[, ]+)?(?:стоп|stop)[!.,… ]*(?:пожалуйста|please)?[!.,… ]*", value):
        return True
    if re.fullmatch(
        r"(?:неона[, ]+)?(?:пожалуйста[, ]+)?(?:"
        r"(?:ты|вы) (?:больше )?(?:со мной не долж(?:на|ен|ны) (?:разговаривать|общаться)"
        r"|не долж(?:на|ен|ны) (?:со мной (?:разговаривать|общаться)|(?:разговаривать|общаться) со мной))"
        r"|(?:больше )?не (?:разговаривай(?:те)?|общай(?:ся|тесь)) со мной"
        r")[!.,… ]*", value,
    ):
        return True
    return bool(re.search(
        r"\b(?:не (?:пиши(?:те)?|звони(?:те)?|связывайтесь со мной|присылайте мне сообщения)"
        r"|больше не (?:нужно|надо) (?:мне )?писать|(?:прекрати(?:те)?|останови(?:те)?) (?:эту )?переписку"
        r"|(?:прекрати(?:те)?|перестань(?:те)?) (?:мне писать|писать мне)"
        r"|остав(?:ь|ьте) меня в покое|отстан(?:ь|ьте)|не хочу (?:с вами |с тобой )?общаться"
        r"|не мешай(?:те)? (?:(?:нам|мне) )?(?:разговаривать|общаться|переписываться)"
        r"|не вмешивай(?:ся|тесь) в (?:наш |мой )?(?:разговор|переписку)"
        r"|не беспокой(?:те)? меня|не надо (?:мне )?писать|не нужно (?:мне )?писать"
        r"|(?:прошу|пожалуйста)[, ]+не (?:писать|связываться со мной)"
        r"|давайте (?:закончим|прекратим) (?:эту )?(?:переписку|общение)"
        r"|(?:don't|do not|never) (?:message|text|contact|write to) me"
        r"|stop (?:messaging|texting|contacting|writing to) me|leave me alone|unsubscribe me)\b",
        value,
    ))


def contact_excluded(state, contact_id):
    context = (state or {}).get("context") or {}
    excluded = {item.strip() for item in os.getenv("NEONA_TELEGRAM_EXCLUDED_CONTACT_IDS", "").split(",")}
    previous_reply = str(context.get("last_reply_text") or "").casefold()
    return (
        str(contact_id) in excluded
        or (state or {}).get("stage") == "contact_closed"
        or context.get("contact_dialog_closed")
        or context.get("contact_boundary") in {"do_not_contact", "owner_only"}
        or any(phrase in previous_reply for phrase in (
            "больше не буду вас беспокоить", "больше не буду вас отвлекать",
            "не буду больше вас беспокоить", "больше не буду продолжать беседу",
            "общаться только с самой валентиной",
        ))
    )


async def inspect_telegram_boundaries(config, client, entity, state, *, after_id=None):
    """Check all newly visible messages, including turns hidden by newer replies."""
    if not state:
        return state
    context = dict(state.get("context") or {})
    contact_id = int(state["contact_telegram_id"])
    if (state.get("stage") == "contact_closed"
            or context.get("contact_boundary") == "do_not_contact"):
        return state
    activation = int(context.get("confirmed_outbound_id") or 0)
    if context.get("channel") != "telegram" or not activation:
        return state

    known_outgoing = {activation, int(context.get("last_reply_id") or 0)}
    known_outgoing.update(
        int(attempt.get("reply_id") or 0)
        for attempt in (context.get("inbound_draft_attempts") or {}).values()
    )
    owner_fence = int(context.get("owner_outgoing_fence_id") or 0)
    cursor = int(context.get("telegram_boundary_checked_id") or activation)
    lower_bound = min(cursor, int(after_id)) if after_id is not None else cursor
    latest_id = cursor
    stop_id = 0
    async for message in client.iter_messages(entity, min_id=lower_bound):
        message_id = int(message.id)
        latest_id = max(latest_id, message_id)
        if not message.is_private:
            continue
        if message.out and message_id not in known_outgoing:
            owner_fence = max(owner_fence, message_id)
        if (not message.out and message.sender_id == contact_id
                and stop_requested(message.message)):
            stop_id = max(stop_id, message_id)

    if stop_id:
        return save_stop(config, state, context, stop_id)
    if owner_fence > int(context.get("telegram_owner_resume_id") or activation):
        context["telegram_owner_paused"] = True
        context["owner_outgoing_fence_id"] = owner_fence
    if latest_id > cursor:
        context["telegram_boundary_checked_id"] = latest_id
    if context != state["context"]:
        return _save_attempt(config, state, context)
    return state


def save_stop(config, state, context, message_id):
    return _save_attempt(config, state, {
        **context, "contact_dialog_closed": True, "contact_boundary": "do_not_contact",
        "contact_dialog_closed_reason": "explicit_stop", "contact_stop_message_id": message_id,
    }, stage="contact_closed", last_incoming_message_id=max(
        message_id, int(state.get("last_incoming_message_id") or 0),
    ))


def _declines_meeting(text):
    value = core._normalize_intent_text(text).replace("’", "'")
    if "?" in value or re.search(r"\b(?:расскажите|объясните|сколько|как|что|почему|зачем)\b", value):
        return False
    return bool(re.fullmatch(
        r"(?:нет(?:[, ]+спасибо)?|не интересно|мне неинтересно|мне это не интересно|"
        r"мне это не подходит|мне не подходит|не заинтересован[а]?|no[, ]+thanks|"
        r"not interested|i(?: am|'m) not interested)[.!, ]*",
        value,
    ) or re.search(r"\b(?:не хочу (?:встречаться|созваниваться)|"
                   r"(?:не хочу|не нужна|не нужна мне) встреч[ау]|"
                   r"not interested in (?:a |the )?(?:meeting|call))\b", value))


def _communication_reply(reply, text, context, stage, updated=None):
    previous = core._normalize_intent_text(context.get("last_reply_text"))
    value = core._normalize_intent_text(reply)
    sent_texts = [previous] + [
        core._normalize_intent_text(attempt.get("text"))
        for attempt in (context.get("inbound_draft_attempts") or {}).values()
        if attempt.get("status") in {"sent", "sending"}
    ]
    if value in sent_texts:
        return ""
    if stage not in {"idle", "awaiting_meeting_consent", "invited_to_meeting"}:
        return reply
    if (rep.active(context) and stage == "awaiting_meeting_consent"
            and (updated or {}).get("neona_v3_last_action") == "ask_meeting_consent"):
        if (rep.blocked(context, text) or any(_is_meeting_offer(item) for item in sent_texts)
                or not rep.offer(reply)):
            return rep.remove_offer(reply)
        return reply
    if not _is_meeting_offer(value):
        return reply
    if (context.get("telegram_meeting_declined") or context.get("telegram_meeting_offered")
            or any(_is_meeting_offer(item) for item in sent_texts)
            or dialogue.pause_invitation(text)
            or not re.search(
                r"\b(?:интересно|интересует|хочу узнать|готов[аы]?|давайте|"
                r"как записаться|можно встретиться|interested|tell me more|let's meet)\b",
                core._normalize_intent_text(text),
            )):
        return dialogue.without_invitation(reply)
    return reply


def _is_meeting_offer(value):
    return dialogue.meeting_offer(value)


def check_telegram_outreach_allowed(owner_id, contact_id, get_rows):
    rows = get_rows("agency_dialog_states", {
        "owner_telegram_id": f"eq.{int(owner_id)}",
        "contact_telegram_id": f"eq.{int(contact_id)}",
        "select": "stage,context", "limit": 1,
    })
    if contact_excluded(rows[0] if rows else None, contact_id):
        raise core.DialogError("Собеседник исключён из сообщений Агентства W.")


def excluded_telegram_contacts(owner_id, get_rows):
    """Reuse the scoped dialog registry when selecting new Telegram contacts."""
    excluded = {int(value) for item in os.getenv("NEONA_TELEGRAM_EXCLUDED_CONTACT_IDS", "").split(",")
                if (value := item.strip()).isdecimal()}
    last_id = 0
    while True:
        rows = get_rows("agency_dialog_states", {
            "owner_telegram_id": f"eq.{int(owner_id)}",
            "contact_telegram_id": f"gt.{last_id}",
            "order": "contact_telegram_id.asc", "limit": 200,
            "select": "contact_telegram_id,stage,context",
        })
        for row in rows:
            contact_id = int(row["contact_telegram_id"])
            if contact_excluded(row, contact_id):
                excluded.add(contact_id)
            last_id = contact_id
        if len(rows) < 200:
            return excluded


async def resume_telegram_dialog(config, client, owner_id, contact_id):
    """Explicit owner action. Advance the baseline without processing the backlog."""
    me = await client.get_me()
    if not me or int(me.id) != int(owner_id):
        raise core.DialogError("Сессия Telegram не принадлежит кабинету.")
    state = core._dialog_state(config, owner_id, contact_id)
    state = await inspect_telegram_boundaries(config, client, contact_id, state)
    context = dict(state.get("context") or {})
    if (contact_excluded(state, contact_id) or not context.get("telegram_owner_paused")
            or context.get("telegram_followup_mode") != "allowed"):
        raise core.DialogError("Возобновление этого диалога недоступно.")
    baseline = int(context["telegram_boundary_checked_id"])
    _save_attempt(config, state, {
        **context, "telegram_owner_paused": False, "telegram_owner_resume_id": baseline,
    }, last_incoming_message_id=max(baseline, int(state.get("last_incoming_message_id") or 0)))


def followup_allowed(state, contact_id):
    context = (state or {}).get("context") or {}
    return (
        not contact_excluded(state, contact_id)
        and not context.get("telegram_owner_paused")
        and context.get("channel") == "telegram"
        and context.get("telegram_followup_mode") == "allowed"
        and int(context.get("confirmed_outbound_id") or 0) > 0
    )


# Expiring, single-use approval for one verified pre-send failure. The digest
# binds both accounts, message ID, exact incoming text and approved response.
# No contact details or private messages in source. No generic replay.
def _reviewed_reply(owner_id, contact_id, message, attempt):
    import hashlib
    if attempt.get("status") != "owner_approved_once" or getattr(message, "edit_date", None):
        return ""
    if datetime.now(core.UTC) >= datetime(2026, 12, 20, 12, tzinfo=core.UTC):
        return ""
    incoming = " ".join(str(message.message or "").split())
    reply = attempt.get("text")
    if not isinstance(reply, str) or not reply or stop_requested(incoming):
        return ""
    material = "\0".join((str(owner_id), str(contact_id), str(message.id), incoming, reply))
    if hashlib.sha256(material.encode()).hexdigest() != "0c5befd4b2e9668fbcaac969ca3b768ac192621f8b43a02d39fffbc7e880195d":
        return ""
    return reply


# Only an explicit rejection before any provider call is replayable. Use
# the existing periodic scan and versioned row, including across restarts.
_BUDGET_DELAYS = (240, 540, 840, 1740, 2640)
_MAX_WAIT = 2 * 3600


def _now():
    return int(datetime.now(core.UTC).timestamp())


def _signature(message):
    import hashlib
    raw = str(getattr(message, "message", "") or "")
    return hashlib.sha256(raw.encode()).hexdigest()


def _same_input(message, attempt):
    return not getattr(message, "edit_date", None) and attempt.get("input") == _signature(message)


async def _alert(client, owner_id, entity, message_id, label):
    # Never notify a prospect, even if a different account was connected.
    from neonia_delegation_policy import PILOT_OWNER
    from telethon.utils import get_display_name
    try:
        if int(owner_id) != PILOT_OWNER or int((await client.get_me()).id) != PILOT_OWNER:
            return False
        name = " ".join(get_display_name(entity).split())[:72] or "Собеседник"
        receipt = await client.send_message(
            "me", f"Неона · {name}\n{label}\nПроверьте чат в Telegram. Сообщение {message_id}.",
            parse_mode=None, link_preview=False)
        return bool(getattr(receipt, "id", None))
    except Exception as exc:
        if core._flood_wait_seconds(exc):
            raise
        print("[NeonaStable] alert_failed", type(exc).__name__, flush=True)
        return False


async def _attention(config, row, client, entity, mid, reason, label):
    ctx = dict(row["context"])
    attempts = dict(ctx.get("inbound_draft_attempts") or {})
    old = attempts.get(str(mid), {})
    if old.get("status") in {"sent", "no_reply"} or old.get("alerted"):
        return
    attempts[str(mid)] = {**old, "reason": reason, "alerted": True,
                          "status": "delivery_unknown" if reason == "delivery_unknown" else "generation_failed"}
    updated = {**ctx, "neona_owner_attention": True, "inbound_draft_attempts": attempts}
    saved = _save_attempt(config, row, updated)
    print("[NeonaStable] owner_attention", reason, flush=True)
    if not await _alert(client, row["owner_telegram_id"], entity, mid, label):
        attempts[str(mid)] = {**attempts[str(mid)], "alerted": False, "notify_after": _now()+240}
        _save_attempt(config, saved, updated)


async def _budget_stop(config, claimed, context, attempts, message_id, client, owner_id, entity,
                       *, message=None, prior=None, can_retry=False):
    key = str(message_id)
    prior = prior or {}
    count = int(prior.get("checks", 0))
    now = _now()
    deadline = int(prior.get("until", now + _MAX_WAIT))
    pending = (can_retry and message is not None and not getattr(message, "edit_date", None)
               and count < len(_BUDGET_DELAYS) and now + _BUDGET_DELAYS[count] < deadline)
    if pending:
        attempts[key] = {"status": "waiting_budget", "reason": "budget_limit",
                         "checks": count+1, "after": now+_BUDGET_DELAYS[count],
                         "until": deadline, "input": _signature(message),
                         "notified": bool(prior.get("notified"))}
    else:
        attempts[key] = {"status": "generation_failed", "reason": "budget_limit"}
    updated = {**context, "inbound_draft_attempts": attempts,
               "neona_owner_attention": True, "neona_budget_notice_id": int(message_id)}
    saved = _save_attempt(config, claimed, updated)
    print("[NeonaStable] inbound_budget_limit pending=", pending, flush=True)
    if pending:
        if not prior.get("notified") and await _alert(client, owner_id, entity, message_id,
                "Не хватает лимита. Проверю его повторно. Если ответите сами, я остановлюсь."):
            attempts[key] = {**attempts[key], "notified": True}
            _save_attempt(config, saved, updated)
    else:
        updated.pop("owner_notice_sent", None)
        await rep.saved_notice(client, owner_id, entity, message_id, updated)


def _separate_expired_proposal(state):
    """Keep a proposal that expired before a confirmed Telegram touch out of booking."""
    context = state.get("context") or {}
    if (state.get("stage") != "awaiting_confirmation" or context.get("meeting_id")
            or not followup_allowed(state, state["contact_telegram_id"])
            or context.get("candidate_dialog_closed") or context.get("telegram_meeting_declined")):
        return state
    try:
        touch = datetime.fromisoformat(context["confirmed_outbound_at"])
        proposed = datetime.fromisoformat(context["proposed_start_at"])
        if (touch.tzinfo is None or proposed.tzinfo is None
                or proposed >= touch or touch > datetime.now(core.UTC)):
            return state
        selected = context.get("owner_manual_schedule_selected_at")
        if selected and datetime.fromisoformat(selected) >= touch:
            return state
    except (KeyError, TypeError, ValueError):
        return state

    # Archive only tentative scheduling fields. Keep all boundaries, refusals,
    # message cursors, previous delivery receipts and attempt records intact.
    clean = dict(context)
    fields = (
        "proposed_start_at", "requested_date", "requested_meeting_date", "requested_time",
        "offered_slots", "meeting_format", "meeting_reason", "meeting_confirmation_pending",
        "owner_selected_date", "owner_selected_time", "owner_manual_schedule_selected_at",
        "owner_manual_schedule_pending_confirmation",
    )
    archive = dict(clean.get("expired_telegram_proposals") or {})
    archive[str(context["confirmed_outbound_id"])] = {
        key: clean.pop(key) for key in fields if key in clean
    }
    clean["expired_telegram_proposals"] = archive
    return {**state, "stage": "idle", "context": clean}


async def process_telegram_turn(config, client, entity, state, message, owner_name):
    """Called from the existing worker with the same dialog row used by acceptance."""
    from secrets import randbits
    from telethon.tl.functions.messages import SendMessageRequest
    from telethon.tl.types import UpdateMessageID, UpdateShortSentMessage
    from neona_inbound_finance import BudgetLimitReached, InboundFinance

    contact_id = int(entity.id)
    owner_id = int(state["owner_telegram_id"])
    state = await inspect_telegram_boundaries(config, client, entity, state)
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

    context.pop("neona_owner_attention", None)
    context.pop("neona_budget_notice_id", None)
    attempts = dict(context.get("inbound_draft_attempts") or {})
    event = str(message_id)
    reviewed = ""
    prior = attempts.get(event) or {}
    now = _now()
    retry = prior.get("status") == "waiting_budget"
    if retry:
        if int(context.get("telegram_boundary_checked_id") or 0) != message_id:
            return False
        if now >= prior["until"] or not _same_input(message, prior):
            await _attention(config, state, client, entity, message_id, "stale",
                             "Время ожидания истекло или сообщение изменилось. Нужен ваш ответ.")
            return False
        if now < prior["after"]:
            return False
    elif (prior.get("status") in {"attempted", "ready", "sending"} and prior.get("started")
          and now - prior["started"] >= 600) or (prior.get("notify_after") and now >= prior["notify_after"]):
        uncertain = prior.get("status") in {"sending", "delivery_unknown"}
        await _attention(config, state, client, entity, message_id,
                         "delivery_unknown" if uncertain else "interrupted",
                         "Нет подтверждения ответа. Автоматический повтор остановлен.")
        return False
    elif event in attempts:
        reviewed = _reviewed_reply(owner_id, contact_id, message, attempts[event])
        if (not reviewed or state.get("stage") != "idle"
                or int(context.get("telegram_boundary_checked_id") or 0) != message_id):
            return False
    context["recent_dialog_text"] = await _recent_context(client, entity, state, message_id)
    attempts[event] = {"status": "attempted", "started": now}
    claimed = _save_attempt(config, state, {**context, "inbound_draft_attempts": attempts})
    finance = InboundFinance(owner_id, contact_id, message_id)
    try:
        scoped = replace(dedicated_config(config, draft_only=False), inbound_finance=finance)
        text = (await core._incoming_message_text(scoped, message)).strip()
        if not text:
            await _attention(config, claimed, client, entity, message_id, "unreadable",
                             "Не удалось прочитать сообщение. Нужен ваш ответ.")
            return False
        if text.startswith(("[Видео.", "[Фото.", "[Голосовое/аудио сообщение.")):
            context = _remember_media(context, message_id, text)
            claimed = _save_attempt(config, claimed, {**context, "inbound_draft_attempts": attempts})
        if not text.startswith(("[Видео.", "[Фото.")) and (stop_requested(text) or _spoken_stop(text)):
            save_stop(config, claimed, {**context, "inbound_draft_attempts": attempts}, message_id)
            return False
        current_turn = {**state, "context": context}
        normalized = _separate_expired_proposal(current_turn)
        expired = normalized is not current_turn
        if expired:
            state = normalized
            context = normalized["context"]
        if expired and not any(char.isalnum() or char in "?？" for char in text):
            # A bare reaction is not an answer to a past scheduling question.
            reply, stage, greeted, updated = "", "idle", bool(state.get("greeted")), context
        elif reviewed:
            reply, stage, greeted = reviewed, "idle", True
            updated = {**context, "neona_v3_last_intent": "answer", "neona_v3_last_action": "continue",
                       "neona_v3_last_reason": "Ответ согласован владельцем"}
        elif not text.startswith(("[Фото.", "[Видео.")) and _declines_meeting(text) and not (rep.request_signal(text, context) and not rep.explicit_decline(text)):
            reply = "" if context.get("telegram_meeting_declined") else "Понимаю. Спасибо за ответ."
            stage, greeted = "idle", bool(state.get("greeted"))
            updated = {**context, "telegram_meeting_declined": True}
        else:
            name = core._first_name(entity, str(context.get("recipient_name") or ""))
            reply, stage, greeted, updated = core._process_message(
                scoped, owner_id, owner_name, contact_id, name, str(getattr(entity, "username", "") or ""),
                text[:4000], message.date, {**state, "context": context},
            )
            if stage == "contact_closed" or updated.get("contact_dialog_closed"):
                save_stop(config, claimed, {**context, "inbound_draft_attempts": attempts}, message_id)
                return False
            reply = _communication_reply(core._sanitize_outbound_reply(reply), text, context, stage, updated)
            if stage == "awaiting_meeting_consent" and not (_is_meeting_offer(reply) or rep.offer(reply)):
                stage = "idle"
            elif not reply and stage == "invited_to_meeting":
                stage, greeted, updated = state.get("stage", "idle"), bool(state.get("greeted")), context
    except MediaError as exc:
        await _attention(config, claimed, client, entity, message_id, "media_unreadable",
                         f"{exc} Нужна ваша проверка.")
        return False
    except BudgetLimitReached:
        await _budget_stop(config, claimed, context, attempts, message_id, client, owner_id, entity,
                           message=message, prior=prior, can_retry=not finance.provider_started and not reviewed)
        raise
    except Exception as exc:
        if core._flood_wait_seconds(exc):
            raise
        await _attention(config, claimed, client, entity, message_id,
                         provider_failure(exc) or "processing_error",
                         "Не удалось подготовить ответ. Нужен ваш ответ.")
        raise core.DialogError("Обработка остановлена до отправки.") from exc
    if not reply:
        if updated.get("neona_owner_attention") and not updated.get("contact_dialog_closed"):
            updated.pop("owner_notice_sent", None)
            await rep.saved_notice(client, owner_id, entity, message_id, updated)
        attempts[event] = {"status": "no_reply"}
        _save_attempt(config, claimed, {**context, **updated, "inbound_draft_attempts": attempts},
                      stage=stage, greeted=greeted, last_incoming_message_id=message_id)
        return False

    attempts[event] = {"status": "ready", "text": reply, "started": _now()}
    prepared = _save_attempt(config, claimed, {**context, "inbound_draft_attempts": attempts})
    if not await _latest_is(client, entity, message_id):
        latest_state = core._dialog_state(config, owner_id, contact_id)
        await inspect_telegram_boundaries(config, client, entity, latest_state, after_id=message_id)
        return False
    current = core._dialog_state(config, owner_id, contact_id)
    if not followup_allowed(current, contact_id) or current.get("updated_at") != prepared["updated_at"]:
        return False
    attempts[event] = {"status": "sending", "text": reply, "started": _now()}
    sending = _save_attempt(config, prepared, {**context, "inbound_draft_attempts": attempts})
    peer = await client.get_input_entity(entity)
    if not await _latest_is(client, entity, message_id):
        latest_state = core._dialog_state(config, owner_id, contact_id)
        await inspect_telegram_boundaries(config, client, entity, latest_state, after_id=message_id)
        return False
    latest_state = core._dialog_state(config, owner_id, contact_id)
    if (not followup_allowed(latest_state, contact_id)
            or latest_state["updated_at"] != sending["updated_at"]
            or core.telegram_automatic_cutover(owner_id) != cutover):
        return False
    if reviewed:
        last = await client.get_messages(entity, limit=1)
        if (not last or last[0].out or last[0].sender_id != contact_id
                or _reviewed_reply(owner_id, contact_id, last[0],
                                   {"status": "owner_approved_once", "text": reviewed}) != reviewed):
            return False
    random_id = randbits(63)
    if retry:
        latest = await client.get_messages(entity, limit=1)
        if (not latest or latest[0].out or latest[0].sender_id != contact_id
                or int(latest[0].id) != message_id or not _same_input(latest[0], prior)):
            return False
    try:
        receipt = await client(SendMessageRequest(
            peer=peer, message=reply, random_id=random_id, no_webpage=True,
        ))
        reply_id = receipt.id if isinstance(receipt, UpdateShortSentMessage) else next((
            item.id for item in getattr(receipt, "updates", [])
            if isinstance(item, UpdateMessageID) and item.random_id == random_id
        ), 0)
        if not reply_id or not await core._verified_sent_message(client, entity, contact_id, reply_id):
            raise core.DialogError("Отправка ответа Неоны не подтверждена.")
    except Exception as exc:
        if core._flood_wait_seconds(exc):
            raise
        await _attention(config, sending, client, entity, message_id, "delivery_unknown",
                         "Telegram не подтвердил отправку. Чтобы избежать дубля, повтор отключён.")
        # Let the worker apply its normal Telegram flood/connection handling.
        raise
    if updated.get("neona_owner_attention"):
        await rep.saved_notice(client, owner_id, entity, message_id, updated)
    attempts[event] = {"status": "sent", "reply_id": reply_id}
    _save_attempt(config, sending, {
        **context, **updated, "inbound_draft_attempts": attempts,
        "last_reply_id": reply_id, "last_reply_text": reply, "last_reply_verified": True,
        "telegram_meeting_offered": bool(stage == "awaiting_meeting_consent"
                                         or context.get("telegram_meeting_offered")
                                         or _is_meeting_offer(core._normalize_intent_text(reply))),
    }, stage=stage, greeted=greeted, last_incoming_message_id=message_id)
    return True


async def _run_telegram_acceptance(args):
    from agency_access_control import is_agency_access_revoked
    from neonia_delegation_policy import PILOT_OWNER

    owner_id = PILOT_OWNER if args.resume_owner_control else core.telegram_acceptance_owner_id()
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
        if args.resume_owner_control:
            await resume_telegram_dialog(config, client, owner_id, args.contact_id)
            return {"status": "resumed"}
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
    parser.add_argument("--owner-name")
    parser.add_argument("--contact-id", type=int, required=True)
    parser.add_argument("--message-id", type=int)
    parser.add_argument("--kind", choices=("text", "voice", "video", "photo"))
    parser.add_argument("--resume-owner-control", action="store_true")
    args = parser.parse_args()
    if not args.resume_owner_control and not (args.owner_name and args.message_id and args.kind):
        parser.error("Draft preparation needs --owner-name, --message-id and --kind.")
    try:
        result = asyncio.run(_run_telegram_acceptance(args))
    except Exception as exc:
        wait = core._flood_wait_seconds(exc)
        if wait:
            raise SystemExit(f"FloodWait: {wait} seconds") from None
        raise SystemExit(f"Acceptance failed: {type(exc).__name__}") from None
    print(f"Telegram status: {result['status']}")
    raise SystemExit(0 if result["status"] in {"draft", "resumed"} else 1)
