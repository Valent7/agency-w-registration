"""Reconcile recent confirmed cabinet sends. No Telegram requests, no delivery retries."""
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5

TASKS = "agency_stagirite_tasks"
DIALOGS = "agency_dialog_states"
STORY = "neona_story_reply_send"
ACTION = "neona_first_message_action"
EDITOR = "neona_first_message_editor"


def key(value):
    return str(uuid5(NAMESPACE_URL, value))


def receipts(storage, owner, now):
    since = (now - timedelta(hours=24)).isoformat()
    recent = storage._sb_get(TASKS, {
        "owner_telegram_id": f"eq.{owner}", "task_kind": f"in.({STORY},{ACTION})",
        "select": "id,task_kind,status,result", "created_at": "gte." + since,
        "order": "created_at.desc", "limit": 100,
    })
    for row in recent:
        # A partial receipt must neither authorize a reply nor block the
        # remaining confirmed handoffs. Never log the payload or peer.
        try:
            data = row.get("result") or {}
            if row["task_kind"] == STORY:
                if row["status"] != "Выполнено":
                    continue
                peer, story = int(data["recipient"]), int(data["story_id"])
                if story <= 0 or row["id"] != key(f"agency-w:story-reply:{owner}:{peer}:{story}"):
                    continue
            elif row["task_kind"] == ACTION and data.get("action") == "send":
                peer, story = int(data["contact_id"]), 0
                if row["id"] != key(f"agency-w:neona:{owner}:{peer}:send:"):
                    continue
                editor = key(f"agency-w:neona:{EDITOR}:{owner}:{peer}")
                saved = storage._sb_get(TASKS, {
                    "owner_telegram_id": f"eq.{owner}", "task_kind": f"eq.{EDITOR}",
                    "id": f"eq.{editor}", "select": "result", "limit": 1})
                data = saved[0]["result"] if saved else {}
                if data.get("state") != "sent" or not data.get("dispatched_at"):
                    continue
            else:
                continue
            if peer <= 0 or peer == owner or int(data.get("message_id") or 0) <= 0 or not data.get("sent_at"):
                continue
            age = now - datetime.fromisoformat(data["sent_at"])
            if timedelta(seconds=45) <= age <= timedelta(hours=24):
                yield peer, story, data
        except (KeyError, ValueError, TypeError, OverflowError, AttributeError):
            print("[TouchWatch] invalid_receipt_skipped", flush=True)


def reconcile(storage, owner, now, excluded):
    # Prefer the last confirmed outgoing for a peer. Never reset a pre-existing dialog.
    totals = {"confirmed":0, "linked":0, "protected":0, "recovered":0}
    latest = {}
    for peer, story, data in receipts(storage, owner, now):
        if peer not in latest or int(data["message_id"]) > int(latest[peer][1]["message_id"]):
            latest[peer] = story, data
    blocked = None
    for peer, (story, data) in latest.items():
        totals["confirmed"] += 1
        identity = {"owner_telegram_id":owner, "contact_telegram_id":peer}
        existing = storage._sb_get(DIALOGS, {
            **{k:f"eq.{v}" for k,v in identity.items()},
            "select":"stage,context", "limit":1})
        mid, stamp = int(data["message_id"]), data["sent_at"]
        if existing:
            ctx = existing[0].get("context") or {}
            active = (ctx.get("channel") == "telegram" and ctx.get("telegram_followup_mode") == "allowed"
                      and not ctx.get("telegram_owner_paused") and not excluded(existing[0],peer)
                      and int(ctx.get("confirmed_outbound_id") or 0) >= mid)
            totals["linked" if active else "protected"] += 1
            continue
        if blocked is None:
            state, version = storage._workspace_state(owner)
            if not version or not state:
                raise RuntimeError("workspace check failed")
            blocked = storage._blocked_ids(state)
        if peer in blocked or excluded(None,peer):
            totals["protected"] += 1
            continue
        ctx = {"channel":"telegram","confirmed_outbound_id":mid,"confirmed_outbound_at":stamp,
               "first_message_id":mid,"history_fence_incoming_id":mid,
               "pre_activation_history_forbidden":True,"telegram_followup_mode":"allowed",
               "recovered_from_receipt":True}
        if story:
            body = storage._decrypt_json(data["encrypted_text"]).get("text","").strip()
            if not body:
                raise RuntimeError("story text unavailable")
            ctx.update(activated_by="telegram_story_reply", story_reply_sent_at=stamp,story_id=story,
                       story_reply_message_id=mid,story_reply_text=body[:3000])
        else:
            ctx.update(activated_by="agency_w_first_message",first_message_sent_at=stamp)
        inserted = storage._sb_post(DIALOGS,{
            **identity,"last_incoming_message_id":mid,"context":ctx,"stage":"idle","greeted":False,
            "updated_at":now.isoformat()}, prefer="resolution=ignore-duplicates,return=representation")
        if inserted and (inserted[0].get("context") or {}).get("confirmed_outbound_id") == mid:
            totals["recovered"] += 1
        else:
            totals["protected"] += 1
    return totals


def tick():
    import neona_telegram_dialogs as core
    import telegram_scout_worker as storage
    from neona_inbound_draft import contact_excluded
    from neonia_pilot_daily import PILOT_OWNER, morning_access
    now = datetime.now(timezone.utc)
    if not morning_access(PILOT_OWNER) or not core.telegram_automatic_cutover(PILOT_OWNER):
        report = {"automatic":False}
    else:
        report = {"automatic":True, **reconcile(storage, PILOT_OWNER, now, contact_excluded)}
    if report != getattr(tick,"last",None) or getattr(tick,"due",now) <= now:
        print(f"[TouchWatch] {report}",flush=True)
        tick.last = report
        tick.due = now + timedelta(minutes=10)
