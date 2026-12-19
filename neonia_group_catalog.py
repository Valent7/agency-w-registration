"""Public Telegram metadata only. Candidate reads have independent daily limits."""
import asyncio
import re
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.functions.contacts import SearchRequest
from neonia_delegation_policy import PILOT_OWNER
import telegram_scout_worker as db

TABLE = "agency_stagirite_tasks"
KIND = "neonia_public_catalog"
KEY = str(uuid5(NAMESPACE_URL, f"{KIND}:{PILOT_OWNER}"))
FILTER = {"id": f"eq.{KEY}", "owner_telegram_id": f"eq.{PILOT_OWNER}", "task_kind": f"eq.{KIND}"}
TOPICS = (
    ("МЛМ", "сетевой маркетинг|млм чат|сетевой бизнес|сетевики|млм бизнес|чат сетевиков"),
    ("Лидеры команд", "лидеры млм|лидеры сетевого|команда млм|сетевой лидер|лидеры бизнеса|команда сетевиков"),
    ("Обучение партнёров", "рекрутинг млм|обучение партнеров|рекрутинг|обучение сетевиков|партнеры по бизнесу|наставничество в бизнесе"),
    ("Здоровье и красота", "чат косметологов|бьюти чат|индустрия красоты|чат нутрициологов|мастера красоты|салоны красоты"),
    ("Бизнес-клубы", "чат предпринимателей|бизнес клуб|бизнес знакомства|нетворкинг|бизнес чат|предприниматели"),
    ("Психологи и наставники", "чат психологов|коучи чат|психологи чат|коучинг|наставники|сообщество психологов"),
    ("Эксперты", "онлайн школы|эксперты чат|продюсеры экспертов|онлайн образование|чат экспертов|онлайн бизнес"),
    ("Европа", "бизнес германия|предприниматели европы|бизнес испания|бизнес берлин|бизнес польша|бизнес франция|бизнес португалия|бизнес италия|бизнес австрия|бизнес чехия|бизнес нидерланды|бизнес европа"),
)
QUERIES = [(label, words.split('|')[i]) for i in range(12)
           for label, words in TOPICS if i < len(words.split('|'))]
QUERIES.extend([
    ("Бизнес-клубы", "предприниматели Москва"), ("Эксперты", "продвижение экспертов"),
    ("Европа", "бизнес Лондон"), ("Здоровье и красота", "мастера бьюти"),
    ("Лидеры команд", "лидеры сетевого бизнеса"), ("МЛМ","сетевой чат"),
    ("Обучение партнёров","рекрутинг чат"), ("Психологи и наставники","сообщество коучей"),
    ("Европа","предприниматели Германии"), ("Эксперты","маркетинг экспертов"),
    ("Европа","бизнес Кипр"), ("Бизнес-клубы","бизнес нетворкинг"),
])
PROFESSIONS = [
    ("Эксперты","чат фотографов"), ("Бизнес-клубы","чат риэлторов"), ("Эксперты","чат репетиторов"),
    ("Эксперты","чат дизайнеров"), ("Бизнес-клубы","чат бухгалтеров"), ("Эксперты","организаторы мероприятий"),
    ("Европа","фотографы Германия"), ("Эксперты","чат юристов"), ("Бизнес-клубы","чат турагентов"),
    ("Бизнес-клубы","чат производителей"), ("Эксперты","страховые агенты"), ("Здоровье и красота","мастера маникюра"),
]
QUERIES.extend(PROFESSIONS)
THEME = re.compile(r"фотограф|ри[еэ]лтор|репетитор|дизайнер|бухгалтер|организатор.+мероприяти|юрист|турагент|производител|страховы.+агент|маникюр|сетеви|сетевой|сетевого|млм|\bmlm\b|предприним|бизнес|нетворкинг|рекрутинг|косметолог|бьюти|красот|нутрициолог|психолог|коуч|наставник|эксперт|онлайн.школ|онлайн.образован|партн[её]рств", re.I)
SKIP = re.compile(r"крипт|казино|ставки|спам|взаим[о ]*пиар|чат пиара|накрутк|эротик|18\+|объявлен|барахол|ваканс|резюме|куплю|продам|заработок|бесплатная реклама|арбитраж|пирамида|форекс", re.I)


