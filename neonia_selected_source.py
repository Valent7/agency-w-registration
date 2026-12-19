"""Bounded public reading from exactly the Telegram source chosen by the owner."""
import asyncio
from contextlib import contextmanager
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

from telethon import TelegramClient
from telethon.errors import ChatAdminRequiredError, FloodWaitError, RPCError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetParticipantsRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import ChannelParticipantsRecent, User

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
    ("Сетевой бизнес", r"сетев\w* (?:бизнес\w*|маркетинг\w*|предпринимател\w*)|сетевик\w*|mlm|млм|прямые продажи",
     r"партн[её]р\w* программ\w*|сетев\w* команд\w*|дистрибьютор\w*|структур\w* партн[её]р\w*|независим\w* представитель|сетев\w* структур\w*",
     "помощь с повторяющимися вопросами новых партнёров", "Как у вас обычно проходит знакомство новых партнёров с командой?"),
    ("Владельцы бизнеса", r"владельц\w* бизнеса|владелец бизнеса|мал\w* бизнес\w*|предпринимател\w*|собственник\w*",
     r"основател\w*|соосновател\w*|собственник\w*|владелец|founder|co founder|запуск\w* (?:сервис\w*|бизнес\w*|компани\w*)",
     "помощь с типовыми обращениями клиентов", "Как устроена работа с первыми обращениями в вашем проекте?"),
    ("Интернет-бизнес", r"интернет бизнес\w*|онлайн бизнес\w*|интернет магазин\w*|онлайн магазин\w*|маркетплейс\w*",
     r"(?:интернет|онлайн) магазин\w*|магазин\w* на маркетплейс\w*|селлер\w*|прода[её]м через сайт",
     "помощь с типовыми вопросами о заказах", "Какие вопросы о заказах вам приходится разъяснять чаще всего?"),
    ("Набор и обучение команды", r"набор\w* партн[её]р\w*|обучен\w* команд\w*|обучен\w* партн[её]р\w*|наставник\w*|лидер\w* команд\w*",
     r"набор\w* в команд\w*|подключен\w* партн[её]р\w*|обучен\w* новичк\w*|наставник\w*|куратор\w* (?:команд\w*|по формированию|по обучению)|адаптац\w* новых",
     "помощь с повторяющимися вопросами при обучении и подключении", "Что обычно вызывает больше всего вопросов у новичков?"),
)
AUTHOR_ACTIVITY = re.compile(
    r"\b(?:провожу|проводим|обучаю|обучаем|консультирую|консультируем|руковожу|запускаю|запускаем"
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


ROLE_LABEL = re.compile(
    r"^(?:независим\w* )?(?:предпринимател\w*|владелец|собственник\w*|(?:со)?основател\w*"
    r"|(?:co )?founder|куратор\w*|наставник\w*|дистрибьютор\w*|представитель|селлер\w*)\b"
    r"|\b(?:руководитель|лидер|куратор|наставник) (?:команд\w*|структур\w*|партн[её]р\w*)\b"
)
SELF_INTRODUCTION = re.compile(r"^\s*[Яя]\s+[А-ЯЁA-Z][\w-]*(?:\s+[А-ЯЁA-Z][\w-]*){0,3}\s*[,—–]\s*")
OWN_OFFER = re.compile(
    r"^(?:набор|обучение|адаптация|сопровождение) (?:новых )?(?:в команд\w*|партн[её]р\w*|новичк\w*)\b"
)
THIRD_PARTY = re.compile(
    r"\b(?:цитат\w*|репост\w*|переслан\w*|чужая|чужой|по просьбе|работодатель ищет)\b"
)


# Direct first-person professional statement, never a question or a quotation.
NETWORK_SELF = re.compile(
    r"я (?:(?:уже )?\d{1,2} (?:год|года|лет) )?"
    r"(?:(?:развиваю|строю) (?:сетевой бизнес|сетевую команду)|"
    r"занимаюсь сетевым (?:маркетингом|бизнесом))"
    r"(?: в [а-яёa-z-]+)?"
)


def _attributed_activity(activities, content, *, profile=False, name="", username=""):
    for sentence in re.finditer(r"([^\n.!?;]+)([\n.!?;]*)", content or ""):
        excerpt, punctuation = sentence.groups()
        phrase = _normalized(excerpt)
        if ("?" in punctuation or re.search(r'[«»“”"<>]', excerpt)
                or re.search(r"\b(?:я не|я бы|я хочу|я мечтаю|я планирую|если я|я больше не)\b", phrase)
                or re.search(r"(?i)(?:цитата|пример|чужая реклама|по просьбе|репост)\b", content or "")):
            continue
        if not phrase or UNATTRIBUTED.search(phrase) or THIRD_PARTY.search(phrase):
            continue
        own_name = _normalized(name)
        introduction = SELF_INTRODUCTION.match(excerpt)
        role_line = _normalized(excerpt[introduction.end():]) if introduction else phrase.removeprefix("я ")
        if own_name:
            role_line = role_line.removeprefix(own_name + " ")
        direct_contact = bool(username and re.search(rf"(?<!\w)@{re.escape(username)}\b", excerpt, re.I))
        if re.fullmatch(r"я (?:основатель(?:ница)?|владелец|владелица|совладелец|сооснователь|собственник) (?:онлайн школы|школы|салона|студии|клиники|агентства|компании|магазина|бизнеса|центра)(?: .+)?",phrase):
            business = next((a for a in activities if a[0]=="Владельцы бизнеса"),None)
            if business:
                return business, " ".join(excerpt.split())[:220]
        role = ROLE_LABEL.match(role_line)
        named_activity = bool(role and role_line[role.end():].strip())
        if (NETWORK_SELF.fullmatch(phrase) and "?" not in punctuation
                and re.match(r"^\s*я\s", excerpt, re.I)
                and not re.search(r'[«»“”"<>:]', content or "")
                and (" в " not in phrase or re.search(r"\s[Вв]\s+[А-ЯЁA-Z][а-яёa-z-]+\s*$", excerpt))):
            network = next((item for item in activities if item[0] == "Сетевой бизнес"), None)
            if network:
                return network, " ".join(excerpt.split())[:220]
        if not (AUTHOR_ACTIVITY.search(phrase) or named_activity
                or (not profile and direct_contact and OWN_OFFER.search(phrase))):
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
                st.link_button("Публичное подтверждение", url)
        st.text(f"Статус: {card.get('status') or 'Выдан Неонией'}")


MEMBER_PAGE = 12
MEMBER_PAGE_END = "Telegram вернул последнюю неполную страницу доступного списка участников."
MESSAGE_PAGE = 60


async def _read(session, api_id, api_hash, chat, checkpoint, excluded, known_usernames):
    client = TelegramClient(StringSession(session), api_id, api_hash,
        flood_sleep_threshold=0, receive_updates=False, request_retries=0,
        connection_retries=0, auto_reconnect=False)
    try:
        await client.connect()
        entity = await client.get_entity(chat["username"].lstrip("@"))
        if int(entity.id) != int(chat["chat_id"]) or not entity.username:
            raise RuntimeError("Telegram не подтвердил точный выбранный источник.")
        progress = dict(checkpoint)
        # The recent member list changes independently of message history.
        today = datetime.now(timezone.utc).date().isoformat()
        if (progress.get("members_exhausted") and progress.get("older_exhausted")
                and progress.get("member_stop") in (None, "", MEMBER_PAGE_END)
                and progress.get("members_checked_day") != today):
            progress.pop("member_stop", None)
            progress.update(member_offset=0, members_exhausted=False)
        offset = int(progress.get("member_offset") or 0)
        members, bios, notes = [], {}, []
        if not progress.get("members_exhausted"):
            try:
                page = await client(GetParticipantsRequest(entity, ChannelParticipantsRecent(),
                                                           offset, MEMBER_PAGE, 0))
            except ChatAdminRequiredError:
                progress["members_exhausted"] = True
                progress["member_stop"] = "Telegram ограничил доступ к списку участников."
            else:
                participants = list(getattr(page, "participants", []))
                member_ids = {getattr(item, "user_id", None) for item in participants}
                members = [user for user in getattr(page, "users", []) if user.id in member_ids]
                progress["members_checked_day"] = today
                listed = len(participants)
                progress["member_offset"] = offset + listed
                progress["members_exhausted"] = listed < MEMBER_PAGE
                reported_count = getattr(page, "count", None)
                if isinstance(reported_count, int):
                    progress["telegram_recent_count"] = reported_count
                if progress["members_exhausted"]:
                    progress["member_stop"] = MEMBER_PAGE_END
        if progress.get("members_exhausted"):
            notes.append(progress.get("member_stop") or
                         "Ранее исчерпан доступный список участников. Поиск продолжается по публикациям.")

        newest = int(progress.get("newest") or 0)
        oldest = int(progress.get("oldest") or 0)
        if not newest:
            messages = [m async for m in client.iter_messages(entity, limit=MESSAGE_PAGE)]
            if messages:
                progress["newest"] = max(message.id for message in messages)
                progress["oldest"] = min(message.id for message in messages)
            progress["older_exhausted"] = len(messages) < MESSAGE_PAGE
        else:
            has_older = oldest and not progress.get("older_exhausted")
            recent_limit = MESSAGE_PAGE // 2 if has_older else MESSAGE_PAGE
            recent = [m async for m in client.iter_messages(entity, limit=recent_limit,
                                                           min_id=newest, reverse=True)]
            if recent:
                progress["newest"] = max(message.id for message in recent)
            older = []
            if has_older:
                older_limit = MESSAGE_PAGE - len(recent)
                older = [m async for m in client.iter_messages(entity, limit=older_limit, offset_id=oldest)]
                if older:
                    progress["oldest"] = min(message.id for message in older)
                progress["older_exhausted"] = len(older) < older_limit
            messages = recent + older

        # Public bios are available for some authors outside the visible member list.
        # Keep the existing per-pass upper bound on profile requests.
        profiles = {member.id: member for member in members}
        for message in messages:
            if isinstance(message.sender, User) and not message.fwd_from and not message.via_bot_id:
                profiles.setdefault(message.sender.id, message.sender)
        profile_reads = 0
        for person in profiles.values():
            if not _available_person(person) or person.id in excluded or _normalized(person.username) in known_usernames:
                continue
            if profile_reads >= MEMBER_PAGE:
                notes.append("Достигнут предел проверки публичных профилей за проход.")
                break
            profile_reads += 1
            try:
                full = await client(GetFullUserRequest(person))
            except FloodWaitError:
                raise
            except RPCError:
                continue
            bios[person.id] = str(getattr(full.full_user, "about", "") or "")
        note = " ".join(notes)
        return members, bios, messages, progress, note
    finally:
        await client.disconnect()


def _person_name(person):
    return " ".join(filter(None, (person.first_name, person.last_name)))


def _available_person(person):
    return (isinstance(person, User) and person.username and _person_name(person)
            and not (person.bot or person.deleted or person.is_self or person.scam or person.fake))


def _build_card(person, chat, evidence, *, message=None):
    profile_url = f"https://t.me/{person.username}"
    card = {
        "telegram_id": person.id, "name": _person_name(person), "first_name": person.first_name or "",
        "username": person.username, "source_chat_id": int(chat["chat_id"]), "source_chat_title": chat["title"],
        "source": f"Telegram: {chat['title']}", "source_type": "telegram_chat", "profile_url": profile_url,
        "status": "Выдан Неонией", "work_state": "available",
    }
    if evidence is None:
        observation = "Автор публикации в выбранном сообществе" if message else "Участник выбранного сообщества"
        return {
            **card,
            "public_info": f"{observation}: {chat['title']}. Профессиональная деятельность не подтверждена.",
            "recommendation": "Основание для знакомства — выбранное владельцем тематическое сообщество.",
            "telegram_activity_label": observation,
        }

    (segment, _, _, benefit, starter), excerpt = evidence
    date = message.date.date().isoformat() if message else datetime.now(timezone.utc).date().isoformat()
    url = f"https://t.me/{chat['username'].lstrip('@')}/{message.id}" if message else profile_url
    observation = "Авторское сообщение от" if message else "Публичное описание профиля, проверено"
    return {
        **card,
        "public_info": f"{observation} {date}: «{excerpt}»", "audience_segment": segment,
        "business_evidence": [url], "recommendation": f"Публично указан признак сегмента «{segment}».",
        "possible_product_benefit": benefit, "conversation_starter": starter,
        "telegram_activity_label": f"{observation} {date}",
    }


def _recent_evidence(card, now):
    stamp = card.get("publication_timestamp")
    return (isinstance(stamp, (int, float)) and 0 <= now.timestamp() - stamp <= 48 * 3600
            and card.get("publication_author") == card.get("telegram_id")
            and any(re.fullmatch(r"https://t\.me/[A-Za-z0-9_]+/[1-9]\d*", link)
                    for link in card.get("business_evidence") or [] if isinstance(link, str)))


def find_candidates(owner_id, state, approved, session, limit, excluded):
    from neonia_delegation_policy import PILOT_OWNER
    chat = selected_chat_details(state)
    if not chat or not chat.get("username"):
        raise RuntimeError("Выберите и сохраните публичную Telegram-группу или канал.")
    if not (approved or {}).get("summary"):
        raise RuntimeError("Утверждённый портрет ЦА недоступен.")
    activities = _approved_activities(approved)
    now = datetime.now(timezone.utc)
    _find_telegram_wait(owner_id, now)
    key = str(chat["chat_id"])
    progress = dict((state.get("source_progress") or {}).get("public_message_checkpoints") or {})
    checkpoint = dict(progress.get(key) or {})
    known_usernames = set()
    for person in state.get("candidates") or []:
        if int(person.get("telegram_id") or 0) in excluded:
            known_usernames.add(_normalized(person.get("username")))
    api_id, api_hash = storage._telegram_api_credentials()
    try:
        members, bios, messages, checkpoint, note = asyncio.run(asyncio.wait_for(
            _read(session, api_id, api_hash, chat, checkpoint, excluded, known_usernames), 55))
    except FloodWaitError as exc:
        from neonia_pilot_daily import _save_telegram_wait
        _save_telegram_wait(owner_id, exc.seconds)
        raise RuntimeError(f"Telegram приостановил поиск на {exc.seconds} сек. Позиция сохранена с предыдущего прохода.") from None
    progress[key] = checkpoint
    people = {member.id: member for member in members if isinstance(member, User)}
    member_ids = set(people)
    publications = {}
    fingerprint_counts = Counter(
        _normalized(m.message) for m in messages if not m.fwd_from and m.message
    )
    for message in messages:
        if isinstance(message.sender, User) and not message.fwd_from and not message.via_bot_id:
            people.setdefault(message.sender.id, message.sender)
            publications.setdefault(message.sender.id, []).append(message)
    reasons = Counter()
    found = []
    removed_ids = set(excluded)
    historical_usernames = set(known_usernames)
    for person in people.values():
        if not _available_person(person):
            removed_ids.add(person.id)
            reasons["неподтверждённый или недоступный персональный профиль"] += 1
            continue
        name, username = _person_name(person), person.username
        if person.id in excluded or _normalized(username) in known_usernames:
            reasons["уже в истории или повтор профиля"] += 1
            continue
        bio = bios.get(person.id, "")
        own = [m for m in publications.get(person.id, []) if not m.fwd_from and not m.via_bot_id and m.message]
        if owner_id == PILOT_OWNER:
            own = [m for m in own if m.sender_id == person.id and m.date and m.date.tzinfo
                   and timedelta(0) <= now - m.date <= timedelta(hours=48)]
            if not own:
                reasons["нет авторской публикации за 48 часов"] += 1
                continue
        public_texts = [bio, *(m.message for m in own)]
        if any(risk_signal(text) or COMPETITOR.search(text) for text in public_texts if text):
            removed_ids.add(person.id)
            reasons["прямой конкурент или признаки спама"] += 1
            continue
        evidence, source_message = None, None
        for message in sorted(own, key=lambda m: m.date, reverse=True):
            if fingerprint_counts[_normalized(message.message)] > 3:
                continue
            evidence = _attributed_activity(activities, message.message, name=name, username=username)
            if evidence:
                source_message = message
                break
        if evidence is None:
            evidence = _attributed_activity(activities, bio, profile=True, name=name, username=username)
        if evidence is None:
            reasons["нет подтверждения занятия по портрету"] += 1
            continue
        card = _build_card(person, chat, evidence, message=source_message)
        if owner_id == PILOT_OWNER:
            proof = source_message or max(own, key=lambda m: m.date)
            if source_message is None:
                card["business_evidence"] = [f"https://t.me/{chat['username'].lstrip('@')}/{proof.id}"]
                card["telegram_activity_label"] = f"Публикация {proof.date.date().isoformat()}"
            card.update(publication_timestamp=proof.date.timestamp(), publication_author=proof.sender_id)
            if not _recent_evidence(card, now):
                continue
        found.append(card)
        known_usernames.add(_normalized(username))
    pending = {c["telegram_id"]: c for c in checkpoint.get("qualified_pending", [])
               if c.get("business_evidence") and c["telegram_id"] not in removed_ids
               and (owner_id != PILOT_OWNER or _recent_evidence(c, now))
               and _normalized(c.get("username")) not in historical_usernames}
    usernames = {_normalized(c.get("username")): cid for cid, c in pending.items()}
    for card in found:
        cid = card["telegram_id"]
        handle = _normalized(card["username"])
        if handle in usernames and usernames[handle] != cid:
            reasons["уже в истории или повтор профиля"] += 1
            continue
        pending[cid] = card
        usernames[handle] = cid
    cards = list(pending.values())[:limit]
    checkpoint["qualified_pending"] = list(pending.values())[limit:]
    stop = ("Дневная цель достигнута." if len(cards) >= limit else
            "Порция доступных данных проверена. Сохранена следующая позиция участника и публикаций.")
    if not cards and not members and not messages:
        stop = "На доступной позиции Telegram не вернул новых участников или публикаций."
    if note:
        stop += " " + note
    evidence_count = sum(bool(card.get("business_evidence")) for card in cards)
    diagnostic = {
        "members": len({m.id for m in members if isinstance(m, User)}),
        "publications": len(messages), "public_profiles_read": len(bios), "qualified": evidence_count,
        "suggested": len(cards),
        "can_continue": bool(members or messages or checkpoint["qualified_pending"]),
        "duplicates": reasons["уже в истории или повтор профиля"], "excluded": dict(reasons),
        "position": {k: v for k, v in checkpoint.items() if k != "qualified_pending"},
        "stop": stop,
    }
    summary = (f"{chat['title']}: участников проверено {diagnostic['members']}, публикаций прочитано {len(messages)}, "
               f"предложено для знакомства {len(cards)}, из них с профессиональным подтверждением {evidence_count}, "
               f"повторов {diagnostic['duplicates']}. {stop}")
    return cards, progress, {
        "ok": True, "source_mode": "chats", "source_chat_id": int(key),
        "source_signature": source_signature("chats", int(key)),
        "checked_detail": len(messages), "candidate_ids": [card["telegram_id"] for card in cards],
        "message": summary, "search_diagnostic": diagnostic,
    }


async def _additional_public_cards(session, primary, approved, excluded, handles, limit, *, followup=False, previous=(), pool=None, commercial=None):
    """Director only. Never join groups, inspect private chats, or write to Telegram."""
    from neonia_chat_daily_worker import _read_active_group_authors
    groups = pool if pool is not None else await storage._discover_public_business_groups(
        session, network_first=True, followup=followup, defer_limit=True)
    api_id, api_hash = storage._telegram_api_credentials()
    activities = _approved_activities(approved)
    cards, checked, scanned, failures = [], 0, 0, 0
    seen = set()
    rejected = {"profession":0, "risk_or_competitor":0, "no_attributed_activity":0}
    from collections import Counter
    decisions = Counter()
    checked_ids = []
    results = []
    profiles = 0
    skipped = {int(primary), *(int(cid) for cid in previous)}
    deadline = asyncio.get_running_loop().time()+89
    wait = 0
    for group in groups:
        if checked >= 8 or asyncio.get_running_loop().time() >= deadline:
            break
        if not group.get("public_username"):
            continue
        group_id = int(group["chat_id"])
        if group_id in skipped:
            continue
        skipped.add(group_id)
        checked += 1
        checked_ids.append(group_id)
        detail = dict(chat_id=group_id, title=group.get("title",""), posts=0, authors=0,
                      found=0, reason="Нет доступных авторов за 48 часов")
        results.append(detail)
        before = len(cards)
        prior = rejected.copy()
        before_decisions = decisions.copy()
        try:
            authors, count = await asyncio.wait_for(_read_active_group_authors(
                session, api_id, api_hash, group, excluded, desired=60,
                message_limit=180, public_only=True, bio_limit=3 if followup else 0,
                review_public=bool(commercial)), timeout=min(20,deadline-asyncio.get_running_loop().time()))
        except FloodWaitError as exc:
            if pool is None:
                raise
            wait = max(1,exc.seconds)
            # Never log request arguments, account names or message contents.
            method = type(getattr(exc, "request", None)).__name__
            operation = {"ResolveUsernameRequest":"group_lookup", "GetHistoryRequest":"history",
                         "GetFullUserRequest":"profile", "GetUsersRequest":"identity",
                         "GetChannelsRequest":"channel"}.get(method, "group_read")
            print(f"[DirectorWatch] flood_source={operation} seconds={wait}", flush=True)
            detail["paused"] = True
            detail["reason"] = f"Пауза Telegram · {wait} с"
            break
        except (ValueError, asyncio.TimeoutError, RPCError) as exc:
            detail["failed"] = True
            detail["reason"] = "Недоступно · " + type(exc).__name__
            failures += 1
            continue
        scanned += count
        detail.update(posts=count,authors=len(authors),latest=group.get("_latest",0))
        if authors:
            from neonia_delegation_policy import delegation_hint
        authors.sort(key=lambda a: not any(delegation_hint(m.get("text")) for m in a.get("professional_messages",[])))
        fingerprints = Counter(_normalized(m["text"]) for a in authors
                               for m in a.get("professional_messages",[])) if commercial else {}
        for author in authors:
            uid = int(author["telegram_id"])
            handle = _normalized(author.get("username"))
            if not handle or handle in handles or uid in excluded:
                continue
            seen.add(uid)
            records = author.get("professional_messages") or []
            from vk_scout import vk_excluded_profession
            if commercial:
                from neonia_intent import review_author
                card, decision = review_author(author, group, commercial, fingerprints, _normalized)
                decisions[decision] += 1
                if not card:
                    rejected["risk_or_competitor" if decision=="risk_or_provider" else "no_attributed_activity"] += 1
                    continue
                legacy = any(_attributed_activity(activities,m["text"],name=author["name"],
                                 username=author["username"]) for m in records)
                if not legacy:
                    decisions["outside_old_post_filter"] += 1
                cards.append(card)
                handles.add(handle)
                excluded.add(uid)
                if len(cards) >= limit:
                    break
                continue
            bio = author.pop("author_bio", "")
            profiles += int(bool(bio))
            if risk_signal(bio) or COMPETITOR.search(bio) or vk_excluded_profession({}, bio + " " + (author.get("public_info") or "")):
                rejected["profession"] += 1
                continue
            if any(risk_signal(m["text"]) or COMPETITOR.search(m["text"]) for m in records):
                rejected["risk_or_competitor"] += 1
                continue
            for record in records:
                stamp = record.get("timestamp")
                prefix = "https://t.me/" + group["public_username"].lstrip("@") + "/"
                link = record.get("url") or ""
                if (not isinstance(stamp,(int,float)) or not 0 <= datetime.now(timezone.utc).timestamp()-stamp <= 172800
                        or author.get("source_chat_id") != group_id or not link.casefold().startswith(prefix.casefold())
                        or not link[len(prefix):].isdigit() or link[len(prefix):].startswith("0")):
                    continue
                evidence = _attributed_activity(activities, record["text"], name=author["name"],
                                                username=author["username"])
                by_profile = False
                if not evidence and bio and delegation_hint(record["text"]) and len(_normalized(record["text"])) >= 35:
                    evidence = _attributed_activity(activities,bio,profile=True,name=author["name"],username=author["username"])
                    by_profile = bool(evidence)
                if not evidence:
                    continue
                (segment, _, _, benefit, question), excerpt = evidence
                day = datetime.fromtimestamp(record["timestamp"], timezone.utc).date().isoformat()
                if delegation_hint(record["text"]):
                    benefit = "Обсудить процессы из публикации. " + benefit
                    question = "Какую часть этой работы вам сейчас важнее всего упростить?"
                cards.append({**author, "source_type":"telegram_chat", "additional_source":True,
                    "publication_timestamp":stamp, "publication_author":uid,
                    "profile_url": "https://t.me/" + author["username"],
                    "audience_segment": segment, "business_evidence":[record["url"]],
                    "public_info": (f"Описание профиля «{excerpt}». Сообщение от {day}: «{record['text'][:160]}»" if by_profile else f"Авторское сообщение от {day}: «{excerpt}»"),
                    "telegram_activity_label": f"Публикация {day} · {group['title']}",
                    "recommendation": f"Автор указывает занятие из сегмента «{segment}» в " + ("профиле." if by_profile else "публикации."),
                    "possible_product_benefit": benefit, "conversation_starter": question,
                    "status":"Выдан Неонией", "work_state":"available"})
                handles.add(handle)
                excluded.add(uid)
                break
            else:
                rejected["no_attributed_activity"] += 1
            if len(cards) >= limit:
                break
        detail["found"] = len(cards)-before
        if authors:
            detail["reason"] = (f"Без подтверждения занятия {rejected['no_attributed_activity']-prior['no_attributed_activity']}, "
                                f"профессия {rejected['profession']-prior['profession']}, "
                                f"риски {rejected['risk_or_competitor']-prior['risk_or_competitor']}")
        if commercial and authors:
            counts = decisions - before_decisions
            detail["reason"] = (f"Нет собственного делового действия {counts['no_owned_action']}, "
                                f"риск или поставщик {counts['risk_or_provider']}, "
                                f"автоматизация {counts['automation_provider']}, вакансии {counts['hiring']}, нет имени {counts['unusable_name']}, нет свежей ссылки {counts['missing_recent_link']}")
        if len(cards) >= limit:
            break
    return cards, {"decisions":dict(decisions),"additional_wait":wait,"group_results":results,"checked_group_ids":checked_ids,"bios":profiles,"rejected_by_group":rejected, "additional_authors":len(seen), "segments": [a[0] for a in activities], "additional_groups":checked, "additional_posts":scanned,
                   "additional_errors":failures, "additional_found":len(cards)}


def _next_public_groups(remaining, scores, now, last_deadline):
    """Use a smaller first hour and prefer previously productive sources.
    Preserve the existing topic rotation within each tier, without dropping
    any queued group or changing the rules for accepting a person.
    """
    recovering = isinstance(last_deadline, datetime) and now < last_deadline + timedelta(hours=1)
    def tier(group):
        score = scores.get(str(group["chat_id"]), {})
        last = score.get("last") or {}
        if last.get("paused") or last.get("failed"):
            return 2
        if score.get("found", 0) > 0:
            return 0
        # Promote primary topics within the same finite daily queue.
        if group.get("topic") in ("МЛМ", "Лидеры команд", "Обучение партнёров"):
            return 0.5
        return 1
    return sorted(remaining, key=tier)[:1 if recovering else 2]


def prepare_saved_chat(owner_id, *, desired_count, reserve_target=0, exclude_ids=()):
    """Use the same persisted snapshot for the browser and the morning worker."""
    from marketing_audience_chat import approved_neonia_project_portrait
    from stagirite_center import get_all_shown_candidate_ids_for_stagirite
    from telegram_stories_ui import _load_session

    state, _ = storage._workspace_state(owner_id)
    chat = selected_chat_details(state)
    if not chat:
        raise RuntimeError("Выбранный Telegram-источник недоступен.")
    chat_id = str(chat["chat_id"])
    initial_progress = (state.get("source_progress") or {}).get("public_message_checkpoints") or {}
    excluded = set(exclude_ids) | set(get_all_shown_candidate_ids_for_stagirite(owner_id))
    from neona_inbound_draft import excluded_telegram_contacts
    excluded |= (storage._sent_ids(state) | storage._blocked_ids(state)
                 | excluded_telegram_contacts(owner_id, storage._sb_get))
    from neonia_delegation_policy import PILOT_OWNER
    if owner_id == PILOT_OWNER:
        excluded.update(storage._known_contact_ids(state))
    from neonia_passes import BERLIN
    from business_tg import instructions
    commercial = instructions() if owner_id == PILOT_OWNER else None
    if commercial:
        from neonia_intent import saved_rejection
    staged = [
        int(card["telegram_id"]) for card in state.get("candidates") or []
        if (owner_id != PILOT_OWNER or (card.get("classifier")=="context-2" and not saved_rejection(card) and card.get("commercial_version")==commercial["version"] and _recent_evidence(card, datetime.now(timezone.utc))))
        and card.get("business_evidence") and card.get("selected_source_search_saved") and (str(card.get("source_chat_id")) == chat_id or
            (card.get("additional_source") and card.get("selection_origin")==chat_id and
             card.get("selection_day")==datetime.now(BERLIN).date().isoformat()))
        and int(card["telegram_id"]) not in excluded
    ][:min(desired_count, 5)]
    if staged:
        reason = "Восстановлены сохранённые результаты предыдущего прохода."
        return {"ok": True, "source_mode": "chats", "source_chat_id": int(chat_id),
                "source_signature": source_signature("chats", int(chat_id)), "candidate_ids": staged,
                "message": reason, "search_diagnostic": {"stop": reason, "restored": len(staged), "can_continue": True}}
    approved = approved_neonia_project_portrait(owner_id)
    session = _load_session(owner_id)
    from neonia_passes import pending, record
    now = datetime.now(timezone.utc)
    day = now.astimezone(BERLIN).date().isoformat()
    pool = None
    if owner_id != PILOT_OWNER:
        cards, checkpoints, report = find_candidates(
            owner_id,state,approved,session,min(desired_count,5),excluded)
    else:
        from neonia_group_catalog import load, rotate, update_scores
        from neonia_pilot_daily import _save_telegram_wait
        from copy import deepcopy
        last_deadline = _find_telegram_wait(owner_id, now)
        if not chat.get("username") or not (approved or {}).get("summary","").strip():
            raise RuntimeError("Нужны открытый источник и утверждённые сегменты аудитории.")
        snapshot = load()
        scores = (state.get("source_progress") or {}).get("group_scores", {})
        pool = rotate((snapshot.get("result") or {}).get("groups",{}),chat,scores,now)
        checkpoint = deepcopy(initial_progress.get(chat_id) or {})
        checkpoints = {chat_id:checkpoint}
        prior = set()
        if checkpoint.get("classifier") != "context-2" or (checkpoint.get("telegram_queue") or {}).get("day") != day:
            path = f"result->daily_candidate_feed->daily_batches->{day}"
            rows = storage._sb_get(TASK_TABLE,{"owner_telegram_id":f"eq.{owner_id}",
                "task_kind":"eq.daily_candidates",path:"not.is.null",
                "select":"logs:"+path+"->selected_search_log"})
            for row in rows:
                for item in row.get("logs") or []:
                    if not item.get("commercial_version"):
                        prior.update(int(i) for i in item.get("checked_group_ids") or [])
        # One bounded re-evaluation per policy revision, preserving contact exclusions.
        if checkpoint.get("classifier") != "context-2":
            pool.sort(key=lambda g:int(g["chat_id"]) not in prior)
            checkpoint["classifier"] = "context-2"
            checkpoint["commercial_version"] = commercial["version"]
            checkpoint["telegram_queue"] = {"day":day,"done":[],"latest":{},"failures":{}}
        remaining = pending(checkpoint,pool,day,prior)
        handles = {_normalized(c.get("username")) for c in state.get("candidates") or []}
        cards, stats = [], {}
        if remaining:
            batch = _next_public_groups(remaining, scores, now, last_deadline)
            from neonia_passes import reuse_peers, remember_peers
            reuse_peers(checkpoint, batch)
            cards,stats = asyncio.run(asyncio.wait_for(_additional_public_cards(
                session,0,approved,excluded | {owner_id},handles,min(5,desired_count),
                followup=True,pool=batch,commercial=commercial),95))
        wait = stats.get("additional_wait",0)
        if wait:
            _save_telegram_wait(owner_id,wait)
        if remaining:
            remember_peers(checkpoint, batch, stats, pool)
        left = record(checkpoint,stats,pool)
        more = left > 0 and len(cards) < desired_count
        import hashlib
        stats.update(review="context-4",classifier="context-2",commercial_version=commercial["version"],kb=commercial["kb"],
                     portrait=hashlib.sha256(approved["summary"].encode()).hexdigest()[:12],
                     neona_drafts=sum(bool(c.get("neona_draft")) for c in cards),
                     routes=[c["intent"] for c in cards],
                     qualified=len(cards),suggested=len(cards),can_continue=more,
                     remaining_groups=left,catalog_version=snapshot.get("updated_at"),
                     additional_source_ids=list({c["source_chat_id"] for c in cards}))
        summary = (f"Проверено групп за проход — {stats.get('additional_groups',0)}, "
                   f"публикаций — {stats.get('additional_posts',0)}, авторов — {stats.get('additional_authors',0)}, "
                   f"отобрано — {len(cards)}.")
        if wait:
            summary += f" Пауза Telegram на {wait} с. Поиск возобновится автоматически."
        elif more:
            summary += f" Осталось групп — {left}. Добор продолжится автоматически."
        elif len(cards) < desired_count:
            summary += " Доступные источники исчерпаны. Ожидаем новые группы или ручной поиск свежих публикаций."
        if stats.get("additional_authors") and not cards:
            decisions = stats.get("decisions", {})
            summary += (f" Без подтверждения своего дела — {decisions.get('no_owned_action', 0)},"
                        f" повторы — {decisions.get('duplicate_spam', 0)},"
                        f" вакансии — {decisions.get('hiring', 0)}.")
        report = {"ok":True,"source_mode":"chats","source_chat_id":int(chat_id),
                  "source_signature":source_signature("chats",int(chat_id)),
                  "candidate_ids":[c["telegram_id"] for c in cards],"message":summary,
                  "search_diagnostic":stats}
    cards = [{**c, "selected_source_search_saved":True, "selection_origin":chat_id, "selection_day":day} for c in cards]
    for _ in range(3):
        live, version = storage._workspace_state(owner_id)
        current_chat = selected_chat_details(live)
        if not current_chat or str(current_chat["chat_id"]) != chat_id or not version:
            raise RuntimeError("Источник изменился во время поиска. Обновите кабинет.")
        progress = dict(live.get("source_progress") or {})
        current = dict(progress.get("public_message_checkpoints") or {})
        if current.get(chat_id) != initial_progress.get(chat_id):
            raise RuntimeError("Курсор уже обновлён другим поиском. Обновите кабинет.")
        current[chat_id] = checkpoints[chat_id]
        progress["public_message_checkpoints"] = current
        if pool:
            update_scores(progress.setdefault("group_scores",{}), report["search_diagnostic"], day)
        live["source_progress"] = progress
        live["candidates"] = storage._merge_candidate_results(live.get("candidates") or [], cards)
        saved = storage._sb_patch("agency_workspace_states", {
            "telegram_id": f"eq.{int(owner_id)}", "updated_at": f"eq.{version}",
        }, {"encrypted_state": storage._encrypt_json(live),
            "updated_at": datetime.now(timezone.utc).isoformat()})
        if saved:
            return report
    raise RuntimeError("Хранилище не подтвердило позицию поиска.")


@contextmanager
def selected_search_lock(owner_id, *, scope="partners"):
    """Use both existing keys for the Director, including across web and worker."""
    from neonia_delegation_policy import PILOT_OWNER
    if owner_id == PILOT_OWNER and scope in ("partners", "stories"):
        with _scope_lock(owner_id, "partners"), _scope_lock(owner_id, "stories"):
            yield
    else:
        with _scope_lock(owner_id, scope):
            yield


@contextmanager
def _scope_lock(owner_id, scope):
    lock_id = str(uuid5(NAMESPACE_URL, f"agency-w:neonia-selected-search:{owner_id}:{scope}"))
    token = str(uuid4())
    filters = {"id": f"eq.{lock_id}", "owner_telegram_id": f"eq.{owner_id}",
               "task_kind": "eq.neonia_selected_search_lock"}
    active = {"status": "В работе", "result": {"token": token}}
    first = storage._sb_post(TASK_TABLE, {
        "id": lock_id, "owner_telegram_id": owner_id, "task_kind": "neonia_selected_search_lock",
        "assignment": "Неония · выполнение поиска выбранного источника", **active,
    }, prefer="resolution=ignore-duplicates,return=representation")
    if not first and not storage._sb_patch(TASK_TABLE, {**filters, "status": "eq.Выполнено"}, active):
        raise RuntimeError("Поиск выбранного источника уже выполняется или требует проверки после прерывания.")
    try:
        yield
    finally:
        if not storage._sb_patch(TASK_TABLE, {
            **filters, "status": "eq.В работе", "result->>token": f"eq.{token}",
        }, {"status": "Выполнено"}):
            raise RuntimeError("Снятие блокировки поиска не подтверждено.")


def _public_handles(state, excluded):
    seen = {_normalized(c.get("username")) for c in state.get("candidates") or []
            if int(c.get("telegram_id") or 0) in excluded}
    handles = {}
    for entry in state.get("contacts") or []:
        if not isinstance(entry, dict) or not entry.get("is_owner_contact"):
            continue
        uid = int(entry.get("telegram_id") or 0)
        handle = str(entry.get("username") or "").strip().lstrip("@")
        if (uid <= 0 or uid in excluded or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{3,31}", handle)
                or _normalized(handle) in seen):
            continue
        handles.setdefault(uid, handle)
        seen.add(_normalized(handle))
    return sorted(handles.items())


async def _public_contact_cards(owner_id, session, page, activities, limit):
    client = TelegramClient(StringSession(session), *storage._telegram_api_credentials(),
                            flood_sleep_threshold=0, receive_updates=False, request_retries=0,
                            connection_retries=0, auto_reconnect=False)
    cards = []
    try:
        await client.connect()
        if getattr(await client.get_me(), "id", None) != owner_id:
            raise RuntimeError("Нужно проверить подключение Telegram этого кабинета.")
        for uid, handle in page:
            try:
                user = await client.get_entity(handle)
                if (not _available_person(user) or user.id != uid
                        or user.username.casefold() != handle.casefold()):
                    continue
                activity = storage._activity_record(user.status)
                if storage._activity_tier(activity) is None:
                    continue
                full = await client(GetFullUserRequest(user))
            except FloodWaitError:
                raise
            except (ValueError, RPCError):
                continue
            bio = str(getattr(full.full_user, "about", "") or "")
            if risk_signal(bio) or COMPETITOR.search(bio):
                continue
            evidence = _attributed_activity(activities, bio, profile=True,
                                            name=_person_name(user), username=handle)
            if not evidence:
                continue
            card = _build_card(user, {"chat_id": 0, "title": "Публичный профиль Telegram"}, evidence)
            card.pop("source_chat_id")
            card.pop("source_chat_title")
            cards.append({**card, **activity, "source_type":"telegram_contacts", "is_owner_contact":True})
            if len(cards) >= limit:
                return cards, uid
        return cards, page[-1][0]
    finally:
        await client.disconnect()


def prepare_public_contacts(owner_id, *, desired_count, reserve_target=0, exclude_ids=()):
    from marketing_audience_chat import approved_neonia_project_portrait
    from neona_inbound_draft import excluded_telegram_contacts
    from neonia_daily_source import owner_source
    from neonia_pilot_daily import _save_telegram_wait
    from telegram_stories_ui import _load_session
    state, version = storage._workspace_state(owner_id)
    if not version or owner_source(state)[0] != "contacts":
        raise RuntimeError("Источник изменился.")
    activities = _approved_activities(approved_neonia_project_portrait(owner_id))
    if not activities:
        raise RuntimeError("Нет подтверждённых признаков аудитории для поиска.")
    excluded = (set(exclude_ids) | {owner_id} | storage._known_contact_ids(state)
                | storage._sent_ids(state) | storage._blocked_ids(state)
                | excluded_telegram_contacts(owner_id, storage._sb_get))
    progress = dict(state.get("source_progress") or {})
    key = "morning_public_contacts"
    cursor = int(progress.get(key) or 0)
    pool = _public_handles(state, excluded)
    page = [entry for entry in pool if entry[0] > cursor][:MEMBER_PAGE]
    today = datetime.now(timezone.utc).date().isoformat()
    if not page and progress.get("public_contacts_day") != today:
        page = pool[:MEMBER_PAGE]
    if not page:
        raise RuntimeError("В сохранённом источнике нет новых публичных профилей.")
    _find_telegram_wait(owner_id, datetime.now(timezone.utc))
    try:
        cards, last = asyncio.run(asyncio.wait_for(_public_contact_cards(
            owner_id, _load_session(owner_id), page, activities, min(5, desired_count)), 55))
    except FloodWaitError as exc:
        _save_telegram_wait(owner_id, exc.seconds)
        raise RuntimeError("Telegram временно приостановил чтение.") from None
    progress["public_contacts_day"] = today
    progress[key] = last
    state["source_progress"] = progress
    state["candidates"] = storage._merge_candidate_results(state.get("candidates") or [], cards)
    if not storage._sb_patch("agency_workspace_states", {
        "telegram_id": f"eq.{owner_id}", "updated_at": f"eq.{version}",
    }, {"encrypted_state": storage._encrypt_json(state), "updated_at": datetime.now(timezone.utc).isoformat()}):
        raise RuntimeError("Сохранение карточек не подтверждено.")
    return {"ok": True, "source_mode":"contacts", "source_signature":source_signature("contacts"),
            "candidate_ids":[c["telegram_id"] for c in cards],
            "message":f"Подтверждено по открытым профилям в порции: {len(cards)}."}
