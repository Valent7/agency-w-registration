"""One scheduled, model-free Neonia cycle confined to the v85 pilot."""
from datetime import datetime, timedelta, timezone
import argparse
import asyncio
import os
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from neonia_delegation_policy import PILOT_CORE_VERSION, PILOT_OWNER, require_pilot_core
from neonia_daily_source import PILOT_RUN_TASK
import telegram_scout_worker as telegram

STORY_TASK = "neonia_v85_stories"
TASK_TABLE = "agency_stagirite_tasks"
BERLIN = ZoneInfo("Europe/Berlin")


def _story_task_id(day):
    return str(uuid5(NAMESPACE_URL, f"agency-w:{PILOT_OWNER}:{STORY_TASK}:{day}"))


def load_daily_stories(owner_id):
    if owner_id != PILOT_OWNER:
        return None
    rows = telegram._sb_get("agency_stagirite_tasks", {
        "id": f"eq.{_story_task_id(datetime.now(BERLIN).date())}",
        "owner_telegram_id": f"eq.{owner_id}", "task_kind": f"eq.{STORY_TASK}",
        "select": "result", "limit": 1,
    })
    return rows[0]["result"] if rows else None


def load_story_reply_topics(owner_id):
    if owner_id != PILOT_OWNER:
        return None
    day = datetime.now(BERLIN).date()
    task_id = str(uuid5(NAMESPACE_URL, f"agency-w:{owner_id}:neonia_story_reply_topics:{day}"))
    rows = telegram._sb_get(TASK_TABLE, {
        "id": f"eq.{task_id}", "owner_telegram_id": f"eq.{owner_id}",
        "task_kind": "eq.neonia_story_reply_topics", "select": "result", "limit": 1,
    })
    return rows[0]["result"] if rows else None


def _find_telegram_wait(owner_id, now):
    rows = telegram._sb_get(TASK_TABLE, {
        "owner_telegram_id": f"eq.{owner_id}", "task_kind": "eq.neonia_telegram_floodwait",
        "select": "result", "order": "created_at.desc", "limit": 1,
    })
    if rows:
        until = datetime.fromisoformat(rows[0]["result"]["until"])
        if until > now:
            raise RuntimeError(f"Telegram приостановил поиск до {until.astimezone(BERLIN):%d.%m %H:%M:%S}.")


