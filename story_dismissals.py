"""Telegram Stories only. Dismissals belong to one owner's encrypted workspace."""


def dismissed_authors(history):
    return {
        int(row["telegram_id"]) for row in history or ()
        if isinstance(row, dict) and row.get("action") == "dismissed"
        and str(row.get("telegram_id", "")).isdecimal() and int(row["telegram_id"]) > 0
    }


def stored_dismissals(owner_id):
    from telegram_scout_worker import _workspace_state
    state, _ = _workspace_state(owner_id)
    if not state:
        raise RuntimeError("Не удалось проверить исключённых авторов сторис. Поиск приостановлен.")
    return dismissed_authors(state.get("story_rotation_history"))


def retain_history(history):
    """Keep the rolling activity log plus one permanent dismissal per author."""
    latest = {}
    ordinary = []
    for row in history:
        if not isinstance(row, dict):
            continue
        if row.get("action") == "dismissed":
            latest[str(row.get("telegram_id"))] = row
        else:
            ordinary.append(row)
    return sorted([*latest.values(), *ordinary[-2000:]], key=lambda row: str(row.get("at") or ""))
