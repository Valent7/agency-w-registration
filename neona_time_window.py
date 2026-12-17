"""Recognize availability after a call invitation. Never book or send here."""
from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo

_MSK = ZoneInfo("Europe/Moscow")
_WINDOW = re.compile(
    r"(?:(?:добрый (?:день|вечер)|доброе утро|здравствуйте|привет)[,.! ]+)?"
    r"(?:(?:да|давайте|могу|мне удобно|удобно|можно)[, ]+)?"
    r"(?:(?P<day>сегодня|завтра|послезавтра)[, ]+)?"
    r"после\s+(?P<hour>[01]?\d|2[0-3])(?:[:.](?P<minute>[0-5]\d))?"
    r"(?:\s*час(?:а|ов)?)?(?:\s+(?P<zone>мск|по москве|по берлину))?[.! ]*",
    re.I,
)
_INVITE = re.compile(
    r"\b(?:когда|во сколько|в какое время|вам удобно|давайте|предлагаю|хотите)"
    r"[^?!\.]{0,90}\b(?:созвон|встрет|встреч|поговор|позвон|звонок)|"
    r"\b(?:созвонимся|встретимся)\s*\?", re.I,
)


def window_request(outgoing, text, *, scheduling=False):
    if not isinstance(text, str) or not text:
        return None
    if not scheduling and not _INVITE.search(outgoing or ""):
        return None
    match = _WINDOW.fullmatch(" ".join(text.split()))
    if not match:
        return None
    return (match["day"] or "").lower(), int(match["hour"]), int(match["minute"] or 0), (match["zone"] or "").lower()


def clarification(hour, minute):
    return (f"Спасибо! После {hour:02}:{minute:02} — поняла. "
            "Подскажите, пожалуйста, дату и точное время созвона по Москве?")


def preview(history):
    """Only for the two adjacent messages in the director-selected chat."""
    if len(history) < 2:
        return ""
    previous, current = history[-2:]
    if previous.get("direction") != "от владельца" or current.get("direction") != "от контакта":
        return ""
    request = window_request(previous.get("text"), current.get("text"))
    return clarification(*request[1:3]) if request else ""


def respond(context, stage, text, message_dt, *, free, now=None):
    if stage not in {"idle", "awaiting_meeting_consent", "invited_to_meeting",
                     "collecting_meeting_details", "awaiting_confirmation", "awaiting_slot_choice"}:
        return None
    if (context.get("channel") != "telegram" or not context.get("confirmed_outbound_id")
            or context.get("telegram_followup_mode") != "allowed" or context.get("meeting_id")
            or context.get("telegram_owner_paused") or context.get("telegram_meeting_declined")
            or context.get("contact_boundary") in {"owner_only", "do_not_contact"}):
        return None
    rows = (context.get("recent_dialog_text") or "").splitlines()
    previous = ""
    if (len(rows) >= 2 and rows[-2].startswith("Исходящее сообщение: ")
            and rows[-1] == "Человек: " + " ".join(text.split())):
        previous = rows[-2].split(": ", 1)[1]
    request = window_request(previous, text, scheduling=stage != "idle")
    if not request:
        return None
    day, hour, minute, zone = request
    updated = dict(context)
    for key in ("requested_meeting_date", "proposed_start_at", "offered_slots",
                "meeting_confirmation_pending", "meeting_format", "requested_time", "requested_date"):
        updated.pop(key, None)
    updated["telegram_meeting_offered"] = True
    updated["contact_timezone"] = "Europe/Moscow"
    fallback = clarification(hour, minute), "collecting_meeting_details", True, updated
    # A Telegram timestamp is an instant. It does not identify the speaker's zone.
    if not zone or not day or not message_dt.tzinfo:
        return fallback
    local = ZoneInfo("Europe/Berlin") if zone == "по берлину" else _MSK
    target = message_dt.astimezone(local).date() + timedelta(
        days={"сегодня": 0, "завтра": 1, "послезавтра": 2}[day])
    lower = datetime.combine(target, datetime.min.time(), local).replace(hour=hour, minute=minute)
    now = now or datetime.now(timezone.utc)
    options = []
    for step in range(1, 7):
        candidate = lower + timedelta(minutes=30 * step)
        if candidate.date() != target:
            break
        utc = candidate.astimezone(timezone.utc)
        if (utc.astimezone(local) != candidate or utc <= lower.astimezone(timezone.utc)
                or utc < now + timedelta(hours=1)):
            continue
        try:
            if free(utc):
                options.append(utc)
        except Exception:
            return fallback
        if len(options) == 2:
            break
    if not options:
        return fallback
    updated["offered_slots"] = [t.isoformat() for t in options]
    choices = " или ".join(f"{i}) {t.astimezone(_MSK):%d.%m в %H:%M}" for i, t in enumerate(options, 1))
    return f"Спасибо! По Москве свободно {choices}. Какое время вам удобно?", "awaiting_slot_choice", True, updated
