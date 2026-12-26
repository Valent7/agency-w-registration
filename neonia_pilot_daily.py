"""Scheduled Neonia search and budgeted Director Stories preparation."""
from datetime import datetime, timedelta, timezone
import argparse
import json
import asyncio
import os
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from neonia_delegation_policy import PILOT_CORE_VERSION, PILOT_OWNER, require_pilot_core
from neonia_daily_source import PILOT_RUN_TASK
import telegram_scout_worker as telegram
from story_dismissals import dismissed_authors, stored_dismissals

STORY_TASK = "neonia_v85_stories"
TASK_TABLE = "agency_stagirite_tasks"
BERLIN = ZoneInfo("Europe/Berlin")


def _story_task_id(day):
    return str(uuid5(NAMESPACE_URL, f"agency-w:{PILOT_OWNER}:{STORY_TASK}:{day}"))


def _exclude_closed_story_authors(owner_id, result):
    from neona_inbound_draft import excluded_telegram_contacts

    excluded = set(excluded_telegram_contacts(owner_id, telegram._sb_get))
    excluded.update(stored_dismissals(owner_id))
    return {
        **result,
        **{key: [item for item in result[key] if int(item["telegram_id"]) not in excluded]
           for key in ("stories", "recommendations", "manual_review") if key in result},
    }


def load_daily_stories(owner_id):
    if owner_id != PILOT_OWNER:
        return None
    rows = telegram._sb_get("agency_stagirite_tasks", {
        "id": f"eq.{_story_task_id(datetime.now(BERLIN).date())}",
        "owner_telegram_id": f"eq.{owner_id}", "task_kind": f"eq.{STORY_TASK}",
        "select": "result", "limit": 1,
    })
    return _exclude_closed_story_authors(owner_id, rows[0]["result"]) if rows else None


STORY_SCAN_TASK = "neonia_story_radar_scan"


def morning_access(owner_id):
    from agency_access_control import is_agency_access_revoked
    owner_id = int(owner_id)
    if owner_id <= 0 or is_agency_access_revoked(owner_id):
        return False
    if owner_id == PILOT_OWNER:
        return True
    key = {"telegram_id": f"eq.{owner_id}", "select": "status"}
    members = telegram._sb_get("agency_members", key)
    return any(str(m["status"]).strip("'") == "active" for m in members) and any(
        p["status"] in ("confirmed", "legacy_active")
        for p in telegram._sb_get("partner_activations", key)
    )


def load_story_reply_topics(owner_id):
    if not morning_access(owner_id):
        return None
    now = datetime.now(timezone.utc)
    rows = telegram._sb_get(TASK_TABLE, {
        "owner_telegram_id": f"eq.{owner_id}",
        "task_kind": f"in.(neonia_story_reply_topics,{STORY_SCAN_TASK})",
        "created_at": f"gte.{(now - timedelta(days=2)).isoformat()}",
        "select": "task_kind,result", "order": "created_at.desc,id.desc",
    })
    if not rows:
        return None
    candidates = {}
    for row in rows:
        for item in (row.get("result") or {}).get("recommendations", []):
            if item.get("expire_date") and datetime.fromisoformat(item["expire_date"]) > now:
                candidates.setdefault((item["telegram_id"], item["story_id"]), item)
    latest = next((row["result"] for row in rows if row.get("task_kind") == STORY_SCAN_TASK), {})
    return _exclude_closed_story_authors(owner_id, {**latest, "recommendations": list(candidates.values())})


class TelegramSearchPaused(RuntimeError):
    """An existing Telegram cooldown still applies."""

    def __init__(self, message, *, until=None):
        super().__init__(message)
        self.until = until


