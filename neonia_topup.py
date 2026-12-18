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


def current_batch(owner):
    day = datetime.now(ZoneInfo("Europe/Berlin")).date()
    path = f"result->daily_candidate_feed->daily_batches->{day}"
    rows = db._sb_get(TABLE,{"owner_telegram_id":f"eq.{int(owner)}","task_kind":"eq.daily_candidates",
        "select":"batch:"+path,path:"not.is.null","order":"updated_at.desc,id.desc","limit":1})
    return (rows[0].get("batch") or {}) if rows else {}


def _telegram_notice(owner):
    from neonia_pilot_daily import telegram_pause_notice
    return telegram_pause_notice(owner)


def _search_status(batch, notice):
    # The saved run summary contains a historical duration, not a countdown.
    previous = str((batch.get("last_selected_search") or {}).get("message") or "")
    counts = previous.partition("Пауза Telegram на ")[0].strip()
    return " ".join(part for part in (counts, notice) if part)


def render(st, owner, area):
    owner = int(owner)
    from neonia_delegation_policy import PILOT_OWNER
    director = owner == PILOT_OWNER
    notice = _telegram_notice(owner) if director else ""
    prefix = f"topup_{area}_{owner}"
    if area == "neona":
        render_catalog(st, owner)
        if director:
            try:
                batch = current_batch(owner)
                size = len(set(batch.get("candidate_ids") or []))
                goal = max(5,int(batch.get("telegram_target",5)))
                if size >= goal:
                    st.caption(f"Дневная цель достигнута · {size} карточек. Дополнительный поиск сохранит все карточки.")
                    if st.button("🔄 Добрать ещё 5",key=prefix+"_extra"):
                        response = request_director_scan(owner)
                        if response["ok"]:
                            st.info(response["message"])
                        else:
                            st.warning(response["message"])
                elif batch.get("last_selected_search",{}).get("remaining_groups") is not None:
                    st.caption(_search_status(batch, notice))
            except Exception:
                st.warning("Не удалось проверить сохранённые карточки Telegram.")
    with st.expander("Добор кандидатов Telegram · время и запуск"):
        try:
            rows = db._sb_get(TABLE, {"owner_telegram_id": f"eq.{owner}",
                "task_kind": f"in.({AUTO},{MANUAL})", "select": "task_kind,result,updated_at",
                "order":"updated_at.desc"})
            by_kind = {r["task_kind"]:r["result"] for r in rows}
            saved = by_kind.get(AUTO, {}).get("time")
            if director:
                st.caption("Неония проверяет до двух групп за проход с перерывами между проходами. После 5/5 новый поиск запускается вручную. Паузы Telegram соблюдаются. Отправки нет.")
            else:
                st.caption("Утренняя выдача в 04:00 МСК. Добор дополняет подборку до пяти. Stories запускаются отдельно вручную. "
                       "Сообщения кандидатам не отправляются.")
            if director:
                st.write(f"Дополнительная проверка в {saved} МСК" if saved else "Круглосуточный добор включён")
            else:
                st.write(f"Автодобор ежедневно в {saved} МСК" if saved else "Автодобор выключен")
            with st.form(prefix + "_form"):
                enabled = st.checkbox("Дополнительная проверка по расписанию" if director else "Включить ежедневный автодобор", value=bool(saved))
                clock = st.time_input("Время по Москве", value=time.fromisoformat(saved or "12:00"), step=60)
                if st.form_submit_button("Сохранить время"):
                    save(owner, AUTO, clock.strftime("%H:%M") if enabled else None)
                    st.rerun()
            pending = by_kind.get(MANUAL, {}).get("next_msk")
            if pending:
                st.info(("Заявка на добор в очереди. " + notice).strip())
            if st.button("Добрать сейчас", key=prefix + "_now", disabled=bool(pending)):
                if director:
                    reply = request_director_scan(owner)
                    if not reply["ok"]:
                        st.warning(reply["message"])
                        return
                else:
                    save(owner, MANUAL)
                st.rerun()
            for row in rows:
                last = row["result"].get("last")
                if last:
                    st.caption(f"Последний запуск · {last['when']} МСК · Telegram · {last['people']} чел." if last.get("ok") else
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


def render_director_health(st, owner):
    from neonia_delegation_policy import PILOT_OWNER
    if int(owner) != PILOT_OWNER:
        return
    local = datetime.now(ZoneInfo("Europe/Berlin"))
    try:
        rows = db._sb_get(TABLE, {
            "owner_telegram_id": f"eq.{int(owner)}", "task_kind": "eq.neonia_v85_scan_run",
            "updated_at": "gte." + local.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
            "result->>channel": "in.(access_check,vk,director_morning,manual_topup,personal_topup)",
            "select": "result,updated_at", "order": "updated_at.desc",
        })
        records = [row["result"] for row in rows if isinstance(row.get("result"), dict)]
        health = next((r for r in records if r.get("channel") == "access_check"), {})
        issues = []
        if health.get("status") != "checked":
            if local.hour >= 3:
                issues.append("Нет подтверждения проверки подключений.")
        else:
            vk = health.get("vk") or {}
            for method in ("wall.get", "wall.getComments"):
                if vk.get(method) != "ok":
                    issues.append(f"VK {method} — {vk.get(method) or 'доступ не подтверждён'}.")
            ig = health.get("instagram") or {}
            if not ig.get("identity"):
                issues.append("Instagram не подтвердил подключённый аккаунт.")
            if not ig.get("radar"):
                issues.append("Поиск Instagram не подключён.")
            for label, expiry in (("VK ID", vk.get("oauth_expiry")), ("Instagram", ig.get("expires"))):
                if expiry:
                    deadline = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                    if deadline < local + timedelta(days=7):
                        issues.append(f"{label} — срок токена до {deadline.date().isoformat()}.")
            if (health.get("models") or {}).get("catalog_http") != 200:
                issues.append("Нет подтверждения доступа к списку моделей.")
        batch = current_batch(owner)
        if batch:
            size = len(set(batch.get("candidate_ids") or []))
            goal = max(5,int(batch.get("telegram_target",5)))
            if size < goal:
                issues.append(f"Telegram — {size}/{goal}. " + _search_status(batch, _telegram_notice(owner)))
        elif local.hour >= 3:
            issues.append("Нет подтверждения сегодняшней выдачи Telegram.")
        if local.hour >= 3:
            vk_run = next((r for r in records if r.get("channel") == "vk"), {})
            if not vk_run:
                issues.append("Выдача VK за сегодня не подтверждена.")
            elif not vk_run.get("status"):
                issues.append("Поиск VK начат, завершение не подтверждено.")
            elif int(vk_run.get("count") or 0) < 5:
                issues.append(f"VK — {int(vk_run.get('count') or 0)}/5. " +
                              str(vk_run.get("reason") or "Проверьте журнал поиска.")[:180])
        if issues:
            st.warning("Контроль Неонии · " + " ".join(issues))
    except Exception:
        st.warning("Не удалось получить журнал проверки подключений Неонии.")


def recover_daily_cards(owner, day, cards, excluded):
    missing = {int(i) for i in day.get("candidate_ids") or [] if str(i).isdigit()} - set(cards) - excluded
    if not missing:
        return
    try:
        state, version = db._workspace_state(int(owner))
        if not version:
            return
        missing -= db._blocked_ids(state) | db._sent_ids(state)
        for card in state.get("candidates") or []:
            if isinstance(card, dict) and str(card.get("telegram_id")).isdigit():
                uid = int(card["telegram_id"])
                if uid in missing:
                    cards[uid] = card
    except Exception:
        # The panel reports the difference without creating a second search.
        return


def request_director_scan(owner):
    from neonia_delegation_policy import PILOT_OWNER
    if int(owner) != PILOT_OWNER:
        raise PermissionError("Только для директора")
    try:
        rows = db._sb_get(TABLE, {"id":"eq."+key(owner,MANUAL), "task_kind":"eq."+MANUAL,
                                 "owner_telegram_id":f"eq.{owner}", "select":"result"})
        if not rows or not rows[0]["result"].get("next_msk"):
            save(owner, MANUAL)
        return {"ok":True, "message":("Заявка на добор в очереди. " + _telegram_notice(owner)).strip()}
    except Exception:
        return {"ok":False,"message":"Не удалось подтвердить заявку на добор Telegram."}


def render_catalog(st, owner):
    from neonia_delegation_policy import PILOT_OWNER
    if int(owner) != PILOT_OWNER:
        return
    from neonia_daily_source import selected_chat_details
    try:
        rows = db._sb_get(TABLE, {"owner_telegram_id":f"eq.{owner}",
            "task_kind":"eq.neonia_public_catalog","select":"result","limit":1})
        catalog = rows[0]["result"] if rows else {}
        groups = dict(catalog.get("groups", {}))
        state, _ = db._workspace_state(owner)
        chat = selected_chat_details(state)
        if chat and chat.get("username"):
            groups.setdefault(str(chat["chat_id"]), dict(title=chat["title"], topic="Бизнес-клубы",
                public_username=chat["username"].lstrip("@")))
        scores = (state.get("source_progress") or {}).get("group_scores", {})
        with st.expander(f"Источники Telegram · {len(groups)} сообществ"):
            st.caption("Каталог открытых групп по названию и адресу. Показатели последней проверки публикаций и накопленные результаты. Прочерк означает, что проверки ещё не было.")
            if catalog.get("error"):
                st.warning("Обновление каталога приостановлено · " + str(catalog["error"]))
            table = []
            for key_id, group in groups.items():
                stat = scores.get(key_id, {})
                last = stat.get("last", {})
                table.append({"Группа":group["title"], "Направление":group["topic"],
                    "Ссылка":"https://t.me/"+group["public_username"],
                    "Дата UTC":last.get("day","—"), "Публикации":last.get("posts"),
                    "Авторы":last.get("authors"), "Отобрано":last.get("found"),
                    "Результат":last.get("reason","—"), "Проверок":stat.get("runs",0),
                    "Всего отобрано":stat.get("found",0)})
            if table:
                st.dataframe(sorted(table,key=lambda r:(-r["Проверок"],r["Группа"])),
                    hide_index=True,column_config={"Ссылка":st.column_config.LinkColumn("Группа в Telegram")})
    except Exception:
        st.warning("Не удалось загрузить результаты по группам Telegram.")
