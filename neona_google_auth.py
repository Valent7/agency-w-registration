"""Owner-only OAuth. Keep browser state short lived and tokens encrypted at rest."""
from __future__ import annotations
import asyncio
import base64
import hashlib
import json
import os
import secrets
from urllib.parse import urlencode

from cryptography.fernet import Fernet
from starlette.requests import Request
from starlette.responses import RedirectResponse, PlainTextResponse, Response

ORIGIN = "https://instagram-webhook-zeuv.onrender.com"
CALLBACK = ORIGIN + "/neona/google/callback"
COOKIE = "__Host-neona-calendar"
CAL = "https://www.googleapis.com/auth/calendar."
SCOPES = ["openid", "email", CAL+"events.owned", CAL+"freebusy"]
HEADERS = {"Cache-Control":"no-store", "Referrer-Policy":"no-referrer",
           "Content-Security-Policy":"default-src 'none'; frame-ancestors 'none'"}


def cipher() -> Fernet:
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"neona-calendar-oauth-v1").derive(base64.urlsafe_b64decode(os.environ["FERNET_KEY"]))
    return Fernet(base64.urlsafe_b64encode(key))


def subject() -> dict:
    return {"owner":int(os.environ["NEONA_GCAL_OWNER_ID"]),
            "client":os.environ["NEONA_GCAL_CLIENT_ID"],
            "email":os.environ["NEONA_GCAL_EMAIL"].strip().casefold()}


def load_refresh() -> str | None:
    from public_neona_booking import _rows
    who = subject()
    records = _rows("neona_calendar_grants", {"owner_id":"eq."+str(who["owner"]),
                                              "select":"sealed","limit":1})
    if not records:
        return None
    data = json.loads(cipher().decrypt(records[0]["sealed"].encode()))
    if data["binding"] != who:
        raise ValueError("account changed")
    return data["refresh"]


def save_refresh(refresh: str) -> None:
    import requests
    who = subject()
    sealed = cipher().encrypt(json.dumps({"binding":who,"refresh":refresh}).encode()).decode()
    key = os.environ["SUPABASE_SECRET_KEY"]
    result = requests.post(os.environ["SUPABASE_URL"].rstrip("/")+"/rest/v1/neona_calendar_grants",
        json={"owner_id":who["owner"],"sealed":sealed},
        headers={"apikey":key,"Authorization":"Bearer "+key,
                 "Prefer":"resolution=merge-duplicates,return=minimal"},timeout=8)
    result.raise_for_status()


async def connect(request: Request) -> Response:
    if not all(os.getenv("NEONA_GCAL_"+key) for key in ("CLIENT_ID","CLIENT_SECRET","OWNER_ID","EMAIL")):
        return PlainTextResponse("Подключение пока не настроено.",503,headers=HEADERS)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    query = urlencode(dict(client_id=subject()["client"],redirect_uri=CALLBACK,response_type="code",
                           scope=" ".join(SCOPES),state=nonce,access_type="offline",
                           prompt="select_account consent",code_challenge=challenge,code_challenge_method="S256"))
    resp = RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?"+query,302,headers=HEADERS)
    resp.set_cookie(COOKIE,cipher().encrypt(json.dumps([nonce,verifier]).encode()).decode(),
                    max_age=600,secure=True,httponly=True,samesite="lax",path="/")
    return resp


def exchange(code: str, verifier: str) -> None:
    import requests
    who = subject()
    token = requests.post("https://oauth2.googleapis.com/token",data={
        "client_id":who["client"],"client_secret":os.environ["NEONA_GCAL_CLIENT_SECRET"],
        "grant_type":"authorization_code","code":code,"redirect_uri":CALLBACK,
        "code_verifier":verifier},timeout=8)
    token.raise_for_status()
    grant = token.json()
    if not set(SCOPES[2:]).issubset(grant["scope"].split()) or not grant.get("refresh_token"):
        raise ValueError("incomplete grant")
    headers = {"Authorization":"Bearer "+grant["access_token"]}
    resp = requests.get("https://openidconnect.googleapis.com/v1/userinfo", headers=headers, timeout=6)
    resp.raise_for_status()
    user = resp.json()
    if user.get("email_verified") is not True or user["email"].casefold()!=who["email"]:
        raise ValueError("different owner")
    # Verify calendar access before changing a working grant. Never inspect event contents.
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    reply = requests.post("https://www.googleapis.com/calendar/v3/freeBusy",
        json={"items":[{"id":"primary"}],"timeMin":now.isoformat(),
              "timeMax":(now+timedelta(minutes=1)).isoformat()},headers=headers,timeout=6)
    reply.raise_for_status()
    result = reply.json()["calendars"]["primary"]
    if result.get("errors") or not isinstance(result.get("busy"),list):
        raise ValueError("no calendar")
    save_refresh(grant["refresh_token"])


async def callback(request: Request) -> Response:
    try:
        state, verifier = json.loads(cipher().decrypt(request.cookies[COOKIE].encode(),ttl=600))
        if not secrets.compare_digest(state,request.query_params["state"]):
            raise ValueError("wrong state")
        await asyncio.to_thread(exchange,request.query_params["code"],verifier)
        from neona_google_calendar import activate
        activate()
        resp = PlainTextResponse("Основной календарь Google подключён. Можно закрыть окно.",headers=HEADERS)
    except Exception:
        resp = PlainTextResponse("Подключение не завершено. Проверьте аккаунт и разрешения Google.",400,headers=HEADERS)
    resp.delete_cookie(COOKIE,path="/",secure=True,httponly=True,samesite="lax")
    return resp