def _find_telegram_wait(owner_id, now, *, background=False):
    rows = telegram._sb_get(TASK_TABLE, {
        "owner_telegram_id": f"eq.{owner_id}", "task_kind": "eq.neonia_telegram_floodwait",
        "select": "result", "order": "result->>until.desc.nullslast", "limit": 3 if background else 1,
    })
    if rows:
        # All deadlines are stored as UTC ISO strings by _save_telegram_wait.
        until = datetime.fromisoformat(rows[0]["result"]["until"])
        if until > now:
            raise TelegramSearchPaused(f"Telegram приостановил поиск до {until.astimezone(BERLIN):%d.%m %H:%M:%S}.", until=until)

        if background:
            # Protect only scheduled discovery. Never extend the provider's
            # recorded deadline or delay conversation handling and delivery.
            recent = [row["result"] for row in rows
                      if datetime.fromisoformat(row["result"]["until"]) > now - timedelta(hours=2)]
            if recent:
                observed = until - timedelta(seconds=int(recent[0]["seconds"]))
                rest_until = observed + timedelta(minutes=(15, 30, 60)[len(recent)-1])
                if now < rest_until:
                    return rest_until
        else:
            return until


def _save_telegram_wait(owner_id, seconds):
    observed = datetime.now(timezone.utc)
    if not telegram._sb_post(TASK_TABLE, {
        "owner_telegram_id": owner_id, "task_kind": "neonia_telegram_floodwait",
        "assignment": "Пауза Telegram", "status": "В работе",
        "result": {"seconds": seconds,
                   "until": (observed + timedelta(seconds=seconds)).isoformat()},
    }):
        raise RuntimeError("Не подтверждена запись ограничения Telegram.")


