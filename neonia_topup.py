"""One optional daily top-up and an independent on-demand request per owner."""
from datetime import datetime, time, timedelta, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo
import telegram_scout_worker as db

MSK = ZoneInfo("Europe/Moscow")
TABLE = "agency_stagirite_tasks"
AUTO = "neonia_topup_schedule"
MANUAL = "neonia_topup_request"


def key(owner, kind):
    return str(uuid5(NAMESPACE_URL, f"agency-w:{int(owner)}:{kind}"))


def minute(local):
    return local.strftime("%Y-%m-%dT%H:%M")


def next_time(local, value):
    clock = time.fromisoformat(value)
    target = local.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
    return minute(target if target > local else target + timedelta(days=1))


def save(owner, kind, value=None):
    from neonia_pilot_daily import morning_access
    if kind not in (AUTO, MANUAL) or not morning_access(owner):
        raise RuntimeError("access")
    now = datetime.now(MSK)
    result = {"time": value, "next_msk": next_time(now, value) if value else None}
    if kind == MANUAL:
        result = {"next_msk": minute(now), "request": str(uuid4())}
    row = {"id": key(owner, kind), "owner_telegram_id": int(owner), "task_kind": kind,
           "assignment": "Добор кандидатов Telegram", "status": "Настройки",
           "result": result, "updated_at": now.astimezone(timezone.utc).isoformat()}
    stored = db._sb_post(TABLE, row, prefer="resolution=merge-duplicates,return=representation")
    if not stored or stored[0].get("result") != result:
        raise RuntimeError("unconfirmed")
    return result


def render(st, owner, area):
    owner = int(owner)
    prefix = f"topup_{area}_{owner}"
    with st.expander("Добор кандидатов Telegram · время и запуск"):
        try:
            rows = db._sb_get(TABLE, {"owner_telegram_id": f"eq.{owner}",
                "task_kind": f"in.({AUTO},{MANUAL})", "select": "task_kind,result,updated_at",
                "order":"updated_at.desc"})
            by_kind = {r["task_kind"]:r["result"] for r in rows}
            saved = by_kind.get(AUTO, {}).get("time")
            st.caption("Утренняя выдача в 04:00 МСК. Добор дополняет подборку до пяти. Stories запускаются отдельно вручную. "
                       "Сообщения кандидатам не отправляются.")
            st.write(f"Автодобор ежедневно в {saved} МСК" if saved else "Автодобор выключен")
            with st.form(prefix + "_form"):
                enabled = st.checkbox("Включить ежедневный автодобор", value=bool(saved))
                clock = st.time_input("Время по Москве", value=time.fromisoformat(saved or "12:00"), step=60)
                if st.form_submit_button("Сохранить время"):
                    save(owner, AUTO, clock.strftime("%H:%M") if enabled else None)
                    st.rerun()
            pending = by_kind.get(MANUAL, {}).get("next_msk")
            if pending:
                st.info("Заявка на добор принята. Обновите страницу через несколько минут.")
            if st.button("Добрать сейчас", key=prefix + "_now", disabled=bool(pending)):
                save(owner, MANUAL)
                st.rerun()
            for row in rows:
                last = row["result"].get("last")
                if last:
                    st.caption(f"Последний запуск · {last['when']} МСК · Telegram {last['people']}/5" if last.get("ok") else
                               "Добор не завершён. Проверьте подключение Telegram и источник поиска.")
                    break
        except Exception:
            st.warning("Не удалось подтвердить настройки добора. Обновите страницу и проверьте время.")