def entry(entity, topic, now):
    title = str(getattr(entity, "title", "") or "").strip()[:150]
    username = str(getattr(entity, "username", "") or "")
    if (not getattr(entity, "megagroup", False) or not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", username)
            or any(getattr(entity, k, False) for k in ("scam","fake","restricted","gigagroup"))
            or not thematic(title)):
        return None
    return dict(chat_id=int(entity.id), title=title, public_username=username,
                topic=topic, verified=now.isoformat())


def load():
    rows = db._sb_get(TABLE, {**FILTER, "select":"result,updated_at","limit":1})
    return rows[0] if rows else {}


async def discover(session, state, now):
    client = TelegramClient(StringSession(session), *db._telegram_api_credentials(), flood_sleep_threshold=0)
    await client.connect()
    try:
        user = await client.get_me()
        if not user or user.id != PILOT_OWNER:
            raise RuntimeError("session")
        groups = state.setdefault("groups", {})
        idx = state.get("cursor", 0)
        topic, query = QUERIES[idx % len(QUERIES)]
        if state.get("professional_cursor",0) < len(PROFESSIONS):
            topic, query = PROFESSIONS[state.get("professional_cursor",0)]
            state["professional_cursor"] = state.get("professional_cursor",0)+1
        response = await client(SearchRequest(q=query, limit=45))
        for entity in response.chats:
            item = entry(entity, topic, now)
            if item:
                groups[str(item["chat_id"])] = item
        state["cursor"] = idx+1
    finally:
        await client.disconnect()


def refresh():
    from neonia_pilot_daily import TelegramSearchPaused, _find_telegram_wait, _save_telegram_wait, morning_access
    from telegram_stories_ui import _load_session
    from neonia_daily_source import selected_chat_details
    now = datetime.now(timezone.utc)
    if getattr(refresh, "due", now) > now:
        return
    refresh.due = now + timedelta(minutes=1)
    row = load()
    state = row.get("result") or {}
    if not morning_access(PILOT_OWNER):
        return
    # Bootstrap the added professions once. Never supersede a Telegram wait,
    # an in-flight catalog claim, or a retry after an error.
    bootstrap = (not state.get("professional_cursor") and not state.get("error")
                 and row.get("updated_at") and now - datetime.fromisoformat(row["updated_at"]) > timedelta(hours=5))
    if not bootstrap and state.get("next") and datetime.fromisoformat(state["next"]) > now:
        due = datetime.fromisoformat(state["next"])
        refresh.due = due
        if due > now + timedelta(minutes=2):
            size = len(state.get("groups",{}))
            prune(state,now)
            if len(state.get("groups",{})) < size:
                db._sb_patch(TABLE,{**FILTER,"updated_at":"eq."+row["updated_at"]},
                             {"result":state,"updated_at":now.isoformat()})
        return
    try:
        _find_telegram_wait(PILOT_OWNER, now)
    except TelegramSearchPaused as pause:
        if pause.until is None:
            raise
        # The next invocation must still check storage for an extended wait.
        refresh.due = pause.until
        return
    selected = selected_chat_details(db._workspace_state(PILOT_OWNER)[0])
    if not selected or not selected.get("username"):
        return
    state["next"] = (now + timedelta(minutes=2)).isoformat()
    payload = {"result":state, "updated_at":now.isoformat()}
    if row:
        claimed = db._sb_patch(TABLE, {**FILTER,"updated_at":"eq."+row["updated_at"]},payload)
    else:
        claimed = db._sb_post(TABLE, dict(payload, id=KEY, owner_telegram_id=PILOT_OWNER,
            assignment="Открытые группы Telegram",status="В работе",task_kind=KIND),
            prefer="resolution=ignore-duplicates,return=representation")
    if not claimed:
        return
    state.pop("error", None)
    delay = 1800
    try:
        from neonia_selected_source import selected_search_lock
        with selected_search_lock(PILOT_OWNER):
            _find_telegram_wait(PILOT_OWNER, datetime.now(timezone.utc))
            asyncio.run(asyncio.wait_for(discover(_load_session(PILOT_OWNER),state,now),35))
        prune(state,now)
        if not 0 < state.get("professional_cursor",0) < len(PROFESSIONS):
            if state["cursor"] % len(QUERIES) == 0:
                delay = 86400
            elif len(state["groups"]) >= 120 and state["cursor"] >= 9:
                delay = 21600
    except FloodWaitError as exc:
        delay = max(900,exc.seconds+60)
        state["error"] = "FloodWait"
        _save_telegram_wait(PILOT_OWNER,exc.seconds)
        print(f"[DirectorWatch] flood_source=catalog seconds={exc.seconds}", flush=True)
    except Exception as exc:
        delay = 1800
        state["error"] = type(exc).__name__
    state["next"] = (now + timedelta(seconds=delay)).isoformat()
    if not db._sb_patch(TABLE,{**FILTER,"updated_at":"eq."+claimed[0]["updated_at"]},
                        {"result":state,"updated_at":datetime.now(timezone.utc).isoformat()}):
        raise RuntimeError("catalog conflict")