def search_story_reply_topics(owner_id, *, cursor=None, excluded=()):
    from telethon.errors import FloodWaitError
    from telegram_stories_ui import TelegramStoriesError, fetch_telegram_story_feed
    from neona_inbound_draft import excluded_telegram_contacts
    from neona_story_quality import is_ad_only_caption
    import re

    if not morning_access(owner_id):
        raise TelegramStoriesError("Поиск Stories недоступен для этого кабинета.")
    now = datetime.now(timezone.utc)
    _find_telegram_wait(owner_id, now)
    try:
        feed = asyncio.run(asyncio.wait_for(fetch_telegram_story_feed(
            owner_id, limit=500, excluded_story_keys=set(excluded),
            excluded_author_ids=(set(excluded_telegram_contacts(owner_id, telegram._sb_get))
                                 | stored_dismissals(owner_id)),
            public_captions_only=True, include_public_media=(int(owner_id) == PILOT_OWNER), max_pages=3, start_state=cursor,
        ), timeout=45))
    except FloodWaitError as exc:
        _save_telegram_wait(owner_id, exc.seconds)
        print(f"[StoryWatch] flood_source=story_feed seconds={exc.seconds}", flush=True)
        raise
    recommendations = []
    rejections = {}
    for item in feed["stories"]:
        caption = re.sub(r"https?://\S+|[@#]\w+", "", item["caption"])
        reason = None
        if not item["story_url"] or not item["expire_date"]:
            reason = "missing_public_link_or_expiry"
        elif not item.get("media_only") and not re.search(r"[^\W\d_]", caption):
            reason = "no_meaningful_caption"
        elif is_ad_only_caption(caption):
            reason = "advertisement_only"
        if reason is None:
            recommendations.append(item)
        else:
            rejections[reason] = rejections.get(reason, 0) + 1
    from neona_story_drafts import _eligible_story_authors

    eligible = _eligible_story_authors(owner_id, recommendations, rejections=rejections)
    result = {
        "day": now.astimezone(BERLIN).date().isoformat(),
        "target": 5, "recommendations": eligible,
        "excluded_after_scan": len(recommendations) - len(eligible),
        "rejection_reasons": rejections,
        "pages": feed["pages"], "active_stories": feed["active_stories"],
        "excluded_authors": feed["excluded_authors"],
        "duplicate_stories": feed["duplicate_stories"],
        "pagination_stalled": feed["pagination_stalled"],
        "checked": feed["checked"], "available_people": feed["available_people"],
        "skipped_repeats": feed["skipped_repeats"], "next_state": feed.get("next_state"),
    }
    if not telegram._sb_post(TASK_TABLE, {
        "id": str(uuid4()), "owner_telegram_id": owner_id, "assignment": "Чтение ленты Stories",
        "task_kind": STORY_SCAN_TASK, "status": "Выполнено", "result": result,
    }):
        raise TelegramStoriesError("Не удалось сохранить найденные Stories и позицию ленты.")
    return result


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
    from neona_inbound_draft import excluded_telegram_contacts

    excluded_authors = _persisted_story_cooldown_authors(PILOT_OWNER)
    excluded_authors.update(excluded_telegram_contacts(PILOT_OWNER, telegram._sb_get))
    state, _ = telegram._workspace_state(PILOT_OWNER)
    if not state:
        raise RuntimeError("workspace_unreadable")
    excluded_authors.update(dismissed_authors(state.get("story_rotation_history")))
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
    """Only configured communities and local evidence scoring, never paid fallback."""
    from vk_scout import scan_vk_delegation_sources, score_vk_candidates, load_today_vk_assignments
    from vk_quality_daily import ensure_quality_vk_assignments
    from neonia_delegation_policy import approved_for_owner, vk_delegation_proof
    from vk_scout_worker import _load_target_profiles
    from neona_reglament import neona_identity

    target = _load_target_profiles([PILOT_OWNER]).get(PILOT_OWNER)
    if not approved_for_owner(PILOT_OWNER, target):
        return {"status": "blocked", "reason": "Нет утверждённого портрета VK."}
    matches = telegram._sb_get("agency_members", {
        "telegram_id": f"eq.{PILOT_OWNER}", "select": "member_code,first_name", "limit": 2,
    })
    if len(matches) != 1 or not matches[0].get("member_code"):
        raise RuntimeError("Pilot membership cannot be verified")
    member = matches[0]
    def prepare():
        return ensure_quality_vk_assignments(PILOT_OWNER, member["member_code"], limit=5,
            min_score=50, expanded=True, passport_version=target["marketing_passport_version"],
            marketing_project_id=target["marketing_project_id"])
    prepared = prepare()
    scan, scored = {}, {}
    if not prepared.get("complete") and not (prepared.get("diagnostics") or {}).get("insert_errors"):
        scan = scan_vk_delegation_sources(PILOT_OWNER, max_sources=10, configured_only=True)
        scored = score_vk_candidates(PILOT_OWNER, target, ask_openai_fn=None, local_delegation=True,
            reanalyze_exhausted=False, priority_ids=scan.get("active_context_ids"), limit=100, min_score=50)
        prepared = prepare()
    cards = load_today_vk_assignments(PILOT_OWNER)
    drafts = 0
    for card in cards:
        if card.get("invited_at") or card.get("status") not in ("reserved", "prepared"):
            continue
        if card.get("invitation_text"):
            drafts += 1
            continue
        proof = vk_delegation_proof(card)
        name = str(card.get("first_name") or "").strip()
        if not proof or not name or not member.get("first_name"):
            continue
        date = datetime.fromtimestamp(int(proof["timestamp"]), BERLIN).strftime("%d.%m")
        identity = neona_identity(member["first_name"])
        text = f"{name}, здравствуйте! {identity} Увидела вашу запись от {date} во ВКонтакте. Рада познакомиться!"
        saved = telegram._sb_patch("agency_vk_assignments", {
            "id": f"eq.{card['id']}", "owner_telegram_id": f"eq.{PILOT_OWNER}",
            "vk_user_id": f"eq.{card['vk_user_id']}", "status": "in.(reserved,prepared)",
            "invitation_text": "is.null", "invited_at": "is.null", "daily_position": "not.is.null",
        }, {"invitation_text": text, "prepared_at": datetime.now(timezone.utc).isoformat()})
        drafts += int(bool(saved and saved[0].get("invitation_text") == text))
    count = len({c["vk_user_id"] for c in cards if not c.get("invited_at") and c.get("status") in ("reserved", "prepared")})
    reason = "Не хватило новых профилей с подтверждённой деятельностью и свежей активностью."
    if (prepared.get("diagnostics") or {}).get("insert_errors"):
        reason = "Не удалось сохранить карточки VK."
    elif scan.get("errors"):
        reason = "Часть источников VK недоступна."
    elif count == 5:
        reason = "" if drafts == 5 else "Подготовлены не все черновики."
    return {"status": "prepared" if count == drafts == 5 else "shortfall",
            "count": count, "drafts": drafts, "reason": reason, "sources": scan.get("sources_checked", 0),
            "diagnostics": {k:scan.get(k) for k in ("public_authors","private","history","wall_errors")},
            "walls": scan.get("author_walls_read", 0), "found": scan.get("candidates_found", 0), "analyzed": scored.get("analyzed", 0),
            "errors": len(scan.get("errors", [])), "excluded": scan.get("scan_exclusions", {})}