def process(row, local):
    from neonia_pilot_daily import _channel, _director_morning_results, morning_access
    owner = int(row["owner_telegram_id"])
    kind = row["task_kind"]
    cfg = dict(row["result"])
    scheduled = kind == AUTO
    if kind not in (AUTO, MANUAL) or row["id"] != key(owner, kind):
        return
    due = datetime.fromisoformat(cfg["next_msk"]).replace(tzinfo=MSK)
    if due > local:
        return
    filters = {"id": f"eq.{row['id']}", "owner_telegram_id": f"eq.{owner}",
               "task_kind": f"eq.{kind}", "updated_at": f"eq.{row['updated_at']}"}
    if not db._sb_get(TABLE, {**filters, "select":"id"}):
        return
    from neonia_delegation_policy import PILOT_OWNER
    manual = owner == PILOT_OWNER and not scheduled
    if manual and paused(owner,local):
        return
    result = {}
    if (manual or local - due < timedelta(hours=1)) and morning_access(owner):
        def run():
            from neonia_passes import request
            mark = request.set(cfg["request"] if manual else "")
            try:
                return _director_morning_results(owner_id=owner)
            finally:
                request.reset(mark)
        result = _channel("personal_topup" if scheduled else "manual_topup", run,
                          due.date(), owner_id=owner, slot=0 if scheduled else cfg["request"])
        if result.get("status") in ("storage_error", "claim_unavailable"):
            return
    cfg["last"] = {"ok": bool(result.get("partners", {}).get("ok")),
                   "when": minute(local).replace("T", " "),
                   "people": len(result.get("partners", {}).get("candidate_ids", []))}
    cfg["next_msk"] = next_time(local, cfg["time"]) if scheduled else None
    db._sb_patch(TABLE, filters, {"result": cfg, "updated_at": datetime.now(timezone.utc).isoformat()})


def run_due(now=None):
    local = (now or datetime.now(MSK)).astimezone(MSK)
    rows = db._sb_get(TABLE, {"task_kind": f"in.({AUTO},{MANUAL})",
        "result->>next_msk": f"lte.{minute(local)}",
        "select":"id,owner_telegram_id,task_kind,result,updated_at", "order":"updated_at.asc"})
    from neonia_delegation_policy import PILOT_OWNER
    touched = False
    # Prefer the explicit request. Do not spend a second pass in this tick.
    for row in sorted(rows, key=lambda r: r["task_kind"] != MANUAL):
        try:
            if int(row["owner_telegram_id"]) == PILOT_OWNER:
                if touched or not director_ready(local):
                    continue
                touched = True
            process(row, local if now else datetime.now(MSK))
        except Exception as exc:
            print(f"[NeoniaTopup] error={type(exc).__name__}", flush=True)

    return touched


def paused(owner, now):
    from neonia_pilot_daily import _find_telegram_wait, TelegramSearchPaused
    try:
        _find_telegram_wait(owner,now)
    except TelegramSearchPaused:
        return True
    return False


def verified_count(batch: dict, state: dict) -> int:
    """Match saved candidates to current preferences, without extra Telegram calls."""
    from neonia_daily_source import owner_source, matches_daily_batch
    if not state or not matches_daily_batch(batch, *owner_source(state)):
        return 0
    def clean(value: object) -> str:
        value = str(value).strip()
        return value.lstrip("0") if value.isascii() and value.isdigit() else ""
    ids = {clean(v) for v in batch.get("candidate_ids") or []} - {""}
    archived = {clean(v) for v in batch.get("commercial_archive") or []}
    evidence = {clean(c.get("telegram_id")) for c in state.get("candidates") or []
                if isinstance(c, dict) and c.get("business_evidence")}
    return len((ids - archived) & evidence)


