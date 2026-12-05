"""One source of truth for the Neonia daily five.

Choosing Telegram chat means *only that chat*. Never quietly fall back to
personal contacts or another chat. Read and compare the source of saved
Stagirite daily batches against the owner's durable workspace preference.
"""

PILOT_RUN_TASK = "neonia_v85_scan_run"

CANDIDATE_POLICY_VERSION = "network-non-ai-v2"


def owner_source(state):
    mode = str((state or {}).get("daily_source_mode") or "contacts").strip().lower()
    if mode != "chats":
        return "contacts", None
    value = (state or {}).get("selected_source_chat")
    try:
        chat_id = int(value)
    except (TypeError, ValueError):
        return "chats", None
    return "chats", chat_id if chat_id > 0 else None


def source_signature(mode, chat_id=None):
    """Signature includes policy version so stale daily batches are rebuilt."""
    if mode == "contacts":
        return f"contacts:{CANDIDATE_POLICY_VERSION}"
    if mode == "chats" and chat_id is not None:
        try:
            cid = int(chat_id)
        except (ValueError, TypeError):
            return f"chats:unset:{CANDIDATE_POLICY_VERSION}"
        return (
            f"chats:{cid}:{CANDIDATE_POLICY_VERSION}"
            if cid > 0
            else f"chats:unset:{CANDIDATE_POLICY_VERSION}"
        )
    return f"chats:unset:{CANDIDATE_POLICY_VERSION}"


def matches_daily_batch(batch, mode, chat_id=None):
    if not isinstance(batch, dict) or not batch.get("candidate_ids"):
        return False
    expected = source_signature(mode, chat_id)
    actual = str(batch.get("source_signature") or "")
    if mode == "chats":
        # Old policy signatures are deliberately invalidated after a targeting change.
        return actual == expected and ":unset:" not in expected
    # For contacts, only the current policy signature is valid.
    # This forces today's old AI-heavy batch to be rebuilt once.
    return actual == expected


def selected_chat_details(state):
    mode, selected = owner_source(state)
    if mode != "chats" or selected is None:
        return None
    for chat in (state or {}).get("chats", []) or []:
        if not isinstance(chat, dict):
            continue
        try:
            if int(chat.get("chat_id")) != selected:
                continue
        except (TypeError, ValueError):
            continue
        if chat.get("type") in {"Группа", "Супергруппа", "Канал"}:
            return chat
    return None


def queue_summary(progress, mode, chat_id, daily, contacts=(), processed=(), *, chat_title=None):
    """Project the selected queue and the matching Stagirite batch for display."""
    progress = progress if isinstance(progress, dict) else {}
    daily = daily or {}
    today = len(set(daily.get("candidate_ids") or ())) if (
        daily.get("active") and not daily.get("fallback_from_group")
    ) else 0
    if mode == "chats":
        checkpoint = (progress.get("public_message_checkpoints") or {}).get(str(chat_id)) or {}
        title = chat_title or progress.get("preferred_chat_title") or "выбранное сообщество"
        available = checkpoint.get("telegram_recent_count")
        if available is None and checkpoint.get("members_exhausted"):
            available = checkpoint.get("member_offset", 0)
        return {"source": f"Telegram-чат: {title}", "metrics": (
            ("Доступный список участников", available if available is not None else "Не подтверждён"),
            ("Позиций участников прочитано", checkpoint.get("member_offset", 0)),
            ("Архив публикаций", "Исчерпан" if checkpoint.get("older_exhausted") else "Доступен для поиска"),
            ("Сегодня", today),
        )}
    ids = {str(c["telegram_id"]) for c in contacts if isinstance(c, dict) and c.get("telegram_id")}
    done = len(ids.intersection(map(str, processed)))
    return {"source": "Личные контакты Telegram", "metrics": (
        ("Всего", len(ids)), ("Отработано", done), ("Осталось", len(ids) - done), ("Сегодня", today),
    )}
