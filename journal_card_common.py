"""Server-side journal cards. No user-provided owner identifiers or URLs."""
from __future__ import annotations
import re
from typing import Any
import requests

BUCKET = "w-journal-recordings"
TYPES = {"mp3":"audio/mpeg","m4a":"audio/mp4","wav":"audio/wav","ogg":"audio/ogg",
         "mp4":"video/mp4","webm":"video/webm"}

def signed_url(url: str, secret: str, path: str) -> str:
    """Only sign paths generated for the private journal bucket."""
    if not re.fullmatch(r"[a-f0-9]{32}\.(mp3|m4a|wav|ogg|mp4|webm)", path):
        return ""
    try:
        r = requests.post(url.rstrip("/") + "/storage/v1/object/sign/" + BUCKET + "/" + path,
            headers={"apikey":secret,"Authorization":"Bearer "+secret},
            json={"expiresIn":1800}, timeout=5)
        r.raise_for_status()
        part = r.json()["signedURL"]
        if part.startswith("/object/sign/" + BUCKET + "/" + path + "?"):
            return url.rstrip("/") + "/storage/v1" + part
    except (requests.RequestException, KeyError, ValueError, TypeError):
        pass
    return ""

def public_fields(row: dict[str, Any], url: str, secret: str) -> dict[str, str]:
    if not row.get("published") or not row.get("consent_at"):
        return {}
    card = {k: str(row.get(k) or "") for k in ("display_name","story","tg","wa","email")}
    if row.get("portrait"):
        card["photo"] = "data:image/jpeg;base64," + row["portrait"]
    path = row.get("recording") or ""
    if path:
        card["media"] = signed_url(url,secret,path)
        card["kind"] = "video" if path.endswith((".mp4",".webm")) else "audio"
    # Keep the original media field for older published cards.
    if row.get("video_path"):
        card["video"] = signed_url(url, secret, row["video_path"])
    return card