def director_recovery(now=None):
    """Continue until the durable goal or finite source list is exhausted."""
    from neonia_pilot_daily import PILOT_OWNER, _channel, _director_morning_results, morning_access
    from neonia_passes import BERLIN
    local = (now or datetime.now(timezone.utc)).astimezone(BERLIN)
    day = local.date()
    if not morning_access(PILOT_OWNER):
        return
    path = f"result->daily_candidate_feed->daily_batches->{day}"
    def read_batch():
        rows = db._sb_get(TABLE, {"owner_telegram_id":f"eq.{PILOT_OWNER}",
            "task_kind":"eq.daily_candidates","select":"batch:"+path,"order":"updated_at.desc,id.desc",
            path:"not.is.null","limit":1})
        return (rows[0].get("batch") or {}) if rows else {}
    batch = read_batch()
    ids = set(batch.get("candidate_ids") or [])
    goal = max(5,int(batch.get("telegram_target",5)))
    last = batch.get("last_selected_search") or {}
    needs_review = bool(ids and (batch.get("commercial_archive") is not None or last.get("commercial_version"))
                        and batch.get("commercial_review") != "context-4")
    if len(ids) >= goal and not needs_review:
        # Avoid another workspace download or paid search. Only the post-pass
        # check below may report a verified count.
        return "batch_full_unverified"
    from business_tg import VERSION
    if (not needs_review and last.get("classifier")=="context-2" and last.get("commercial_version")==VERSION and last.get("remaining_groups") == 0
            and last.get("catalog_version")):
        from neonia_group_catalog import FILTER
        meta = db._sb_get(TABLE,{**FILTER,"select":"updated_at","limit":1})
        if not meta or meta[0]["updated_at"] == last["catalog_version"]:
            return
    if paused(PILOT_OWNER,local):
        return
    slot = str(last.get("at") or "start")
    def check():
        report = _director_morning_results(owner_id=PILOT_OWNER)
        partners = report.get("partners",{})
        refreshed = read_batch()
        diagnostic = refreshed.get("last_selected_search") or {}
        saved = set(refreshed.get("candidate_ids",[]))
        count = len(saved)
        if saved:
            state,version = db._workspace_state(PILOT_OWNER)
            if not version:
                raise RuntimeError("workspace unavailable")
            count = verified_count(refreshed, state)
        return {"status":"completed" if count>=goal else "partial",
                "before":len(ids),"count":count,"attempted":True,
                "advanced":bool(diagnostic.get("at") and diagnostic.get("at") != last.get("at")),
                "remaining":diagnostic.get("remaining_groups"),
                "ok":bool(partners.get("ok")),"reason":partners.get("message","")[:600]}
    for retry in range(2):
        result = _channel("telegram_recovery",check,day,owner_id=PILOT_OWNER,
                          slot=f"queue:context-4:{VERSION}:{slot}:{retry}")
        if not result.get("reused") or result.get("ok"):
            break
    if not result.get("reused"):
        print(f"[TelegramRecovery] status={result.get('status')} count={result.get('count')} "
              f"ok={result.get('ok')} advanced={result.get('advanced')} "
              f"remaining={result.get('remaining')}",flush=True)


def _load_deadline(rows, lane):
    """Per-director background limits, reconstructed from persisted receipts.
    The minimum separation and Telegram's own deadline apply to both lanes.
    """
    if not rows:
        return None
    stamps = [(datetime.fromisoformat(r["updated_at"]), r.get("channel")) for r in rows]
    common = max(t for t, _ in stamps) + timedelta(minutes=4)
    if lane == "stories":
        stories = [t for t, c in stamps if c == "story_watch"]
        return max(common, max(stories) + timedelta(hours=3)) if stories else common
    groups = sorted((t for t,c in stamps if c and c != "story_watch"), reverse=True)
    gates = [common]
    if groups:
        gates.append(groups[0] + timedelta(minutes=15))
    if len(groups) >= 16:
        gates.append(groups[15] + timedelta(hours=6))
    return max(gates)