def rotate(groups, selected, scores, now):
    """Round robin by theme, longest unseen first, then conversion and stable id."""
    from collections import defaultdict
    pool = dict(groups)
    key = str(selected["chat_id"])
    pool.setdefault(key,dict(chat_id=int(key),title=selected["title"],
                            public_username=selected["username"].lstrip("@"),
                            topic="Бизнес-клубы",verified=now.isoformat()))
    topics = defaultdict(list)
    def priority(item):
        score = scores.get(str(item["chat_id"]), {})
        return (score.get("last",{}).get("day",""),
                -score.get("found",0)/max(score.get("runs",0),1),item["chat_id"])
    used = set()
    for group in sorted(pool.values(),key=priority):
        username = group["public_username"].casefold()
        if username in used or (str(group["chat_id"]) != key and not thematic(group["title"])) or datetime.fromisoformat(group["verified"]) < now-timedelta(days=21):
            continue
        used.add(username)
        topics[group["topic"]].append(group)
    result = []
    while topics:
        for topic in sorted(list(topics),key=lambda k:priority(topics[k][0])):
            result.append(topics[topic].pop(0))
            if not topics[topic]:
                del topics[topic]
    return result


def update_scores(scores, stats, day):
    for item in stats.get("group_results", []):
        score = scores.setdefault(str(item["chat_id"]), {})
        score["last"] = dict(item,day=day)
        score["runs"] = score.get("runs",0)+1
        score["found"] = score.get("found",0)+item["found"]


def thematic(title):
    if not THEME.search(title) or SKIP.search(title):
        return False
    if re.search(r"бьюти кошечка|бьютилэнд|психологическая помощь|астрология|диванн|путевые заметки|экзокад|психиатрия|мемы|анекдот|игровой|флуд|влв |фандом|фанфик|футбол|чат знакомств для|взаимные подписки",title,re.I):
        return False
    if re.search("эксперт",title,re.I) and not re.search(
            "коуч|бизнес|предприним|школ|обучен|онлайн|продюс|продаж|маркетинг|наставник|психолог|нетворкинг|консультац|продвижен",title,re.I):
        return False
    return True


def prune(state, now):
    groups = state.get("groups",{})
    seen = set()
    for key, group in sorted(groups.items(),key=lambda p:p[1]["verified"],reverse=True):
        handle = group["public_username"].casefold()
        if (handle in seen or not thematic(group["title"])
                or datetime.fromisoformat(group["verified"]) < now-timedelta(days=21)):
            state.setdefault("archived",{})[key] = groups.pop(key)
        else:
            seen.add(handle)
