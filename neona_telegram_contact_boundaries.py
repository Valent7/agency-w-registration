"""Contact exclusions for the existing Telegram cabinet."""
import os

from neona_telegram_dialogs import DialogError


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


def check_telegram_outreach_allowed(owner_id, contact_id, get_rows):
    rows = get_rows("agency_dialog_states", {
        "owner_telegram_id": f"eq.{int(owner_id)}",
        "contact_telegram_id": f"eq.{int(contact_id)}",
        "select": "stage,context", "limit": 1,
    })
    if contact_excluded(rows[0] if rows else None, contact_id):
        raise DialogError("Собеседник исключён из сообщений Агентства W.")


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

