"""Read-only Telegram verification for an owner-confirmed manual Story reply."""
from datetime import datetime, timedelta, timezone

UTC = timezone.utc


class ConfirmationProblem(RuntimeError):
    """Only fixed, user-facing messages. Never pass on a provider exception."""


def check_state(state, contact, story, message_id=0):
    from neona_telegram_contact_boundaries import contact_excluded
    row = state or {}
    ctx = row.get("context") or {}
    if (contact_excluded(state, contact)
            or row.get("stage") in {"paused", "closed", "private", "personal", "excluded", "owner_only"}
            or ctx.get("telegram_followup_mode") not in (None, "", "allowed")
            or ctx.get("contact_boundary") not in (None, "", "allowed")
            or ctx.get("channel") not in (None, "", "telegram")
            or any(ctx.get(key) for key in ("telegram_owner_paused", "owner_paused",
                   "owner_outgoing_fence_id", "personal", "private", "excluded", "contact_stop_message_id"))):
        raise ConfirmationProblem("Для этого диалога действует ограничение. Неона не подключена.")
    if message_id:
        last = max(int(ctx.get(k) or 0) for k in (
            "confirmed_outbound_id", "story_reply_message_id", "first_message_id"))
        same = (int(ctx.get("story_reply_message_id") or 0) == message_id
                and int(ctx.get("story_id") or 0) == story)
        if last > message_id or (last == message_id and not same) or (
                not same and int(row.get("last_incoming_message_id") or 0) > message_id):
            raise ConfirmationProblem("В диалоге уже есть более новые события. Его состояние сохранено.")


def check_workspace(owner, contact, story):
    import telegram_scout_worker as storage
    from neonia_pilot_daily import morning_access
    if not morning_access(owner) or min(owner, contact, story) <= 0 or owner == contact:
        raise ConfirmationProblem("Подтверждение для этого кабинета недоступно.")
    workspace, version = storage._workspace_state(owner)
    if not workspace or not version:
        raise ConfirmationProblem("Не удалось проверить ограничения кабинета.")
    if contact in storage._blocked_ids(workspace) or any(
        item.get("action") == "dismissed" and int(item.get("telegram_id") or 0) == contact
        and int(item.get("story_id") or 0) == story
        for item in workspace.get("story_rotation_history", []) if isinstance(item, dict)
    ):
        raise ConfirmationProblem("Контакт или Story исключены. Настройки не изменены.")
    return workspace


async def verify(client, owner, contact, story, text, since, username=""):
    """Never infer sending from a draft, chat name or plain direct message."""
    if not await client.is_user_authorized():
        raise ConfirmationProblem("Истекла авторизация Telegram в этом кабинете.")
    me = await client.get_me()
    if getattr(me, "id", None) != owner:
        raise ConfirmationProblem("Аккаунт Telegram не совпадает с кабинетом.")
    peer = None
    if username:
        try:
            resolved = await client.get_input_entity("@" + username.lstrip("@"))
        except ValueError:
            resolved = None
        if resolved is not None and getattr(resolved, "user_id", None) == contact:
            peer = resolved
    if peer is None:
        # StringSession does not retain the user cache of the feed client.
        # Only use a private dialog matching the saved numeric author ID.
        async for dialog in client.iter_dialogs(limit=100):
            if dialog.is_user and dialog.id == contact:
                peer = dialog.input_entity
                break
    if peer is None or getattr(peer, "user_id", None) != contact:
        raise ConfirmationProblem("Чат автора не найден в подключённом Telegram.")
    expected = " ".join(text.split())
    matches = []
    linked = False
    latest_out = 0
    now = datetime.now(UTC)
    async for msg in client.iter_messages(peer, limit=100):
        if not msg.out or getattr(getattr(msg, "peer_id", None), "user_id", None) != contact:
            continue
        if not msg.date or msg.date < since or msg.date > now or now - msg.date > timedelta(days=1):
            continue
        latest_out = max(latest_out, msg.id)
        header = getattr(msg, "reply_to", None)
        sid = getattr(header, "story_id", 0) or getattr(header, "reply_to_story_id", 0)
        if sid != story or getattr(getattr(header, "peer", None), "user_id", None) != contact:
            continue
        linked = True
        if expected and " ".join((msg.message or "").split()) == expected and msg.id > 0:
            matches.append(msg)
    if not linked:
        raise ConfirmationProblem("В Telegram не найден исходящий ответ именно на эту Story за последние сутки. Обычное сообщение в чате не подходит.")
    if not matches:
        raise ConfirmationProblem("Текст отличается. Вставьте в поле точный текст уже отправленного ответа и подтвердите ещё раз.")
    if len(matches) != 1 or matches[0].id != latest_out:
        raise ConfirmationProblem("Найдено несколько совпадений или более новое исходящее. Диалог оставлен без изменений.")
    return matches[0].id, matches[0].date.astimezone(UTC).isoformat()


def recent_choices(history, sent, now):
    """Recover only a displayed Story in this owner's saved workspace."""
    ignored = set()
    shown = {}
    for entry in [*history, *sent]:
        if not isinstance(entry, dict):
            continue
        try:
            pair = int(entry.get("telegram_id") or 0), int(entry.get("story_id") or 0)
            if min(pair) <= 0:
                continue
            if entry.get("action") in ("dismissed", "replied") or entry.get("kind") == "story_reply":
                ignored.add(pair)
            elif entry.get("action") == "shown":
                at = datetime.fromisoformat(entry["at"])
                if timedelta(0) <= now - at <= timedelta(days=1):
                    shown[pair] = {**entry, "date": at.replace(microsecond=0).isoformat()}
        except (ValueError, KeyError, TypeError):
            continue
    return [item for pair, item in reversed(shown.items()) if pair not in ignored]