def search_story_reply_topics(owner_id):
    from telethon.errors import FloodWaitError
    from telegram_stories_ui import fetch_telegram_story_feed, _persisted_story_cooldown_authors
    import re

    if owner_id != PILOT_OWNER:
        raise RuntimeError("Поиск Stories недоступен для этого кабинета.")
    now = datetime.now(timezone.utc)
    day = now.astimezone(BERLIN).date()
    _find_telegram_wait(owner_id, now)
    prior = load_story_reply_topics(owner_id) or {}
    recommendations = [
        item for item in prior.get("recommendations", [])
        if item.get("expire_date") and datetime.fromisoformat(item["expire_date"]) > now
    ]
    if len(recommendations) >= 5:
        return prior
    claim_id = str(uuid5(NAMESPACE_URL, f"agency-w:{owner_id}:manual-story-search:{day}"))
    inserted = telegram._sb_post(TASK_TABLE, {
        "id": claim_id, "owner_telegram_id": owner_id, "assignment": "Ручной поиск Stories",
        "task_kind": "neonia_story_manual_search", "status": "В работе",
    }, prefer="resolution=ignore-duplicates,return=representation")
    if not inserted:
        raise RuntimeError("Контрольный поиск Stories сегодня уже запускался.")
    authors = _persisted_story_cooldown_authors(owner_id)
    state, _ = telegram._workspace_state(owner_id)
    if not state:
        raise RuntimeError("Не удалось проверить историю Stories.")
    previous = telegram._sb_get(TASK_TABLE, {
        "owner_telegram_id": f"eq.{owner_id}", "task_kind": "eq.neonia_story_reply_topics",
        "created_at": f"gte.{(now - timedelta(days=30)).isoformat()}", "select": "result",
    })
    authors.update(
        item["telegram_id"] for row in previous
        for item in (row.get("result") or {}).get("recommendations", [])
    )
    keys = {f"{x['telegram_id']}:{x['story_id']}" for x in state.get("story_rotation_history", [])
            if x.get("telegram_id") and x.get("story_id")}
    try:
        feed = asyncio.run(asyncio.wait_for(fetch_telegram_story_feed(
            owner_id, limit=30, excluded_author_ids=authors, excluded_story_keys=keys,
            public_captions_only=True, max_pages=3,
        ), timeout=45))
    except FloodWaitError as exc:
        observed = datetime.now(timezone.utc)
        block = telegram._sb_post(TASK_TABLE, {
            "owner_telegram_id": owner_id, "task_kind": "neonia_telegram_floodwait",
            "assignment": "Остановка поиска Telegram", "status": "В работе",
            "result": {"seconds": exc.seconds,
                       "until": (observed + timedelta(seconds=exc.seconds)).isoformat()},
        })
        if not block:
            raise RuntimeError("Не подтверждена запись ограничения Telegram.")
        raise
    for item in feed["stories"]:
        caption = re.sub(r"https?://\S+|[@#]\w+", "", item["caption"])
        if (item["telegram_id"] in authors or not item["story_url"] or not item["expire_date"]
                or len(re.findall(r"[^\W\d_]+", caption)) < 5):
            continue
        recommendations.append({**item, "reason": "В публичной подписи есть тема для личного ответа.",
                                "reply": "", "story_index": len(recommendations) + 1})
        authors.add(item["telegram_id"])
        if len(recommendations) == 5:
            break
    result = {"day": day.isoformat(), "target": 5, "stories": recommendations,
              "recommendations": recommendations, "checked": feed["checked"],
              "available_people": feed["available_people"], "skipped_repeats": feed["skipped_repeats"],
              "selection": "reply_topics"}
    task_id = str(uuid5(NAMESPACE_URL, f"agency-w:{owner_id}:neonia_story_reply_topics:{day}"))
    telegram._sb_post(TASK_TABLE, {
        "id": task_id, "owner_telegram_id": owner_id, "assignment": "Поводы для ответа",
        "task_kind": "neonia_story_reply_topics", "status": "Выполнено", "result": result,
    }, prefer="resolution=merge-duplicates,return=representation")
    saved = load_story_reply_topics(owner_id)
    if saved != result:
        raise RuntimeError("Не удалось подтвердить сохранение подборки Stories.")
    return saved


def reserve_story_draft(owner_id, story):
    if owner_id != PILOT_OWNER:
        return False
    day = datetime.now(BERLIN).date()
    task_id = str(uuid5(NAMESPACE_URL, f"agency-w:{owner_id}:story-control-draft:{day}"))
    return bool(telegram._sb_post(TASK_TABLE, {
        "id": task_id, "owner_telegram_id": owner_id,
        "assignment": "Контрольный черновик ответа на Story",
        "task_kind": "neonia_story_control_draft", "status": "В работе",
        "result": {"telegram_id": story["telegram_id"], "story_id": story["story_id"]},
    }, prefer="resolution=ignore-duplicates,return=representation"))


def _dedicated_telegram_session():
    session = os.getenv("NEONIA_PILOT_TELEGRAM_SESSION", "").strip()
    if not session:
        raise RuntimeError("neonia_pilot_telegram_session_missing")
    return session