def _run_telegram():
    result = telegram.process_owner_once(
        PILOT_OWNER, _dedicated_telegram_session(), require_delegation=True,
    )
    return {key: result[key] for key in (
        "status", "reason", "count", "missing", "source_chat_id",
        "messages_scanned", "authors_observed", "api_errors", "manual_review",
    ) if key in result}


CHANNELS = {"vk": _run_vk, "telegram": _run_telegram}


def run_once(channel="all"):
    require_pilot_core(PILOT_OWNER)
    actions = CHANNELS if channel == "all" else {channel: CHANNELS[channel]}
    day = datetime.now(BERLIN).date()
    return {name: _channel(name, action, day) for name, action in actions.items()}


def _run_filters(name, day, owner_id=PILOT_OWNER, slot=0):
    suffix = f":{slot}" if slot else ""
    task_id = str(uuid5(NAMESPACE_URL, f"agency-w:{owner_id}:neonia:v85:{name}:{day}{suffix}"))
    return {
        "id": f"eq.{task_id}", "owner_telegram_id": f"eq.{owner_id}",
        "task_kind": f"eq.{PILOT_RUN_TASK}",
    }


def load_daily_run(name):
    filters = _run_filters(name, datetime.now(BERLIN).date())
    rows = telegram._sb_get(TASK_TABLE, {**filters, "select": "status,result", "limit": 1})
    if rows and rows[0]["status"] == "Выполнено":
        return rows[0]["result"]
    return None


