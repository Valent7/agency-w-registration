"""Bounded public reading from exactly the Telegram source chosen by the owner."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import re

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import User

import telegram_scout_worker as storage
from neonia_daily_source import selected_chat_details, source_signature
from neonia_delegation_policy import risk_signal
from neonia_pilot_daily import _find_telegram_wait, TASK_TABLE

COMPETITOR = re.compile(
    r"\b(?:разрабатываю|разрабатываем|продаю|продаём|предлагаю|предлагаем|создаю|создаём)\b"
    r".{0,70}\b(?:ии[- ]агент\w*|ai[- ]agent\w*|услуг\w* автоматизац\w*)\b", re.I
)


def _normalized(value):
    return " ".join(re.findall(r"[^\W_]+", str(value or "").casefold()))


def _audience_phrases(approved):
    """Use literal observable phrases from the owner's approved portrait."""
    if not isinstance(approved, dict):
        return ()
    summary = approved.get("summary") or ""
    try:
        profile = json.loads(summary)
    except (ValueError, TypeError):
        profile = {}
    if isinstance(profile, dict):
        entries = profile.get("observable_telegram_signals") or profile.get("observable_public_signals") or []
    else:
        entries = []
    terms = {_normalized(entry) for entry in entries if isinstance(entry, str)}
    if not terms:
        # Legacy free-text portraits can explicitly list observable expressions.
        match = re.search(r"(?im)^\s*(?:наблюдаемые признаки telegram|признаки поиска telegram)\s*:\s*(.+)$", str(summary))
        if match:
            terms = {_normalized(entry) for entry in match.group(1).split(";")}
        else:
            # Previously approved portraits may be prose rather than a structured form.
            # Only use a recognizable audience phrase if the owner approved that phrase.
            audience = f" {_normalized(summary)} "
            terms = {phrase for phrase in (
                "сетевой бизнес", "сетевой маркетинг", "сетевые предприниматели",
                "владельцы бизнеса", "малый бизнес", "интернет бизнес",
                "интернет магазин", "набор партнеров", "набор партнёров",
                "обучение команды", "наставник предпринимателей",
            ) if f" {phrase} " in audience}
    return tuple(sorted(term for term in terms if 2 <= len(term.split()) <= 12))


def _matches_audience(term, text):
    if f" {term} " in text:
        return True
    if term in {"сетевой бизнес", "сетевой маркетинг", "сетевые предприниматели"}:
        return bool(re.search(r"\bсетевик\w*\b|\bреферальн\w+ ссылк\w*\b|"
                              r"\bсетев\w+ маркетинг\w*\b", text))
    return False


async def _read(session, api_id, api_hash, chat, min_id, offset_id):
    client = TelegramClient(StringSession(session), api_id, api_hash,
        flood_sleep_threshold=0, receive_updates=False, request_retries=0,
        connection_retries=0, auto_reconnect=False)
    try:
        await client.connect()
        entity = await client.get_entity(chat["username"].lstrip("@"))
        if int(entity.id) != int(chat["chat_id"]) or not entity.username:
            raise RuntimeError("Telegram не подтвердил точный выбранный источник.")
        return [message async for message in client.iter_messages(entity, limit=60, min_id=min_id,
                                                                  offset_id=offset_id,
                                                                  reverse=bool(min_id))]
    finally:
        await client.disconnect()