def director_ready(now, *, blocked=None):
    """Use durable deadlines across restarts. On storage failure never probe Telegram."""
    from neonia_delegation_policy import PILOT_OWNER
    from neonia_pilot_daily import _find_telegram_wait, TelegramSearchPaused
    try:
        rest = _find_telegram_wait(PILOT_OWNER, now, background=True)
        if isinstance(rest, datetime):
            if getattr(director_ready, "rest", None) != rest:
                print(f"[DirectorWatch] search_rest_until_utc={rest.astimezone(timezone.utc).isoformat()}", flush=True)
                director_ready.rest = rest
            return False
    except TelegramSearchPaused as pause:
        if not pause.until:
            raise
        if getattr(director_ready, "reported", None) != pause.until:
            print(f"[DirectorWatch] paused_until_utc={pause.until.isoformat()}", flush=True)
            director_ready.reported = pause.until
        return False
    rows = db._sb_get(TABLE, {"owner_telegram_id": f"eq.{PILOT_OWNER}",
        "task_kind": "eq.neonia_v85_scan_run",
        "result->>channel": "in.(director_morning,personal_topup,manual_topup,telegram_recovery,story_watch)",
        "select": "updated_at,channel:result->>channel", "order": "updated_at.desc", "limit": 24})
    # When polling both lanes, check the account and its shared lock once.
    lanes = ("groups",) if blocked is None else ("groups", "stories")
    waiting = set()
    for lane in lanes:
        until = _load_deadline(rows, lane)
        if until and now < until:
            waiting.add(lane)
            if getattr(director_ready, lane, None) != until:
                print(f"[DiscoveryLoad] lane={lane} next_utc={until.astimezone(timezone.utc).isoformat()}", flush=True)
                setattr(director_ready, lane, until)
    if blocked is not None:
        blocked.update(waiting)
    if len(waiting) == len(lanes):
        return False
    # Keep manual requests in the queue if another search has the account.
    busy = db._sb_get(TABLE, {"owner_telegram_id": f"eq.{PILOT_OWNER}",
        "task_kind": "eq.neonia_selected_search_lock", "status": "eq.В работе",
        "select": "status", "limit": 1})
    return not any(row.get("status") == "В работе" for row in busy)


def story_watch(now):
    """One bounded public caption scan per window. No model or delivery calls."""
    from neonia_pilot_daily import (PILOT_OWNER, BERLIN, _channel, _run_filters,
                                     _find_telegram_wait, load_story_reply_topics)
    local = now.astimezone(BERLIN)
    if not 6 <= local.hour < 21:
        return False
    day, slot = local.date(), (local.hour - 6) // 3
    name = "story_watch"
    filters = _run_filters(name, day, PILOT_OWNER, slot)
    if db._sb_get(TABLE, {**filters, "select": "id", "limit": 1}):
        return False

    def scan():
        from neonia_selected_source import selected_search_lock
        from neona_story_drafts import present_story_selection, _scan_next_stories
        with selected_search_lock(PILOT_OWNER, scope="stories"):
            _find_telegram_wait(PILOT_OWNER, datetime.now(timezone.utc))
            saved = load_story_reply_topics(PILOT_OWNER) or {}
            items = saved.get("recommendations", [])
            visible = present_story_selection(PILOT_OWNER, items)
            if len(visible) < 5:
                cursor = saved.get("next_state") if saved.get("day") == day.isoformat() else None
                _scan_next_stories(PILOT_OWNER, items, cursor)
                saved = load_story_reply_topics(PILOT_OWNER) or {}
                visible = present_story_selection(PILOT_OWNER, saved.get("recommendations", []))
            ready = sum(bool((v.get("draft") or {}).get("reply")) for v in visible)
            return {"status": "completed" if len(visible) >= 5 else "partial",
                    "found": len(visible), "ready": ready}

    report = _channel(name, scan, day, owner_id=PILOT_OWNER, slot=slot)
    print(f"[DirectorWatch] stories={report.get('status')} found={report.get('found')} "
          f"ready={report.get('ready')} error={report.get('error')}", flush=True)
    return True


def director_tick():
    """Run other owners even during a director cooldown. Never stack director passes."""
    from neonia_pilot_daily import PILOT_OWNER, morning_access
    now = datetime.now(timezone.utc)
    if getattr(director_tick, "heartbeat", now) <= now:
        print("[DirectorWatch] checking", flush=True)
        director_tick.heartbeat = now + timedelta(minutes=10)
    if run_due() or not morning_access(PILOT_OWNER):
        return
    blocked = set()
    if not director_ready(now, blocked=blocked):
        return
    if "stories" not in blocked and story_watch(now):
        return
    if "groups" in blocked:
        return
    if director_recovery() == "batch_full_unverified":
        return
    # Refresh the discovery catalogue only when recovery did no work.
    if director_ready(datetime.now(timezone.utc)):
        from neonia_group_catalog import refresh
        refresh()