def _run_daily_stories():
    from telegram_stories_ui import (
        _delegation_story_recommendations, _persisted_story_cooldown_authors,
        fetch_telegram_story_feed,
    )

    existing = load_daily_stories(PILOT_OWNER)
    if existing is not None:
        return _story_report(existing, status="ready")
    session = _dedicated_telegram_session()
    then = datetime.now(timezone.utc) - timedelta(days=30)
    previous = telegram._sb_get("agency_stagirite_tasks", {
        "owner_telegram_id": f"eq.{PILOT_OWNER}", "task_kind": f"eq.{STORY_TASK}",
        "created_at": f"gte.{then.isoformat()}", "select": "result",
    })
    excluded_authors = _persisted_story_cooldown_authors(PILOT_OWNER)
    state, _ = telegram._workspace_state(PILOT_OWNER)
    if not state:
        raise RuntimeError("workspace_unreadable")
    excluded_authors.update(
        int(event["telegram_id"]) for event in state.get("story_rotation_history", [])
        if isinstance(event, dict) and str(event.get("telegram_id", "")).isdigit()
        and event.get("action") in {"shown", "replied"} and str(event.get("at", "")) >= then.isoformat()
    )
    for row in previous:
        excluded_authors.update(
            int(item["telegram_id"]) for item in (row.get("result") or {}).get("recommendations", [])
        )
    feed = asyncio.run(asyncio.wait_for(fetch_telegram_story_feed(
        PILOT_OWNER, limit=100, public_captions_only=True, excluded_author_ids=excluded_authors,
        dedicated_session=session,
    ), timeout=120))
    candidates = {}
    manual_review = []
    for item in _delegation_story_recommendations(feed["stories"], manual_review):
        candidates.setdefault(int(item["telegram_id"]), item)
    recommendations = list(candidates.values())[:5]
    for index, item in enumerate(recommendations, 1):
        item["story_index"] = index
    today = datetime.now(BERLIN).date()
    result = {
        "stories": recommendations, "recommendations": recommendations, "target": 5,
        "checked": len(feed["stories"]), "available_people": feed["available_people"],
        "skipped_repeats": feed["skipped_repeats"], "delegation_core_version": PILOT_CORE_VERSION,
        "manual_review": manual_review,
    }
    stored = telegram._sb_post(TASK_TABLE, {
        "id": _story_task_id(today), "owner_telegram_id": PILOT_OWNER,
        "assignment": "Ежедневные публичные Telegram Stories Неонии",
        "task_kind": STORY_TASK, "status": "Выполнено", "result": result,
    }, prefer="resolution=ignore-duplicates,return=representation")
    if not stored:
        raise RuntimeError("story_save_unconfirmed")
    return _story_report(result, status="prepared")


def _story_report(result, *, status):
    count = len(result.get("recommendations") or [])
    return {
        "status": status, "count": count, "saved": count,
        "available_people": result.get("available_people", 0),
        "checked": result.get("checked", 0),
        "skipped_repeats": result.get("skipped_repeats", 0),
        "manual_review": result.get("manual_review") or [],
        "reason": "Недостаточно публичных подтверждений роли и процесса." if count < 5 else "",
    }


def _previous_vk_offsets():
    rows = telegram._sb_get(TASK_TABLE, {
        "owner_telegram_id": f"eq.{PILOT_OWNER}", "task_kind": f"eq.{PILOT_RUN_TASK}",
        "result->>channel": "eq.vk", "result->source_offsets": "not.is.null",
        "status": "eq.Выполнено",
        "select": "result", "order": "created_at.desc", "limit": 1,
    })
    return (rows[0]["result"].get("source_offsets") or {}) if rows else {}


def _run_vk():
    from vk_scout_worker import _sb_get, top_up_vk_owner_now

    matches = _sb_get("agency_members", {
        "telegram_id": f"eq.{PILOT_OWNER}", "select": "member_code", "limit": 2,
    })
    if len(matches) != 1 or not matches[0].get("member_code"):
        raise RuntimeError("Pilot membership cannot be verified")
    result = top_up_vk_owner_now(
        PILOT_OWNER, matches[0]["member_code"], require_delegation=True,
        source_offsets=_previous_vk_offsets(),
    )
    return {
        "status": "prepared" if result["complete"] else "shortfall",
        "count": result["count"], "created": result["created"],
        "analyzed": result["analyzed"], "passed_threshold": result["passed_threshold"],
        "complete": result["complete"], "scan_found": result["scan_found"],
        "author_walls_read": result["author_walls_read"], "scan_exclusions": result["scan_exclusions"],
        "reason": result["reason"], "scan_stages": result["scan_stages"],
        "scan_saved": result["scan_saved"], "scan_errors": result["scan_errors"],
        "source_offsets": result["source_offsets"], "manual_review": result["manual_review"],
    }