def _channel(name, action, day, *, owner_id=PILOT_OWNER, slot=0):
    filters = _run_filters(name, day, owner_id, slot)
    task_id = filters["id"].removeprefix("eq.")
    context = {
        "channel": name, "slot": slot, "day": day.isoformat(), "core_version": PILOT_CORE_VERSION,
        "commit": os.getenv("RENDER_GIT_COMMIT") or None,
    }
    try:
        claims = telegram._sb_post(TASK_TABLE, {
            "id": task_id, "owner_telegram_id": owner_id,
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


def run_director_morning(now=None):
    """Use the existing durable, once-per-day run journal for Director work."""
    local = (now or datetime.now(timezone.utc)).astimezone(BERLIN)
    if local.astimezone(ZoneInfo("Europe/Moscow")).hour != 4 or local.date().isoformat() < "2026-12-07":
        return {"status": "outside_morning_window"}
    from agency_access_control import is_agency_access_revoked
    if is_agency_access_revoked(PILOT_OWNER):
        return {"status": "director_access_revoked"}
    return _channel("director_morning", _director_morning_results, local.date())


def _director_morning_results(*, owner_id=PILOT_OWNER):
    from stagirite_center import ensure_weekly_candidates_for_neona

    try:
        if owner_id == PILOT_OWNER:
            # One batch only. The worker schedules the next one after a rest.
            _find_telegram_wait(owner_id, datetime.now(timezone.utc))
            partners = ensure_weekly_candidates_for_neona(owner_id,force_prepare=True,morning=True)
            partners.pop("queue", None)
            return {"status":"completed" if partners.get("complete") else "partial",
                    "partners":partners}
        from neonia_selected_source import selected_chat_details

        def progress():
            state, _ = telegram._workspace_state(owner_id)
            chat = selected_chat_details(state)
            key = str(chat["chat_id"]) if chat else ""
            positions = (state.get("source_progress") or {}).get("public_message_checkpoints") or {}
            if not key:
                return "contacts", (state.get("source_progress") or {}).get("morning_public_contacts")
            return key, positions.get(key)

        partners = {}
        for _ in range(3):
            before = progress()
            partners = ensure_weekly_candidates_for_neona(owner_id, force_prepare=True, morning=True)
            after = progress()
            if (not partners.get("ok") or partners.get("complete") or after[0] != before[0]
                    or (after == before and not partners.get("candidate_ids"))):
                break
        else:
            partners["message"] += " Достигнут предел порций за утренний запуск."
    except Exception as exc:
        partners = {"ok": False, "message": f"Поиск партнёров прерван ({type(exc).__name__})."}
    return {"status": "completed" if partners.get("complete") else "partial",
            "partners": partners}



def _director_access_check():
    """Only verified owner connections. Never log API payloads or access tokens."""
    import requests
    import time
    from instagram_auth_tools import fetch_instagram_profile

    owner = PILOT_OWNER
    def rows(table, fields, **filters):
        return telegram._sb_get(table, {"owner_telegram_id": f"eq.{owner}", "select": fields, **filters})

    def vk():
        token = os.getenv("VK_SERVICE_TOKEN")
        sources = rows("agency_vk_sources", "community_id", active="eq.true", order="priority.desc")
        result = {"sources": len(sources)}
        auth = rows("agency_vk_oauth_tokens", "scope,access_expires_at")
        if auth:
            result["oauth_expiry"] = auth[0].get("access_expires_at")
        if not token or not sources:
            return {**result, "reason": "missing_service_token_or_sources"}
        def probe(method, **params):
            response = requests.post("https://api.vk.com/method/" + method,
                data={**params, "access_token": token, "v": os.getenv("VK_API_VERSION") or "5.199"},
                timeout=10, allow_redirects=False)
            response.raise_for_status()
            body = response.json()
            code = (body.get("error") or {}).get("error_code")
            result[method] = "ok" if "response" in body else str(int(code or -1))
            return body.get("response") or {}
        for source in sources:
            group = -abs(int(source["community_id"]))
            wall = probe("wall.get", owner_id=group, count=3)
            if result["wall.get"] != "ok":
                break
            posts = wall.get("items") or []
            if posts:
                time.sleep(0.45)
                probe("wall.getComments", owner_id=group, post_id=int(posts[0]["id"]), count=1)
                break
            time.sleep(0.45)
        return result

    def instagram():
        accounts = rows("agency_instagram_connections", "instagram_account_id,access_token_encrypted,token_expires_at", status="eq.connected")
        try:
            radar = rows("agency_instagram_radar_connections", "status", status="eq.connected")
        except requests.HTTPError:
            radar = None
        if len(accounts) != 1:
            return {"identity": False, "radar": None if radar is None else bool(radar)}
        account = accounts[0]
        token = telegram._decrypt_text(account["access_token_encrypted"])
        profile = fetch_instagram_profile(token)
        uid = str(account["instagram_account_id"] or "")
        return {"identity": bool(uid and uid in (profile["id"], profile["user_id"])),
                "radar": None if radar is None else bool(radar), "expires": account["token_expires_at"]}

    def models():
        key = os.getenv("OPENAI_API_KEY")
        if not key:
            return {"configured": False}
        response = requests.get("https://api.openai.com/v1/models",
            headers={"Authorization": "Bearer " + key}, timeout=10, allow_redirects=False)
        return {"catalog_http": response.status_code}

    report = {}
    for name, check in (("vk", vk), ("instagram", instagram), ("models", models)):
        for attempt in range(2):
            try:
                report[name] = check()
                break
            except Exception as exc:
                if not attempt and isinstance(exc, (requests.Timeout, requests.ConnectionError)):
                    time.sleep(2)
                    continue
                report[name] = {"error": type(exc).__name__}
                break
    return {"status": "checked", **report}


def check_director_connections(now=None):
    local = (now or datetime.now(timezone.utc)).astimezone(BERLIN)
    if local.hour < 2 or getattr(check_director_connections, "checked", None) == local.date():
        return
    if not morning_access(PILOT_OWNER):
        return
    receipt = _channel("access_check", _director_access_check, local.date(), slot=1)
    if receipt.get("status") == "checked":
        vk = receipt.get("vk") or {}
        if (vk.get("wall.get") == vk.get("wall.getComments") == "ok"
                and os.getenv("VK_SERVICE_TOKEN") and not os.getenv("VK_SCOUT_ACCESS_TOKEN")):
            import threading
            def run():
                previous = load_daily_run("vk")
                if previous and previous.get("status") == "shortfall" and "walls" not in previous:
                    result = _channel("vk", _run_vk, local.date(), slot="author_posts")
                else:
                    result = _channel("vk", _run_vk, local.date())
                print("[StagiriteMorning] vk=" + str(result.get("status")), flush=True)
            threading.Thread(target=run, name="director-vk-daily", daemon=True).start()
        check_director_connections.checked = local.date()
    else:
        print("[StagiriteMorning] access_check=" + str(receipt.get("status")), flush=True)


def morning_cycle(now=None):
    """One initial morning run per account. Personal top-ups have their own journal."""
    zone = ZoneInfo("Europe/Moscow")
    local = (now or datetime.now(timezone.utc)).astimezone(zone)
    minutes = (local.hour - 4) * 60 + local.minute
    if not 0 <= minutes < 115:
        return
    slot = 0
    day = local.date()
    name = "director_morning"
    rows = telegram._sb_get(TASK_TABLE, {
        "task_kind": f"eq.{PILOT_RUN_TASK}", "result->>channel": f"eq.{name}",
        "result->>day": f"eq.{day}", "select": "owner_telegram_id,result,status",
    })
    skip = {int(r["owner_telegram_id"]) for r in rows}
    owners = [PILOT_OWNER]
    try:
        members = telegram._sb_get("agency_members", {"select": "telegram_id,status"})
        owners.extend(int(m["telegram_id"]) for m in members
                      if str(m["status"]).strip("'") == "active" and str(m.get("telegram_id")).isdigit())
    except Exception as exc:
        print(f"[StagiriteMorning] roster_error={type(exc).__name__}", flush=True)
    for owner in dict.fromkeys(owners):
        if owner in skip:
            continue
        if now is None and (datetime.now(zone) - local).total_seconds() >= 120:
            break  # return to the watchdog, resume from persisted receipts
        try:
            if not morning_access(owner):
                continue
            if owner == PILOT_OWNER:
                from neonia_topup import director_ready
                if not director_ready(local):
                    continue
            def prepare(owner_id=owner):
                sessions = telegram._sb_get("telegram_sessions", {
                    "select": "telegram_id", "telegram_id": f"eq.{owner_id}", "limit": 1})
                if not sessions:
                    return {"status": "partial", "error": "telegram_session_missing"}
                return _director_morning_results(owner_id=owner_id)
            receipt = _channel(name, prepare, day, owner_id=owner, slot=slot)
            if receipt.get("status") not in ("completed", "partial"):
                print(f"[StagiriteMorning] outcome={receipt.get('status')}", flush=True)
        except Exception as exc:
            print(f"[StagiriteMorning] account_error={type(exc).__name__}", flush=True)


def run_director_free_check():
    """Verify today's saved routes without taking the next morning slot."""
    from agency_access_control import is_agency_access_revoked
    if is_agency_access_revoked(PILOT_OWNER):
        return {"status": "director_access_revoked"}
    return _channel("director_free_check", _director_morning_results,
                    datetime.now(BERLIN).date())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("all", *CHANNELS), default="all")
    parser.add_argument("--director-free-check", action="store_true")
    args = parser.parse_args()
    if args.director_free_check:
        print(json.dumps(run_director_free_check(), ensure_ascii=False), flush=True)
        raise SystemExit(0)
    report = run_once(args.channel)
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
