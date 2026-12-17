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
    # Never replay yesterday's or stale requests after downtime.
    result = {}
    if local - due < timedelta(hours=1) and morning_access(owner):
        def run():
            return _director_morning_results(owner_id=owner)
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
    for row in rows:
        try:
            process(row, local if now else datetime.now(MSK))
        except Exception as exc:
            print(f"[NeoniaTopup] error={type(exc).__name__}", flush=True)


def director_recovery(now=None):
    """One independent morning receipt, also after worker restarts."""
    from neonia_pilot_daily import PILOT_OWNER, _channel, _director_morning_results, morning_access
    local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Europe/Berlin"))
    day = local.date()
    if not 6 <= local.hour < 11 or getattr(director_recovery, "checked", None) == day:
        return
    if not morning_access(PILOT_OWNER):
        return

    def saved():
        rows = db._sb_get(TABLE, {"owner_telegram_id":f"eq.{PILOT_OWNER}",
            "task_kind":"eq.daily_candidates","select":"result","order":"updated_at.desc,id.desc",
            f"result->daily_candidate_feed->daily_batches->{day}":"not.is.null","limit":1})
        if not rows:
            return 0
        batch = rows[0]["result"]["daily_candidate_feed"]["daily_batches"][str(day)]
        state, version = db._workspace_state(PILOT_OWNER)
        if not version:
            raise RuntimeError("workspace unavailable")
        ids = {int(i) for i in batch.get("candidate_ids", [])}
        return len(ids & {int(item["telegram_id"]) for item in state.get("candidates", [])
                          if item.get("telegram_id") and item.get("business_evidence")})

    def check():
        before = saved()
        report = _director_morning_results(owner_id=PILOT_OWNER) if before < 5 else {}
        after = saved()
        return {"status":"completed" if after >= 5 else "partial", "before":before,
                "count":after, "attempted":before < 5,
                "reason":report.get("partners",{}).get("message","")[:600]}

    result = _channel("telegram_recovery",check,day,owner_id=PILOT_OWNER)
    if result.get("status") not in ("storage_error","claim_unavailable"):
        director_recovery.checked = day
    print(f"[TelegramRecovery] status={result.get('status')} count={result.get('count')}",flush=True)
