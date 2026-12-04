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


# Expressions describe the same observable activity in Russian. A concept
# can participate in matching only if the approved portrait mentions it.
ACTIVITIES = (
    ("Сетевой бизнес", r"сетев\w* (?:бизнес\w*|маркетинг\w*|предпринимател\w*)|сетевик\w*|mlm|млм",
     r"партн[её]р\w* программ\w*|сетев\w* команд\w*|дистрибьютор\w*|структур\w* партн[её]р\w*",
     "помощь с повторяющимися вопросами новых партнёров", "Как у вас обычно проходит знакомство новых партнёров с командой?"),
    ("Владельцы бизнеса", r"владельц\w* бизнеса|владелец бизнеса|мал\w* бизнес\w*|предпринимател\w*|собственник\w*",
     r"основател\w*|соосновател\w*|собственник\w*|владелец|запуск\w* (?:сервис\w*|бизнес\w*|компани\w*)",
     "помощь с типовыми обращениями клиентов", "Как устроена работа с первыми обращениями в вашем проекте?"),
    ("Интернет-бизнес", r"интернет бизнес\w*|онлайн бизнес\w*|интернет магазин\w*|онлайн магазин\w*|маркетплейс\w*",
     r"(?:интернет|онлайн) магазин\w*|магазин\w* на маркетплейс\w*|селлер\w*|прода[её]м через сайт",
     "помощь с типовыми вопросами о заказах", "Какие вопросы о заказах вам приходится разъяснять чаще всего?"),
    ("Набор и обучение команды", r"набор\w* партн[её]р\w*|обучен\w* команд\w*|обучен\w* партн[её]р\w*|наставник\w*|лидер\w* команд\w*",
     r"набор\w* в команд\w*|подключен\w* партн[её]р\w*|обучен\w* новичк\w*|наставник\w*|куратор\w* (?:команд\w*|по формированию|по обучению)|адаптац\w* новых",
     "помощь с повторяющимися вопросами при обучении и подключении", "Что обычно вызывает больше всего вопросов у новичков?"),
)
AUTHOR_ACTIVITY = re.compile(
    r"^(?:владелец|собственник\w*|основател\w*|соосновател\w*|куратор\w*|наставник\w*|дистрибьютор\w*|селлер\w*)\b"
    r"|^(?:я )?[а-яё]+ [а-яё]+ (?:куратор\w*|наставник\w*|основател\w*)\b"
    r"|\b(?:провожу|проводим|обучаю|обучаем|консультирую|консультируем|руковожу|запускаю|запускаем"
    r"|управляю|приглашаю|набираю|работаю|работаем|предлагаю|предлагаем|открываю|открываем|продаю|продаём)\b"
    r"|\b(?:мой|моя|моё|наш|наша|наше)\s+(?:проект\w*|команд\w*|магазин\w*|компани\w*|бизнес\w*)\b"
)
UNATTRIBUTED = re.compile(r"^(?:ищу|ищем) (?:работу|вакансию)|^(?:пример|цитата|пересказ|чужая вакансия)\b")


def _approved_activities(approved):
    summary = (approved or {}).get("summary") or ""
    try:
        profile = json.loads(summary)
    except (ValueError, TypeError):
        profile = None
    if isinstance(profile, dict):
        signals = [
            entry for key in ("observable_telegram_signals", "observable_public_signals")
            for entry in (profile.get(key) or []) if isinstance(entry, str)
        ]
        audience = _normalized(" ".join([str(profile.get("who_is_this") or ""), *signals]))
    else:
        audience = _normalized(summary)
    return tuple(activity for activity in ACTIVITIES if re.search(rf"\b(?:{activity[1]})\b", audience))


def _attributed_activity(activities, content):
    # A Telegram author alone does not establish that the business is theirs.
    # Require an attributed role, owned project or description of their work.
    for excerpt in re.split(r"[\n.!?;]+", content or ""):
        phrase = _normalized(excerpt)
        if not phrase or UNATTRIBUTED.search(phrase) or not AUTHOR_ACTIVITY.search(phrase):
            continue
        for activity in activities:
            if re.search(rf"\b(?:{activity[1]}|{activity[2]})\b", phrase):
                return activity, " ".join(excerpt.split())[:220]
    return None


def render_candidate_card(st, card):
    if card.get("source_type") != "telegram_chat" or not card.get("username"):
        return
    with st.expander(card.get("name") or "Кандидат"):
        st.text(f"Контакт: @{card['username']}")
        st.link_button("Профиль Telegram", f"https://t.me/{card['username']}")
        for label, field in (
            ("Подтверждённое наблюдение", "public_info"),
            ("Сегмент ЦА", "audience_segment"),
            ("Основание", "recommendation"),
            ("Возможная польза (предположение)", "possible_product_benefit"),
            ("Повод для разговора", "conversation_starter"),
        ):
            if card.get(field):
                st.text(f"{label}: {card[field]}")
        for url in card.get("business_evidence") or []:
            if isinstance(url, str) and url.startswith("https://t.me/"):
                st.link_button("Авторская публикация", url)
        st.text(f"Статус: {card.get('status') or 'Выдан Неонией'}")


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
    activities = _approved_activities(approved)
    if not activities:
        raise RuntimeError("В утверждённом портрете не распознаны поддерживаемые признаки для поиска в Telegram.")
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
        if fingerprint_counts[content] > 3:
            continue
        evidence = _attributed_activity(activities, message.message)
        if evidence is None:
            continue
        (segment, _, _, benefit, starter), excerpt = evidence
        url = f"https://t.me/{chat['username'].lstrip('@')}/{message.id}"
        date = message.date.date().isoformat()
        found.append({
            "telegram_id": user.id, "name": name, "first_name": user.first_name or "",
            "username": user.username, "source_chat_id": int(key), "source_chat_title": chat["title"],
            "source": f"Telegram: {chat['title']}", "source_type": "telegram_chat",
            "profile_url": f"https://t.me/{user.username}",
            "public_info": f"Авторское сообщение от {date}: «{excerpt}»",
            "audience_segment": segment,
            "business_evidence": [url],
            "recommendation": f"Автор связывает себя с деятельностью из сегмента «{segment}».",
            "possible_product_benefit": benefit,
            "conversation_starter": starter,
            "telegram_activity_label": f"Публичное сообщение от {date}",
            "status": "Выдан Неонией", "work_state": "available",
        })
        excluded.add(user.id)
        known_names.add(_normalized(name))
        known_usernames.add(_normalized(user.username))
        if len(found) == limit:
            break
    summary = f"{chat['title']}: проверено сообщений {len(messages)}, найдено {len(found)}."
    if not messages:
        summary += " В доступной странице нет новых материалов."
    elif not found:
        summary += " Среди доступных записей нет новых авторов с подтверждённым признаком ЦА."
    if messages and not any(isinstance(message.sender, User) for message in messages):
        summary += " В полученных записях Telegram не показал персональных авторов."
    return found, progress, {
        "ok": True, "source_mode": "chats", "source_chat_id": int(key),
        "source_signature": source_signature("chats", int(key)),
        "checked_detail": len(messages), "candidate_ids": [card["telegram_id"] for card in found],
        "message": summary,
    }