def _run_telegram():
    result = telegram.process_owner_once(
        PILOT_OWNER, _dedicated_telegram_session(), require_delegation=True,
    )
    return {key: result[key] for key in (
        "status", "reason", "count", "missing", "source_chat_id",
        "messages_scanned", "authors_observed", "api_errors", "manual_review",
    ) if key in result}


CHANNELS = {"vk": _run_vk, "telegram": _run_telegram, "stories": _run_daily_stories}


def run_once(channel="all"):
    require_pilot_core(PILOT_OWNER)
    actions = CHANNELS if channel == "all" else {channel: CHANNELS[channel]}
    day = datetime.now(BERLIN).date()
    return {name: _channel(name, action, day) for name, action in actions.items()}


def _run_filters(name, day):
    task_id = str(uuid5(NAMESPACE_URL, f"agency-w:{PILOT_OWNER}:neonia:v85:{name}:{day}"))
    return {
        "id": f"eq.{task_id}", "owner_telegram_id": f"eq.{PILOT_OWNER}",
        "task_kind": f"eq.{PILOT_RUN_TASK}",
    }


def load_daily_run(name):
    filters = _run_filters(name, datetime.now(BERLIN).date())
    rows = telegram._sb_get(TASK_TABLE, {**filters, "select": "status,result", "limit": 1})
    if rows and rows[0]["status"] == "Выполнено":
        return rows[0]["result"]
    return None


def _channel(name, action, day):
    filters = _run_filters(name, day)
    task_id = filters["id"].removeprefix("eq.")
    context = {
        "channel": name, "day": day.isoformat(), "core_version": PILOT_CORE_VERSION,
        "commit": os.getenv("RENDER_GIT_COMMIT") or None,
    }
    try:
        claims = telegram._sb_post(TASK_TABLE, {
            "id": task_id, "owner_telegram_id": PILOT_OWNER,
            "assignment": f"Технический прогон Неонии v85: {name}",
            "task_kind": PILOT_RUN_TASK, "status": "В работе", "result": context,
        }, prefer="resolution=ignore-duplicates,return=representation")
        if not claims:
            rows = telegram._sb_get(TASK_TABLE, {**filters, "select": "status,result", "limit": 1})
            if rows and rows[0]["status"] == "Выполнено":
                return {**rows[0]["result"], "reused": True}
            return {**context, "status": "claim_unavailable", "error": "existing_or_unconfirmed_run"}
    except Exception as exc:
        return {**context, "status": "storage_error", "error": type(exc).__name__}

    try:
        result = {**context, **action()}
    except Exception as exc:
        result = {**context, "status": "failed", "error": type(exc).__name__}
    payload = {
        "status": "Выполнено", "result": result,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    for _ in range(2):
        try:
            stored = telegram._sb_patch(TASK_TABLE, {**filters, "status": "eq.В работе"}, payload)
            if stored:
                return result
            rows = telegram._sb_get(TASK_TABLE, {**filters, "select": "status,result", "limit": 1})
            if rows and rows[0]["status"] == "Выполнено":
                return rows[0]["result"]
        except Exception:
            continue
    return {**context, "status": "storage_error", "error": "run_result_unconfirmed"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("all", *CHANNELS), default="all")
    report = run_once(parser.parse_args().channel)
    log_report = {
        name: {**{key: value for key, value in result.items() if key not in {"manual_review", "source_offsets"}},
               "manual_review_count": len(result.get("manual_review") or [])}
        for name, result in report.items()
    }
    print("NEONIA_V85_DAILY", log_report, flush=True)
    if any(value.get("error") or value.get("status") in {
        "storage_error", "qualification_stopped", "skip", "api_error",
    } for value in report.values()):
        raise SystemExit(1)
