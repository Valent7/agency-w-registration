"""One private Google calendar per configured owner. Existing bookings are the retry queue."""
from __future__ import annotations
import asyncio
import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

log = logging.getLogger(__name__)
UTC = timezone.utc
ROOT = "https://www.googleapis.com/calendar/v3"
WAKE = asyncio.Event()
_lock = threading.Lock()
_cached = ("", 0.0)


_active = False


def activate() -> None:
    global _active, _cached
    _cached = ("", 0.0)
    _active = True
    WAKE.set()


def configured(owner: int) -> bool:
    return _active and str(owner) == os.getenv("NEONA_GCAL_OWNER_ID", "").strip() and int(owner) > 0


def access_token() -> str:
    """Never expose Google credentials in log messages or client responses."""
    import requests
    global _cached
    with _lock:
        if _cached[1] > time.monotonic():
            return _cached[0]
        from neona_google_auth import load_refresh
        refresh = load_refresh()
        if not refresh:
            raise RuntimeError("calendar not linked")
        result = requests.post("https://oauth2.googleapis.com/token", data={
            "client_id": os.environ["NEONA_GCAL_CLIENT_ID"],
            "client_secret": os.environ["NEONA_GCAL_CLIENT_SECRET"],
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        }, timeout=5)
        result.raise_for_status()
        data = result.json()
        _cached = (data["access_token"], time.monotonic() + int(data["expires_in"]) - 90)
        return _cached[0]


def api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    import requests
    global _cached
    result = requests.request(method, ROOT + path, json=body, timeout=6,
                              headers={"Authorization": "Bearer " + access_token()})
    if result.status_code == 401:
        with _lock:
            _cached = ("", 0.0)
    if result.status_code not in (404, 409, 410):
        result.raise_for_status()
    return result.status_code, result.json() if result.content else {}


def available(owner: int, start: datetime, end: datetime) -> str:
    """A network failure must never be treated as free time."""
    if not configured(owner):
        return "free"
    try:
        calendar = "primary"
        status, data = api("POST", "/freeBusy", {
            "timeMin": start.isoformat(), "timeMax": end.isoformat(),
            "items": [{"id": calendar}]})
        result = data["calendars"][calendar]
        if status != 200 or result.get("errors") or not isinstance(result.get("busy"), list):
            return "unavailable"
        return "busy_meeting" if result["busy"] else "free"
    except Exception as exc:
        log.error("NEONA_FREEBUSY_FAILURE %s", type(exc).__name__)
        return "unavailable"


def event_id(meeting: dict) -> str:
    return "a9" + hashlib.sha256(("neona-v1:" + str(meeting["id"])).encode()).hexdigest()


def same_time(a: str, b: str) -> bool:
    return datetime.fromisoformat(a.replace("Z", "+00:00")) == datetime.fromisoformat(b.replace("Z", "+00:00"))


def reconcile(meeting: dict) -> None:
    """Retry with a stable event ID. Never edit an unrelated event or send invitations."""
    if not configured(meeting["owner_telegram_id"]) or not meeting["source"].startswith("Неона — сайт "):
        return
    calendar = quote("primary", safe="")
    collection = "/calendars/" + calendar + "/events"
    uid = event_id(meeting)
    path = collection + "/" + uid
    code, remote = api("GET", path)
    cancelled = meeting["status"] in ("Отменена", "Перенесена")
    if cancelled and (code in (404, 410) or remote.get("status") == "cancelled"):
        return
    if not cancelled and meeting["status"] != "Подтверждена":
        return
    if code == 404:
        start = datetime.fromisoformat(meeting["start_at"].replace("Z","+00:00"))
        end = datetime.fromisoformat(meeting["end_at"].replace("Z","+00:00"))
        if available(meeting["owner_telegram_id"], start, end) != "free":
            raise RuntimeError("calendar conflict or unavailable")
        # No client names, contact details, links or notes leave the agency.
        payload = {"id": uid, "summary": "Встреча • Агентство W",
                   "visibility": "private", "transparency": "opaque",
                   "start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()},
                   "extendedProperties": {"private": {"neonaSync": uid}}}
        status, _ = api("POST", collection + "?sendUpdates=none", payload)
        if status not in (200, 201, 409):
            raise RuntimeError("insert failed")
        code, remote = api("GET", path)
    if (code != 200 or remote.get("id") != uid or
            remote.get("extendedProperties", {}).get("private", {}).get("neonaSync") != uid):
        raise RuntimeError("unverified calendar entry")
    if cancelled:
        if api("DELETE", path + "?sendUpdates=none")[0] not in (204,404,410):
            raise RuntimeError("cancel failed")
        return
    if remote.get("status") != "confirmed" or not all(
        same_time(remote[k]["dateTime"], meeting[k + "_at"]) for k in ("start","end")
    ):
        raise RuntimeError("calendar entry differs")


def sweep() -> bool:
    from public_neona_booking import _rows
    global _active
    if not _active:
        from neona_google_auth import load_refresh
        if not load_refresh():
            return True
        _active = True
    owner = int(os.environ["NEONA_GCAL_OWNER_ID"])
    threshold = datetime.fromisoformat(os.getenv("NEONA_GCAL_FROM","2026-12-21T00:00:00+01:00"))
    if threshold.tzinfo is None or owner <= 0:
        raise ValueError("invalid scope")
    offset, ok = 0, True
    while True:
        rows = _rows("agency_meetings", {
            "owner_telegram_id": "eq." + str(owner), "source": "like.Неона — сайт *",
            "created_at": "gte." + threshold.isoformat(),
            "end_at": "gt." + datetime.now(UTC).isoformat(),
            "select": "id,owner_telegram_id,source,status,start_at,end_at",
            "order":"start_at.asc,id.asc","limit":100,"offset":offset})
        for row in rows:
            try:
                reconcile(row)
            except Exception as exc:
                ok = False
                log.error("NEONA_SYNC_FAILURE %s %s", event_id(row)[:12], type(exc).__name__)
        if len(rows) < 100:
            return ok
        offset += len(rows)


def notify() -> None:
    """Send only a fixed incident warning to the configured agency owner."""
    import requests
    token = os.environ["NEONA_GCAL_ALERT_BOT_TOKEN"]
    response = requests.post("https://api.telegram.org/bot" + token + "/sendMessage",
        json={"chat_id": int(os.environ["NEONA_GCAL_OWNER_ID"]),
              "text":"Не удалось сверить встречи Неоны с Google. Проверьте календарь Агентства. Повтор автоматический."},
        timeout=6)
    if not response.ok or not response.json().get("ok"):
        raise RuntimeError("alert delivery failed")


async def worker() -> None:
    failures, next_alert = 0, 0.0
    while True:
        WAKE.clear()
        try:
            ok = await asyncio.to_thread(sweep)
        except Exception as exc:
            log.error("NEONA_SYNC_UNAVAILABLE %s", type(exc).__name__)
            ok = False
        failures = 0 if ok else failures + 1
        if failures >= 2 and time.monotonic() >= next_alert:
            try:
                await asyncio.to_thread(notify)
                next_alert = time.monotonic() + 3600
            except Exception as exc:
                log.error("NEONA_ALERT_FAILURE %s", type(exc).__name__)
        try:
            await asyncio.wait_for(WAKE.wait(), timeout=300 if ok else min(300,15*2**min(5,failures-1)))
        except asyncio.TimeoutError:
            pass