def find_candidates(owner_id, state, approved, session, limit, excluded):
    chat = selected_chat_details(state)
    if not chat:
        raise RuntimeError("Выберите и сохраните Telegram-группу или канал.")
    if not chat.get("username"):
        raise RuntimeError("У выбранного сообщества нет доступной публичной ссылки.")
    terms = _audience_phrases(approved)
    if not terms:
        raise RuntimeError("В утверждённом портрете нужны наблюдаемые выражения для бесплатного поиска Telegram.")
    now = datetime.now(timezone.utc)
    _find_telegram_wait(owner_id, now)
    key = str(chat["chat_id"])
    progress = dict((state.get("source_progress") or {}).get("public_message_checkpoints") or {})
    checkpoint = dict(progress.get(key) or {})
    newest = int(checkpoint.get("newest") or 0)
    oldest = int(checkpoint.get("oldest") or 0)
    api_id, api_hash = storage._telegram_api_credentials()
    try:
        messages = asyncio.run(asyncio.wait_for(_read(session, api_id, api_hash, chat, newest, 0), 35))
        if not messages and oldest and not checkpoint.get("older_exhausted"):
            messages = asyncio.run(asyncio.wait_for(_read(session, api_id, api_hash, chat, 0, oldest), 35))
            if not messages:
                checkpoint["older_exhausted"] = True
    except FloodWaitError as exc:
        observed = datetime.now(timezone.utc)
        storage._sb_post(TASK_TABLE, {
            "owner_telegram_id": owner_id, "assignment": "Пауза Telegram",
            "task_kind": "neonia_telegram_floodwait", "status": "В работе",
            "result": {"seconds": exc.seconds, "observed_at": observed.isoformat(),
                       "until": (observed + timedelta(seconds=exc.seconds)).isoformat()},
        })
        raise RuntimeError(f"Telegram приостановил поиск на {exc.seconds} сек.") from None
    if messages:
        checkpoint["newest"] = max(newest, max(message.id for message in messages))
        checkpoint["oldest"] = min(oldest or messages[-1].id, min(message.id for message in messages))
    progress[key] = checkpoint
    known_names, known_usernames = set(), set()
    for person in state.get("candidates") or []:
        if int(person.get("telegram_id") or 0) in excluded:
            known_names.add(_normalized(person.get("name")))
            known_usernames.add(_normalized(person.get("username")))
    found = []
    fingerprint_counts = Counter(
        _normalized(message.message) for message in messages if not message.fwd_from and message.message
    )
    blocked_authors = {
        message.sender_id for message in messages
        if not message.fwd_from and (risk_signal(message.message) or COMPETITOR.search(message.message or ""))
    }
    for message in sorted(messages, key=lambda message: message.date, reverse=True):
        user = message.sender
        if not isinstance(user, User) or not user.username or user.id in excluded or user.id in blocked_authors:
            continue
        if user.bot or user.deleted or user.is_self or user.scam or user.fake or message.fwd_from or message.via_bot_id:
            continue
        name = " ".join(filter(None, (user.first_name, user.last_name)))
        if not name or _normalized(name) in known_names or _normalized(user.username) in known_usernames:
            continue
        content = _normalized(message.message)
        if fingerprint_counts[content] > 3 or not re.search(
            r"\b(?:я|мы|мой|моя|наш|наша|руковожу|приглашаю|набираю|запускаю)\b", content
        ):
            continue
        text = f" {content} "
        matched = next((term for term in terms if _matches_audience(term, text)), None)
        if not matched:
            continue
        url = f"https://t.me/{chat['username'].lstrip('@')}/{message.id}"
        date = message.date.date().isoformat()
        found.append({
            "telegram_id": user.id, "name": name, "first_name": user.first_name or "",
            "username": user.username, "source_chat_id": int(key), "source_chat_title": chat["title"],
            "source": f"Telegram: {chat['title']}", "source_type": "telegram_chat",
            "public_info": f"В собственном сообщении от {date} автор говорит о теме «{matched}».",
            "business_evidence": [url],
            "recommendation": f"Авторское сообщение содержит утверждённый признак ЦА: {matched}.",
            "telegram_activity_label": f"Публичное сообщение от {date}",
            "status": "Выдан Неонией", "work_state": "available",
        })
        excluded.add(user.id)
        known_names.add(_normalized(name))
        known_usernames.add(_normalized(user.username))
        if len(found) == limit:
            break
    summary = f"{chat['title']}: проверено сообщений {len(messages)}, найдено {len(found)}."
    if messages and not any(isinstance(message.sender, User) for message in messages):
        summary += " В полученных записях Telegram не показал персональных авторов."
    return found, progress, {
        "ok": True, "source_mode": "chats", "source_chat_id": int(key),
        "source_signature": source_signature("chats", int(key)),
        "checked_detail": len(messages), "candidate_ids": [card["telegram_id"] for card in found],
        "message": summary,
    }
