from __future__ import annotations

"""Agency W — test radar for Telegram Stories.

Feed reads and drafts never send. Only an explicit per-card submit may reply.
"""

import asyncio
import base64
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
import streamlit as st
from cryptography.fernet import Fernet, InvalidToken
from PIL import Image
import imageio_ffmpeg
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.functions.stories import GetAllStoriesRequest

from neonia_delegation_policy import delegation_proof, read_owner_policy
from neona_telegram_dialogs import initialize_dialog_after_story_reply
from workspace_persistence import persist_workspace_if_changed
from story_dismissals import dismissed_authors, retain_history, stored_dismissals
from partner_story_confirmation import ConfirmationProblem, check_state, check_workspace, recent_choices, verify

UTC = timezone.utc
DAILY_STORY_TARGET = 5
STORY_ANALYSIS_BATCH = 5
AUTHOR_COOLDOWN_DAYS = 30
MAX_RECOMMENDATIONS = 5


class TelegramStoriesError(RuntimeError):
    pass


def _secret(name: str, default: str = "") -> str:
    try:
        value = st.secrets.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    except Exception:
        pass
    return str(os.getenv(name, default) or default).strip()


def _supabase_config() -> tuple[str, str]:
    url = _secret("SUPABASE_URL").rstrip("/")
    key = _secret("SUPABASE_SECRET_KEY") or _secret("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        raise TelegramStoriesError("Не найдены настройки Supabase")
    return url, key


def _load_session(owner_id: int) -> str:
    url, key = _supabase_config()
    response = requests.get(
        f"{url}/rest/v1/telegram_sessions",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
        params={
            "telegram_id": f"eq.{int(owner_id)}",
            "select": "telegram_id,encrypted_session",
            "limit": 1,
        },
        timeout=30,
    )
    response.raise_for_status()
    rows = response.json() if response.text.strip() else []
    if not rows:
        raise TelegramStoriesError("Telegram ещё не подключён к этому кабинету")

    encrypted = str(rows[0].get("encrypted_session") or "")
    if not encrypted:
        raise TelegramStoriesError("Telegram-сессия пуста")

    key_text = _secret("FERNET_KEY")
    if not key_text:
        raise TelegramStoriesError("Не найдена настройка FERNET_KEY")
    try:
        return Fernet(key_text.encode("utf-8")).decrypt(encrypted.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise TelegramStoriesError("Не удалось расшифровать Telegram-сессию") from exc


def _api_credentials() -> tuple[int, str]:
    api_id = _secret("TELEGRAM_API_ID")
    api_hash = _secret("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise TelegramStoriesError("Не найдены TELEGRAM_API_ID / TELEGRAM_API_HASH")
    return int(api_id), api_hash


def _peer_user_id(peer: Any) -> int | None:
    # Current Telegram layers use PeerUser(user_id=...). We deliberately keep
    # this duck-typed so the code is tolerant to minor Telethon schema changes.
    value = getattr(peer, "user_id", None)
    try:
        uid = int(value)
    except (TypeError, ValueError):
        return None
    return uid if uid > 0 else None


def _story_date(story: Any) -> datetime | None:
    value = getattr(story, "date", None)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    return None


def _story_expire_date(story: Any) -> datetime | None:
    value = getattr(story, "expire_date", None)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    return None


def _user_name(user: Any) -> str:
    parts = [
        str(getattr(user, "first_name", "") or "").strip(),
        str(getattr(user, "last_name", "") or "").strip(),
    ]
    return " ".join(x for x in parts if x) or "Telegram-контакт"


def _compress_preview(raw: bytes) -> tuple[str, str] | tuple[None, None]:
    """Returns (base64, mime) for a small image preview."""
    if not raw:
        return None, None
    try:
        image = Image.open(io.BytesIO(raw))
        image = image.convert("RGB")
        image.thumbnail((768, 768))
        out = io.BytesIO()
        image.save(out, format="JPEG", quality=72, optimize=True)
        return base64.b64encode(out.getvalue()).decode("ascii"), "image/jpeg"
    except Exception:
        return None, None


def _transcribe_story_audio(audio_path: Path) -> str:
    """Low-cost best-effort speech transcription for a short Telegram Story."""
    api_key = _secret("OPENAI_API_KEY")
    if not api_key or not audio_path.exists() or audio_path.stat().st_size <= 0:
        return ""
    try:
        with audio_path.open("rb") as handle:
            response = requests.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": (audio_path.name, handle, "audio/mpeg")},
                data={
                    "model": _secret(
                        "TELEGRAM_STORIES_TRANSCRIBE_MODEL",
                        "gpt-4o-mini-transcribe",
                    )
                    or "gpt-4o-mini-transcribe"
                },
                timeout=120,
            )
        if not response.ok:
            return ""
        data = response.json() if response.text.strip() else {}
        return re.sub(r"\\s+", " ", str(data.get("text") or "")).strip()[:4000]
    except Exception:
        return ""


def _extract_story_video_context(raw_video: bytes, *, transcribe=None, max_audio_seconds=None) -> tuple[list[dict[str, str]], str]:
    """Extract several visual moments plus speech from a short Story video."""
    if not raw_video:
        return [], ""
    # Keep the radar bounded: Telegram Stories are short, but never let one
    # unexpectedly large file consume the web process.
    if len(raw_video) > 80 * 1024 * 1024:
        return [], ""

    frames: list[dict[str, str]] = []
    transcript = ""
    try:
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return [], ""

    with tempfile.TemporaryDirectory(prefix="neona_story_") as tmp:
        tmpdir = Path(tmp)
        video_path = tmpdir / "story.mp4"
        audio_path = tmpdir / "story_audio.mp3"
        video_path.write_bytes(raw_video)

        # Read only container metadata, then sample the whole duration.
        timestamps = (0, 2.5, 8.0, 24.0)
        try:
            probe = subprocess.run(
                [ffmpeg, "-nostdin", "-hide_banner", "-protocol_whitelist", "file",
                 "-format_whitelist", "mov,matroska,webm", "-i", str(video_path)],
                capture_output=True, timeout=4, check=False)
            match = re.search(rb"Duration: (\d+):(\d+):([\d.]+)", probe.stderr)
            if match:
                h, m, s = map(float, match.groups())
                duration = min(120, h * 3600 + m * 60 + s)
                if duration > 0:
                    timestamps = tuple(duration * f for f in (0, .32, .64, .93))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        for index, seconds in enumerate(timestamps, start=1):
            frame_path = tmpdir / f"frame_{index}.jpg"
            try:
                subprocess.run(
                    [
                        ffmpeg, "-y", "-loglevel", "error",
                        "-ss", str(seconds), "-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm", "-i", str(video_path),
                        "-frames:v", "1", "-vf", "scale='min(768,iw)':-2",
                        "-q:v", "4", str(frame_path),
                    ],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=20,
                )
                if frame_path.exists() and frame_path.stat().st_size > 500:
                    b64, mime = _compress_preview(frame_path.read_bytes())
                    if b64:
                        frames.append(
                            {"preview_b64": b64, "preview_mime": mime or "image/jpeg"}
                        )
            except Exception:
                continue

        try:
            subprocess.run(
                [
                    ffmpeg, "-y", "-loglevel", "error",
                    "-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm", "-i", str(video_path), "-vn",
                    *(["-t", str(max_audio_seconds)] if max_audio_seconds is not None else []),
                    "-ac", "1", "-ar", "16000", "-b:a", "48k",
                    str(audio_path),
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=40,
            )
            if audio_path.exists() and audio_path.stat().st_size:
                transcript = (transcribe or _transcribe_story_audio)(audio_path)
        except Exception:
            transcript = ""

    # Deduplicate identical frames (static Story/video).
    unique: list[dict[str, str]] = []
    seen: set[str] = set()
    for frame in frames:
        marker = str(frame.get("preview_b64") or "")
        if not marker or marker in seen:
            continue
        seen.add(marker)
        unique.append(frame)
    return unique[:4], transcript


async def _download_story_preview(
    client: TelegramClient,
    story: Any,
    *,
    transcribe=None,
    max_audio_seconds=None,
) -> tuple[str | None, str | None, str, list[dict[str, str]], str]:
    """Read Story media: photo, or several video frames plus speech."""
    media = getattr(story, "media", None)
    if media is None:
        return None, None, "без медиа", [], ""

    media_name = media.__class__.__name__.lower()
    is_photo = "photo" in media_name or getattr(media, "photo", None) is not None
    document = getattr(media, "document", None)
    is_document = "document" in media_name or document is not None
    mime_type = str(getattr(document, "mime_type", "") or "").casefold()
    is_video = is_document and (
        mime_type.startswith("video/")
        or any("video" in attr.__class__.__name__.lower()
               for attr in (getattr(document, "attributes", None) or []))
    )

    raw: bytes | None = None
    label = "медиа"
    frames: list[dict[str, str]] = []
    transcript = ""
    try:
        if is_photo:
            label = "фото"
            raw = await client.download_media(media, file=bytes)
        elif is_video:
            label = "видео"
            raw_video = await client.download_media(media, file=bytes)
            if raw_video:
                frames, transcript = _extract_story_video_context(
                    raw_video, transcribe=transcribe, max_audio_seconds=max_audio_seconds,
                )
                if frames:
                    raw = base64.b64decode(frames[0]["preview_b64"])
        elif is_document:
            label = "медиа"
            try:
                raw = await client.download_media(media, file=bytes, thumb=-1)
            except FloodWaitError:
                raise
            except Exception:
                raw = None
    except FloodWaitError:
        raise
    except Exception:
        raw = None

    preview_b64, mime = _compress_preview(raw) if raw else (None, None)
    if frames and not preview_b64:
        preview_b64 = frames[0]["preview_b64"]
        mime = frames[0]["preview_mime"]
    return preview_b64, mime, label, frames, transcript


def _story_rotation_key(owner_id: int) -> str:
    return f"telegram_story_rotation_history_{int(owner_id)}"


def _story_key(telegram_id: int, story_id: int) -> str:
    return f"{int(telegram_id)}:{int(story_id)}"


def _parse_iso_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _story_rotation_history(owner_id: int) -> list[dict[str, Any]]:
    history = st.session_state.get(_story_rotation_key(owner_id), [])
    return history if isinstance(history, list) else []


def _append_story_rotation_event(
    owner_id: int,
    item: dict[str, Any],
    action: str,
) -> None:
    try:
        contact_id = int(item.get("telegram_id") or 0)
        story_id = int(item.get("story_id") or 0)
    except (TypeError, ValueError):
        return
    if contact_id <= 0 or story_id <= 0:
        return

    history = _story_rotation_history(owner_id)
    action = str(action or "scanned").strip() or "scanned"

    already = any(
        isinstance(event, dict)
        and int(event.get("telegram_id") or 0) == contact_id
        and int(event.get("story_id") or 0) == story_id
        and str(event.get("action") or "") == action
        for event in history
    )
    if not already:
        history.append(
            {
                "telegram_id": contact_id,
                "story_id": story_id,
                "name": str(item.get("name") or "").strip(),
                "action": action,
                **({"draft_reply": str(item["reply"])[:3000]} if action == "shown" and item.get("reply") else {}),
                "at": datetime.now(UTC).isoformat(),
            }
        )
        st.session_state[_story_rotation_key(owner_id)] = retain_history(history)


def _dismiss_radar_story(owner_id: int, item: dict[str, Any]) -> None:
    history_key = _story_rotation_key(owner_id)
    previous = list(_story_rotation_history(owner_id))
    try:
        _append_story_rotation_event(owner_id, item, "dismissed")
        if not persist_workspace_if_changed(owner_id, force=True):
            raise TelegramStoriesError("Сохранение изменений в кабинете пока недоступно.")
    except Exception:
        st.session_state[history_key] = previous
        raise


def _persisted_story_cooldown_authors(owner_id: int) -> set[int]:
    """Cross-check Story authors against durable Agency dialog state.

    A Streamlit browser session may be lost; cooldown must survive reboot
    and another device. Called only when the owner explicitly runs the radar.
    """
    url, key = _supabase_config()
    try:
        response = requests.get(
            f"{url}/rest/v1/agency_dialog_states",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            params={
                "owner_telegram_id": f"eq.{int(owner_id)}",
                "select": "contact_telegram_id,context",
                "limit": 5000,
            },
            timeout=20,
        )
        response.raise_for_status()
        rows = response.json() if response.text.strip() else []
    except (requests.RequestException, ValueError) as exc:
        print(
            "[StoryRotation] persistent cooldown lookup failed: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
        return set()

    since = datetime.now(UTC) - timedelta(days=AUTHOR_COOLDOWN_DAYS)
    authors: set[int] = set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        context = row.get("context")
        if not isinstance(context, dict):
            continue
        if str(context.get("activated_by") or "") != "telegram_story_reply":
            continue
        try:
            contact_id = int(row.get("contact_telegram_id") or 0)
        except (TypeError, ValueError):
            continue
        touched_at = _parse_iso_datetime(context.get("story_reply_sent_at"))
        if contact_id > 0 and touched_at is not None and touched_at >= since:
            authors.add(contact_id)
    return authors


def _story_rotation_exclusions(owner_id: int) -> tuple[set[str], set[int]]:
    """Exact Story never repeats; shown/replied author gets a 30-day cooldown."""
    story_keys: set[str] = set()
    cooldown_authors: set[int] = set()
    cooldown_since = datetime.now(UTC) - timedelta(days=AUTHOR_COOLDOWN_DAYS)

    for event in _story_rotation_history(owner_id):
        if not isinstance(event, dict):
            continue
        try:
            contact_id = int(event.get("telegram_id") or 0)
            story_id = int(event.get("story_id") or 0)
        except (TypeError, ValueError):
            continue
        if contact_id <= 0 or story_id <= 0:
            continue
        story_keys.add(_story_key(contact_id, story_id))

        if str(event.get("action") or "") in {"shown", "replied"}:
            when = _parse_iso_datetime(event.get("at"))
            if when is not None and when.astimezone(UTC) >= cooldown_since:
                cooldown_authors.add(contact_id)

    # Старая история реальных ответов на Story тоже участвует в cooldown.
    sent_log = st.session_state.get(
        f"neona_first_message_sent_log_{int(owner_id)}",
        [],
    )
    if isinstance(sent_log, list):
        for event in sent_log:
            if not isinstance(event, dict):
                continue
            if str(event.get("kind") or "") != "story_reply":
                continue
            try:
                contact_id = int(event.get("telegram_id") or 0)
                story_id = int(event.get("story_id") or 0)
            except (TypeError, ValueError):
                continue
            if contact_id <= 0:
                continue
            if story_id > 0:
                story_keys.add(_story_key(contact_id, story_id))
            when = _parse_iso_datetime(
                event.get("story_sent_at") or event.get("sent_at")
            )
            if when is None or when.astimezone(UTC) >= cooldown_since:
                cooldown_authors.add(contact_id)

    cooldown_authors.update(dismissed_authors(_story_rotation_history(owner_id)))
    cooldown_authors.update(stored_dismissals(owner_id))
    cooldown_authors.update(_persisted_story_cooldown_authors(owner_id))
    return story_keys, cooldown_authors


def _public_story_choice(stories, uid, excluded, include_media):
    """Prefer a usable public caption, then a public photo or short video."""
    from neona_story_quality import is_ad_only_caption
    fallback = None
    for story in stories:
        if (not getattr(story, "public", False) or not _story_expire_date(story)
                or not _story_date(story) or _story_key(uid, int(story.id)) in excluded):
            continue
        caption = str(getattr(story, "caption", "") or "").strip()
        if is_ad_only_caption(caption):
            continue
        if re.search(r"[^\W\d_]", re.sub(r"https?://\S+|[@#]\w+", "", caption)):
            return story, False
        media = getattr(story, "media", None)
        doc = getattr(media, "document", None)
        if include_media and fallback is None and (getattr(media, "photo", None) or (
                str(getattr(doc, "mime_type", "")).startswith("video/")
                and 0 < int(getattr(doc, "size", 0) or 0) <= 8 * 1024 * 1024)):
            fallback = story
    return fallback, fallback is not None


async def fetch_telegram_story_feed(
    owner_id: int,
    *,
    limit: int = STORY_ANALYSIS_BATCH,
    excluded_story_keys: set[str] | None = None,
    excluded_author_ids: set[int] | None = None,
    public_captions_only: bool = False,
    include_public_media: bool = False,
    max_pages: int = 100,
    start_state: str | None = None,
    dedicated_session: str | None = None,
    partner_card: bool = False,
    restore_pairs: set[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Берёт следующую партию НОВЫХ активных Stories из всей Telegram-ленты."""
    session_string = dedicated_session or _load_session(int(owner_id))
    api_id, api_hash = _api_credentials()
    client = TelegramClient(
        StringSession(session_string), api_id, api_hash,
        flood_sleep_threshold=0, receive_updates=False, request_retries=0,
        connection_retries=0, auto_reconnect=False,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise TelegramStoriesError("Telegram-сессия больше не авторизована")

        if partner_card and (await client.get_me()).id != owner_id:
            raise TelegramStoriesError("Проверьте аккаунт Telegram.")
        # Telegram возвращает Stories страницами. Первая версия радара
        # читала только начальную страницу (обычно около 10 авторов), поэтому
        # он снова и снова видел верхушку ленты. Теперь дочитываем все страницы
        # через state + next=True, пока has_more не исчезнет.
        pages = []
        result = await client(
            GetAllStoriesRequest(next=bool(start_state), hidden=False, state=start_state)
        )
        pages.append(result)

        seen_states = {start_state}
        pagination_guard = 0
        while bool(getattr(result, "has_more", False)):
            pagination_guard += 1
            if pagination_guard >= max_pages:
                break
            next_state = str(getattr(result, "state", "") or "").strip()
            if not next_state or next_state in seen_states:
                break
            seen_states.add(next_state)
            result = await client(
                GetAllStoriesRequest(
                    next=True,
                    hidden=False,
                    state=next_state,
                )
            )
            pages.append(result)

        users = {}
        peer_stories = []
        for page in pages:
            for user in (getattr(page, "users", None) or []):
                if getattr(user, "id", None) is None:
                    continue
                users[int(getattr(user, "id"))] = user
            peer_stories.extend(
                list(getattr(page, "peer_stories", None) or [])
            )

        excluded_story_keys = set(excluded_story_keys or set())
        excluded_author_ids = {
            int(value)
            for value in (excluded_author_ids or set())
            if str(value).isdigit()
        }

        feed: list[dict[str, Any]] = []
        now = datetime.now(UTC)
        active_people = 0
        active_authors = set()
        story_keys = set()
        duplicate_keys = set()
        excluded_authors = set()
        skipped_repeats = 0

        # Идём по ВСЕЙ ленте Telegram в её естественном порядке. Не останавливаемся
        # на верхних 10: верхние повторы пропускаются, пока не наберётся новая партия.
        for group in peer_stories:
            uid = _peer_user_id(getattr(group, "peer", None))
            if not uid:
                continue
            user = users.get(uid)
            if (
                user is None
                or bool(getattr(user, "bot", False))
                or bool(getattr(user, "deleted", False))
            ):
                continue

            active_stories = []
            for story in (getattr(group, "stories", None) or []):
                sid = getattr(story, "id", None)
                if sid is None:
                    continue
                if restore_pairs is not None and (uid, int(sid)) not in restore_pairs:
                    continue
                expire_at = _story_expire_date(story)
                if (
                    expire_at is not None
                    and expire_at.astimezone(UTC) <= now
                ):
                    continue
                active_stories.append(story)

            if not active_stories:
                continue

            active_people += 1
            active_authors.add(uid)
            if public_captions_only:
                for story in active_stories:
                    if getattr(story, "public", False) and _story_expire_date(story):
                        key = _story_key(uid, int(story.id))
                        if key in excluded_story_keys or key in story_keys:
                            duplicate_keys.add(key)
                        story_keys.add(key)
                if uid in excluded_author_ids:
                    excluded_authors.add(uid)
            active_stories.sort(
                key=lambda item: (
                    _story_date(item)
                    or datetime.min.replace(tzinfo=UTC)
                ),
                reverse=True,
            )

            media_only = False
            if public_captions_only:
                story, media_only = _public_story_choice(active_stories, uid, excluded_story_keys, include_public_media)
                if story is None:
                    continue
            else:
                story = active_stories[0]
            sid = int(getattr(story, "id"))
            key = _story_key(uid, sid)

            if uid in excluded_author_ids or key in excluded_story_keys:
                skipped_repeats += 1
                continue

            caption = str(
                getattr(story, "caption", "") or ""
            ).strip()
            observed_date = _story_date(story)
            if public_captions_only:
                if not getattr(story, "public", False) or (not caption and not media_only) or not observed_date:
                    continue
                preview_b64, preview_mime, media_kind, video_frames, audio_transcript = "", "", "", [], ""
            else:
                (
                    preview_b64, preview_mime, media_kind, video_frames, audio_transcript,
                ) = await _download_story_preview(
                    client, story, **({"transcribe": lambda path: ""} if restore_pairs is not None else {})
                )
            username = str(
                getattr(user, "username", "") or ""
            ).strip()
            story_url = (
                f"https://t.me/{username}/s/{sid}"
                if username
                else ""
            )

            feed.append(
                {
                    "telegram_id": uid,
                    "name": _user_name(user),
                    "first_name": str(
                        getattr(user, "first_name", "") or ""
                    ).strip(),
                    "username": username,
                    **({"_peer_hash": getattr(user, "access_hash", None)}
                       if partner_card and not getattr(user, "min", False) else {}),
                    "story_id": sid,
                    "story_url": story_url,
                    "caption": caption[:1500], "media_only": media_only,
                    "media_kind": media_kind,
                    "preview_b64": preview_b64,
                    "preview_mime": preview_mime,
                    "video_frames": video_frames,
                    "audio_transcript": audio_transcript,
                    "date": (
                        _story_date(story) or now
                    ).astimezone(UTC).isoformat(),
                    "expire_date": (
                        _story_expire_date(story).astimezone(UTC).isoformat()
                        if _story_expire_date(story)
                        else ""
                    ),
                    "contact": bool(
                        getattr(user, "contact", False)
                    ),
                    "mutual_contact": bool(
                        getattr(user, "mutual_contact", False)
                    ),
                }
            )
            if len(feed) >= max(1, int(limit)):
                break

        return {
            "stories": feed,
            "checked": len(feed),
            "available_people": len(active_authors) if public_captions_only else active_people,
            "pages": len(pages),
            "active_stories": len(story_keys),
            "excluded_authors": len(excluded_authors),
            "duplicate_stories": len(duplicate_keys),
            "pagination_stalled": bool(getattr(result, "has_more", False)) and (
                not getattr(result, "state", None) or result.state in seen_states
            ),
            "skipped_repeats": skipped_repeats,
            "next_state": (
                result.state if getattr(result, "has_more", False)
                and getattr(result, "state", None) not in seen_states else None
            ),
        }
    finally:
        await client.disconnect()


def _extract_response_text(data: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in data.get("output", []) if isinstance(data, dict) else []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []) or []:
            if isinstance(content, dict) and content.get("type") == "output_text":
                text = str(content.get("text") or "").strip()
                if text:
                    parts.append(text)
    return "\n".join(parts).strip()


class StoryDraftError(RuntimeError):
    """Only public, fixed messages may be used here."""


def _parse_json_array(text: str) -> list[dict[str, Any]]:
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.I)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    parsed = json.loads(cleaned)
    if not isinstance(parsed, list) or not all(isinstance(row, dict) for row in parsed):
        raise ValueError("invalid story recommendations")
    return parsed


PARTNER_STORY_MODEL = "gpt-5.4-mini"


def _partner_story_model():
    """Check availability without submitting content or generating a reply."""
    api_key = os.getenv("NEONA_OPENAI_API_KEY", "").strip()
    if not api_key:
        raise StoryDraftError("Подготовка комментариев Неоны не настроена.")
    configured = _secret("TELEGRAM_STORIES_OPENAI_MODEL", "")
    model = configured or PARTNER_STORY_MODEL
    try:
        response = requests.get(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=8, allow_redirects=False,
        )
        if response.status_code == 401:
            raise StoryDraftError("OpenAI отклонил авторизацию Неоны.")
        if response.status_code == 429:
            raise StoryDraftError("OpenAI временно ограничил запросы. Генерация не запускалась.")
        if response.status_code != 200:
            # Restricted projects can allow Responses without listing models.
            return model, False
        models = {row["id"] for row in response.json()["data"]}
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return model, False
    if model in models:
        return model, True
    # Only the pinned version of the same default model. Never change pricing
    # families, explicit model settings, credentials or billing projects.
    if not configured and "gpt-5.4-mini-2026-03-17" in models:
        return "gpt-5.4-mini-2026-03-17", True
    raise StoryDraftError("Модель комментариев отсутствует в списке доступных моделей OpenAI.")


def _draft_failure(exc):
    if isinstance(exc, StoryDraftError):
        return str(exc)
    if isinstance(exc, requests.HTTPError):
        from neona_story_drafts import _provider_reason
        return _provider_reason(exc)
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return "Время ожидания OpenAI истекло. Результат запроса неизвестен."
    if isinstance(exc, requests.RequestException):
        return "Связь с OpenAI прервалась. Результат запроса неизвестен."
    return "Неона не получила корректный список комментариев."


def _analyze_story_feed(stories: list[dict[str, Any]], *, model: str | None = None) -> list[dict[str, Any]]:
    if not stories:
        return []

    api_key = os.getenv("NEONA_OPENAI_API_KEY", "").strip()
    if not api_key:
        raise StoryDraftError("Подготовка комментариев Неоны не настроена.")

    if model is None:
        model, _ = _partner_story_model()
    manifest = []
    content: list[dict[str, Any]] = []
    for idx, item in enumerate(stories, start=1):
        manifest.append(
            {
                "story_index": idx,
                "name": item.get("name"),
                "first_name": item.get("first_name"),
                "caption": item.get("caption"),
                "media_kind": item.get("media_kind"),
                "has_visual_preview": bool(item.get("preview_b64")),
                "video_frame_count": len(item.get("video_frames") or []),
                "audio_transcript": str(item.get("audio_transcript") or "")[:4000],
                "contact": bool(item.get("contact")),
                "mutual_contact": bool(item.get("mutual_contact")),
            }
        )
        story_frames = list(item.get("video_frames") or [])
        if story_frames:
            content.append(
                {
                    "type": "input_text",
                    "text": (
                        f"Следующие кадры идут по времени из ВИДЕО Story story_index={idx}, "
                        f"автор: {item.get('name') or 'контакт'}. "
                        "Оцени общий сюжет по серии кадров, а не один случайный кадр."
                    ),
                }
            )
            for frame in story_frames[:4]:
                if not frame.get("preview_b64"):
                    continue
                content.append(
                    {
                        "type": "input_image",
                        "image_url": (
                            f"data:{frame.get('preview_mime') or 'image/jpeg'};"
                            f"base64,{frame['preview_b64']}"
                        ),
                        "detail": "low",
                    }
                )
        elif item.get("preview_b64"):
            content.append(
                {
                    "type": "input_text",
                    "text": f"Изображение ниже относится к story_index={idx}, автор: {item.get('name') or 'контакт'}.",
                }
            )
            content.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{item.get('preview_mime') or 'image/jpeg'};base64,{item['preview_b64']}",
                    "detail": "low",
                }
            )

    system_prompt = """
Ты — Неона, помощница по мягкому человеческому знакомству в Агентстве W.
Перед тобой до 5 свежих Telegram Stories НОВЫХ авторов, которых система уже выбрала.
Твоя задача — не отбирать людей, а подготовить по одному живому ответу для КАЖДОЙ
переданной Story. Верни один объект на каждый story_index. Ничего не выдумывай:
опирайся на подпись и реально видимый кадр. Если контекст минимальный, задай короткий
естественный вопрос только по тому, что действительно видно или написано.

Главный принцип:
СМЫСЛ STORY → ТОЧНОЕ НАБЛЮДЕНИЕ → КОРОТКАЯ СОБСТВЕННАЯ МЫСЛЬ → КРЮЧОК,
на который человеку естественно хочется ответить.

КРЮЧОК — это не манипуляция и не рекламная приманка. Это один конкретный
поворот мысли: лёгкое несогласие, любопытное наблюдение, неожиданный ракурс,
умный вопрос или короткая фраза, которая приглашает продолжить именно ТЕМУ Story.

Правила:
- сначала пойми, о чём Story НА САМОМ ДЕЛЕ: мысль, позиция, опыт, чувство, решение, ценность, событие;
- отделяй центральный смысл от случайных деталей кадра. Машина, дорога, кафе, одежда, фон и место сами по себе не являются темой разговора;
- если человек выражает позицию или убеждение, откликайся именно на эту позицию, а не на декорации вокруг неё;
- хороший ответ должен давать человеку естественный повод рассказать о себе, своём опыте или мнении;
- избегай пустого согласия. Вместо «полностью согласна» добавь одну собственную мысль, которая показывает понимание сути;
- крючок должен быть конкретным: «Интересно, что вы связываете дисциплину не с жёсткостью, а со свободой. У вас это всегда так работало?» сильнее, чем «Очень интересная мысль, расскажите подробнее»;
- если Story содержит спорную или сильную позицию, можно мягко обозначить другой ракурс — без спора и без желания доказать своё;
- если Story эмоциональная, сначала отзовись на эмоцию/смысл, а не переходи сразу к вопросу;
- открытый вопрос уместен, когда он продолжает смысл. Например: «Вы всегда придерживались такой позиции или пришли к ней с опытом?»;
- НЕ задавай формальные вопросы только ради вопроса: «Куда вы ехали?», «Где это?», «Что за машина?», если сама Story не про поездку, место или машину;
- не пиши дежурные фразы вроде «Спасибо, что поделились», «Классная сторис», «Приятно было увидеть» как самостоятельный ответ;
- для ВИДЕО используй ВСЮ доступную информацию: серию кадров по времени + расшифровку речи + подпись;
- один кадр видео не равен смыслу ролика: сначала собери общий сюжет из нескольких кадров и речи;
- если видео есть, НИКОГДА не называй Story «пустой», «без содержания» или «без медиа» только из-за отсутствия подписи;
- если технически не удалось получить ни кадры, ни речь, не выдумывай смысл и не пиши автору про «пустую Story» — лучше не выдавай рекомендацию для этой Story;
- опирайся только на реально видимые кадры, расшифрованную речь и подпись; ничего не выдумывай;
- не пропускай автора только потому, что Story короткая: найди самый простой естественный повод ответить;
- если информации мало, используй короткий вопрос по реально видимому или написанному, без догадок;
- ответ 1–2 коротких предложения, живой, конкретный, без лести и без канцелярита;
- вопрос не обязателен. Если без вопроса отклик звучит естественнее — не добавляй его;
- никакого Агентства W, ИИ, партнёрства, заработка, предложения, ссылки или рекламы;
- не делай вывод, что человеку нужны деньги, партнёры или бизнес, только потому что он публикует Story;
- не оценивай внешность, возраст, здоровье, достаток или другие чувствительные признаки.

Самопроверка перед выдачей каждого ответа:
1. Я отвечаю на смысл Story, а не цепляюсь за случайную деталь?
2. Этот текст мог бы сказать живой внимательный человек?
3. У автора есть естественный повод ответить?
4. В тексте есть конкретный крючок, а не универсальная фраза, которую можно поставить под любую Story?
Если формулировка не проходит проверку — перепиши её, а не пропускай автора.

Верни ТОЛЬКО JSON-массив. Для каждой переданной Story должен быть ровно один объект.
Если передано 5 Stories — верни 5 объектов:
[{"story_index":1,"reason":"какой смысл Story уловлен и почему ответ способен открыть разговор","reply":"готовый ответ"}]
""".strip()

    content.insert(
        0,
        {
            "type": "input_text",
            "text": "ДАННЫЕ STORIES:\n" + json.dumps(manifest, ensure_ascii=False, indent=2),
        },
    )

    response = requests.post(
        "https://api.openai.com/v1/responses",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "instructions": system_prompt,
            "input": [{"role": "user", "content": content}],
            "store": False,
        },
        timeout=180, allow_redirects=False,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("status", "completed") != "completed":
        raise ValueError("incomplete story response")
    parsed = _parse_json_array(_extract_response_text(payload))

    recommendations: list[dict[str, Any]] = []
    seen: set[int] = set()
    valid_rows = 0
    for item in parsed:
        if not isinstance(item.get("reply"), str):
            continue
        try:
            index = int(item.get("story_index"))
        except (TypeError, ValueError):
            continue
        if index < 1 or index > len(stories) or index in seen:
            continue
        valid_rows += 1
        reply = re.sub(r"\s+", " ", str(item.get("reply") or "")).strip()
        if not reply:
            continue
        source = stories[index - 1]
        source_has_grounding = bool(
            str(source.get("caption") or "").strip()
            or source.get("preview_b64")
            or source.get("video_frames")
            or str(source.get("audio_transcript") or "").strip()
        )
        if not source_has_grounding:
            continue
        # Hard guard against the exact class of embarrassing hallucination seen
        # when a video thumbnail failed to load.
        if re.search(
            r"(?i)(пуст(?:ая|ой)\\s+сторис|всё\\s+в\\s+порядке|что-то\\s+показать\\??)",
            reply,
        ):
            continue
        seen.add(index)
        recommendations.append(
            {
                **source,
                "story_index": index,
                "reason": str(item.get("reason") or "").strip(),
                "reply": reply[:700],
            }
        )
        if len(recommendations) >= MAX_RECOMMENDATIONS:
            break

    # Качество важнее количества: пропущенные моделью Stories НЕ добиваем
    # шаблонными комментариями. Если смыслового повода нет, Неона молчит.

    if parsed and not valid_rows:
        raise ValueError("invalid story indices")
    recommendations.sort(key=lambda item: int(item.get("story_index") or 0))
    return recommendations


def _run(coro):
    # Streamlit executes the page synchronously in Agency W, like the existing
    # Telegram helpers. Keep a tiny fallback for environments with a loop.
    try:
        return asyncio.run(coro)
    except RuntimeError as exc:
        if "asyncio.run() cannot be called" not in str(exc):
            raise
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()


async def _confirmed_story_reply_cursor(
    owner_id: int,
    contact_id: int,
    story_id: int,
    expected_text: str,
    story_date: datetime,
    username: str = "",
) -> tuple[int, str]:
    from neonia_pilot_daily import _find_telegram_wait, _save_telegram_wait
    _find_telegram_wait(owner_id, datetime.now(UTC))
    client = TelegramClient(
        StringSession(_load_session(owner_id)), *_api_credentials(), receive_updates=False,
        flood_sleep_threshold=0, request_retries=0, connection_retries=0, auto_reconnect=False,
    )
    try:
        await client.connect()
        return await verify(client, owner_id, contact_id, story_id, expected_text, story_date, username)
    except FloodWaitError as exc:
        _save_telegram_wait(owner_id, exc.seconds)
        print("[StoryConfirm] flood_source=manual_story_confirmation", flush=True)
        raise
    finally:
        await client.disconnect()


def _register_story_reply_for_neona(
    owner_id: int,
    item: dict[str, Any],
    *,
    receipt: dict[str, Any] | None = None,
    manual_text: str | None = None,
    partner_receipt: dict[str, Any] | None = None,
) -> None:
    """Подключает диалог только после подтверждения Telegram."""
    contact_id = int(item.get("telegram_id") or 0)
    if contact_id <= 0:
        raise TelegramStoriesError("Не найден Telegram ID автора Story")

    story_id = int(item.get("story_id") or 0)
    reply_key = f"telegram_story_reply_{int(owner_id)}_{contact_id}_{story_id}"
    draft_text = str(st.session_state.get(reply_key, item.get("reply") or ""))
    if receipt is None:
        story_date = _parse_iso_datetime(item.get("date"))
        if manual_text is not None:
            draft_text = manual_text
        if not draft_text.strip() or story_date is None:
            raise ConfirmationProblem("Для проверки нужен отправленный текст и дата Story.")
        from neona_telegram_dialogs import _dialog_state, load_config, register_confirmed_telegram_touch
        check_workspace(owner_id, contact_id, story_id)
        check_state(_dialog_state(load_config(), owner_id, contact_id), contact_id, story_id)
        if partner_receipt is not None:
            if (partner_receipt["recipient"], partner_receipt["story_id"]) != (contact_id, story_id):
                raise ConfirmationProblem("Квитанция относится к другой сторис.")
            story_reply_message_id = int(partner_receipt["message_id"])
            sent_at = partner_receipt["sent_at"]
        else:
            story_reply_message_id, sent_at = _run(
                _confirmed_story_reply_cursor(owner_id, contact_id, story_id, draft_text, story_date,
                                              str(item.get("username") or ""))
            )

        def protect(state):
            check_workspace(owner_id, contact_id, story_id)
            check_state(state, contact_id, story_id, story_reply_message_id)

        register_confirmed_telegram_touch(
            owner_id, contact_id, story_reply_message_id, sent_at,
            {"story_id": story_id, "story_reply_message_id": story_reply_message_id,
             "story_reply_text": draft_text.strip()[:3000], "story_reply_sent_at": sent_at,
             "recipient_name": str(item.get("name") or "Telegram-контакт"),
             "activated_by": "telegram_story_reply"},
            guard=protect,
        )
    else:
        if receipt["recipient"] != contact_id or receipt["story_id"] != story_id:
            raise TelegramStoriesError("Квитанция относится к другой Story.")
        from telegram_scout_worker import _decrypt_json
        draft_text = _decrypt_json(receipt["encrypted_text"])["text"]
        story_reply_message_id = int(receipt["message_id"])
        sent_at = receipt["sent_at"]
        # Telegram message IDs are increasing within a dialog. Starting at the
        # verified outgoing ID excludes every earlier incoming, including gaps
        # that were not visible in the history page.
        baseline_incoming_id = story_reply_message_id

        initialize_dialog_after_story_reply(
            int(owner_id),
            contact_id,
            baseline_incoming_id=baseline_incoming_id,
            sent_at=sent_at,
            story_id=story_id,
            recipient_name=str(item.get("name") or "Telegram-контакт"),
            story_reply_message_id=story_reply_message_id,
            story_reply_text=draft_text,
        )

    # Неона-worker берёт разрешённые диалоги из рабочего sent_log.
    # Для Story используем отдельный kind и story_sent_at. Поле sent_at оставляем
    # пустым намеренно: тёплые ответы на Stories НЕ должны уменьшать дневной лимит
    # первых холодных сообщений, который в текущем Streamlit считает sent_at.
    sent_log_key = f"neona_first_message_sent_log_{int(owner_id)}"
    sent_log = st.session_state.get(sent_log_key, [])
    if not isinstance(sent_log, list):
        sent_log = []

    already_registered = any(
        isinstance(event, dict)
        and str(event.get("kind") or "") == "story_reply"
        and int(event.get("telegram_id") or 0) == contact_id
        and int(event.get("story_id") or 0) == story_id
        for event in sent_log
    )
    if not already_registered:
        sent_log.append(
            {
                "telegram_id": contact_id,
                "recipient_name": str(item.get("name") or "Telegram-контакт"),
                "sent_at": "",
                "story_sent_at": sent_at,
                "message_id": story_reply_message_id,
                "kind": "story_reply",
                "story_id": story_id,
                "source": "telegram_story",
            }
        )
        st.session_state[sent_log_key] = sent_log

    _append_story_rotation_event(
        int(owner_id),
        item,
        "replied",
    )
    try:
        saved = persist_workspace_if_changed(int(owner_id), force=True)
    except Exception:
        if receipt is not None:
            raise
        saved = False
    if not saved and receipt is None:
        raise ConfirmationProblem("Подтверждение сохранено в диалоге. Журнал кабинета пока не обновился.")


def _confirm_manual_story(owner_id, item, text):
    from neonia_pilot_daily import TelegramSearchPaused, telegram_pause_notice
    try:
        _register_story_reply_for_neona(owner_id, item, manual_text=text)
    except ConfirmationProblem as exc:
        st.warning(str(exc) + " Эта проверка ничего не отправляет. Если уже ответили, не отправляйте повторно.")
    except (TelegramSearchPaused, FloodWaitError):
        st.warning((telegram_pause_notice(owner_id) or "Telegram приостановил проверку.")
                   + " Повторно отправлять ответ не нужно.")
    except Exception as exc:
        print(f"[StoryConfirm] status=unconfirmed error_type={type(exc).__name__}", flush=True)
        st.error("Проверку завершить не удалось. Повторно отправлять ответ не нужно.")
    else:
        print("[StoryConfirm] status=verified", flush=True)
        st.session_state[f"story_confirmation_notice_{owner_id}"] = True
        st.rerun()


def _render_manual_history(owner_id):
    from zoneinfo import ZoneInfo
    if st.session_state.pop(f"story_confirmation_notice_{owner_id}", False):
        st.success("Ответ подтверждён в Telegram. Неона учитывает только новые входящие после него.")
    choices = recent_choices(
        _story_rotation_history(owner_id),
        st.session_state.get(f"neona_first_message_sent_log_{owner_id}") or [], datetime.now(UTC),
    )
    if not choices:
        return
    with st.expander("Уже ответили в Telegram? Подтвердить за последние сутки"):
        st.caption("Выберите автора из недавних подборок. Проверка не отправляет сообщений.")
        by_pair = {(int(row["telegram_id"]), int(row["story_id"])): row for row in choices}

        def label(pair):
            item = by_pair[pair]
            stamp = _parse_iso_datetime(item["date"]).astimezone(ZoneInfo("Europe/Berlin"))
            return f"{item.get('name') or 'Telegram'} · показано {stamp:%d.%m %H:%M} · Story {item['story_id']}"

        index = st.selectbox("Автор и Story", list(by_pair), index=None,
                             placeholder="Выберите Story", format_func=label,
                             key=f"story_confirm_choice_{owner_id}")
        if index not in by_pair:
            return
        item = by_pair[index]
        key = f"manual_story_{owner_id}_{item['telegram_id']}_{item['story_id']}"
        text = st.text_area("Точный текст уже отправленного ответа", key=key, max_chars=3000)
        if st.button("Проверить отправленный ответ", key=key + "_check", disabled=not text.strip()):
            _confirm_manual_story(owner_id, item, text)


async def _hydrate_missing_story_reply_texts(
    owner_id: int,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Восстанавливает старые тексты Story-ответов прямо из Telegram."""
    missing = [
        item for item in items
        if not str(item.get("reply_text") or "").strip()
        and int(item.get("message_id") or 0) > 0
        and int(item.get("telegram_id") or 0) > 0
    ]
    if not missing:
        return items

    from neonia_pilot_daily import _find_telegram_wait, _save_telegram_wait
    _find_telegram_wait(owner_id, datetime.now(UTC))
    client = TelegramClient(StringSession(_load_session(owner_id)), *_api_credentials(),
                            receive_updates=False, flood_sleep_threshold=0, request_retries=0)
    try:
        await client.connect()
        if not await client.is_user_authorized() or (await client.get_me()).id != owner_id:
            return items
        for item in missing[:10]:
            try:
                entity = await client.get_entity(int(item["telegram_id"]))
                message = await client.get_messages(
                    entity,
                    ids=int(item["message_id"]),
                )
                if message is not None and bool(getattr(message, "out", False)):
                    item["reply_text"] = str(
                        getattr(message, "message", "") or ""
                    ).strip()
            except FloodWaitError:
                raise
            except Exception:
                continue
    except FloodWaitError as exc:
        _save_telegram_wait(owner_id, exc.seconds)
        print("[StoryConfirm] flood_source=reply_history", flush=True)
    finally:
        await client.disconnect()
    return items


def _recent_registered_story_replies(
    owner_id: int,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Постоянная история Story-ответов, независимая от Streamlit rerun."""
    url, key = _supabase_config()
    try:
        response = requests.get(
            f"{url}/rest/v1/agency_dialog_states",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            params={
                "owner_telegram_id": f"eq.{int(owner_id)}",
                "select": "contact_telegram_id,context,updated_at",
                "order": "updated_at.desc",
                "limit": 100,
            },
            timeout=20,
        )
        response.raise_for_status()
        rows = response.json() if response.text.strip() else []
    except Exception:
        return []

    items: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        context = row.get("context")
        if not isinstance(context, dict):
            continue
        if str(context.get("activated_by") or "") != "telegram_story_reply":
            continue
        try:
            contact_id = int(row.get("contact_telegram_id") or 0)
            story_id = int(context.get("story_id") or 0)
            message_id = int(context.get("story_reply_message_id") or 0)
        except (TypeError, ValueError):
            continue
        if contact_id <= 0:
            continue
        items.append(
            {
                "telegram_id": contact_id,
                "story_id": story_id,
                "message_id": message_id,
                "name": str(
                    context.get("recipient_name")
                    or context.get("contact_name")
                    or "Telegram-контакт"
                ),
                "reply_text": str(context.get("story_reply_text") or "").strip(),
                "sent_at": str(
                    context.get("story_reply_sent_at")
                    or row.get("updated_at")
                    or ""
                ),
            }
        )
        if len(items) >= max(1, int(limit)):
            break

    try:
        return _run(_hydrate_missing_story_reply_texts(owner_id, items))
    except Exception:
        return items


def _render_recent_story_reply_history(owner_id: int) -> None:
    items = _recent_registered_story_replies(owner_id, limit=8)
    if not items:
        return
    with st.expander(
        "🧠 Последние ответы на Stories — память Неоны",
        expanded=False,
    ):
        st.caption(
            "Эти ответы сохраняются после обновления страницы. "
            "Неона использует их как начало дальнейшего диалога."
        )
        for item in items:
            st.markdown(f"**{str(item.get('name') or 'Telegram-контакт')}**")
            reply_text = str(item.get("reply_text") or "").strip()
            if reply_text:
                st.write(reply_text)
            else:
                st.caption("Текст старого ответа не удалось восстановить.")
            sent_at = _parse_iso_datetime(item.get("sent_at"))
            if sent_at is not None:
                st.caption(sent_at.astimezone().strftime("%d.%m.%Y %H:%M"))
            st.divider()


def _delegation_story_recommendations(stories):
    from vk_scout import vk_excluded_profession

    recommendations = []
    for story in stories:
        date = _parse_iso_datetime(story.get("date"))
        if date is None:
            continue
        text = str(story.get("caption") or "")
        proof = delegation_proof([{
            "text": text, "timestamp": int(date.timestamp()), "url": story.get("story_url"),
        }], max_age=timedelta(hours=48))
        if not proof or vk_excluded_profession({}, text):
            continue
        recommendations.append({
            **story, "reason": "В публичной подписи автор подтверждает роль и рабочий процесс. "
            "Интерес к делегированию предстоит уточнить.",
            "reply": "", "delegation_evidence_url": proof["url"],
        })
    return recommendations


def prepare_telegram_stories_radar(
    owner_id: int,
    *,
    target: int = DAILY_STORY_TARGET,
) -> dict[str, Any]:
    """Идёт по ленте партиями, пока не найдёт 5 новых авторов для ответа."""
    owner_id = int(owner_id)
    target = max(1, min(10, int(target or DAILY_STORY_TARGET)))
    policy = read_owner_policy(owner_id)
    expanded = policy is not None
    from neonia_pilot_daily import _find_telegram_wait

    permanent_story_keys, cooldown_authors = (
        _story_rotation_exclusions(owner_id)
    )
    local_story_keys: set[str] = set()
    recommendations: list[dict[str, Any]] = []
    scanned_stories: list[dict[str, Any]] = []
    pending = []
    draft_error = ""
    model = None

    available_people = 0
    skipped_repeats = 0
    batches = 0

    while len(recommendations) < target:
        _find_telegram_wait(owner_id, datetime.now(UTC))
        excluded_keys = permanent_story_keys | local_story_keys
        feed = _run(
            fetch_telegram_story_feed(
                owner_id,
                limit=STORY_ANALYSIS_BATCH,
                excluded_story_keys=excluded_keys,
                excluded_author_ids=cooldown_authors, partner_card=True,
                **({"public_captions_only": True} if expanded else {}),
            )
        )
        batch = list(feed.get("stories") or [])
        available_people = max(
            available_people,
            int(feed.get("available_people") or 0),
        )
        skipped_repeats = max(
            skipped_repeats,
            int(feed.get("skipped_repeats") or 0),
        )

        if not batch:
            break

        fresh_batch = []
        for item in batch:
            try:
                author_id = int(item.get("telegram_id") or 0)
                story_id = int(item.get("story_id") or 0)
            except (TypeError, ValueError):
                continue
            if author_id <= 0 or story_id <= 0 or author_id in cooldown_authors:
                continue
            key = _story_key(author_id, story_id)
            if key in permanent_story_keys or key in local_story_keys:
                continue
            local_story_keys.add(key)
            fresh_batch.append(item)

        if not fresh_batch:
            break
        batch = fresh_batch
        batches += 1
        if expanded:
            batch_recommendations = _delegation_story_recommendations(batch)
        else:
            try:
                if model is None:
                    model, _ = _partner_story_model()
                cooldown_authors.update(stored_dismissals(owner_id))
                batch = [item for item in batch if int(item["telegram_id"]) not in cooldown_authors]
                if not batch:
                    continue
                batch_recommendations = _analyze_story_feed(batch, model=model)
            except (StoryDraftError, requests.RequestException, TimeoutError, ValueError, TypeError) as exc:
                draft_error = _draft_failure(exc)
                pending = batch
                break

        scanned_stories.extend(batch)
        for item in batch:
            _append_story_rotation_event(owner_id, item, "scanned")
        for item in batch_recommendations:
            if len(recommendations) >= target:
                break
            try:
                contact_id = int(item.get("telegram_id") or 0)
            except (TypeError, ValueError):
                continue
            if contact_id <= 0:
                continue
            if any(
                int(existing.get("telegram_id") or 0) == contact_id
                for existing in recommendations
            ):
                continue
            recommendations.append(item)
            cooldown_authors.add(contact_id)
            _append_story_rotation_event(
                owner_id,
                item,
                "shown",
            )

        # Если в Telegram осталось меньше полной партии, после неё новых людей
        # в текущей ленте уже нет.
        if len(batch) < STORY_ANALYSIS_BATCH:
            break

        # Страховка от бесконечного цикла при неожиданном ответе Telegram.
        if batches >= 100:
            break

    # Уникальные ключи для UI, независимо от номера внутренней партии.
    for index, item in enumerate(recommendations, start=1):
        item["story_index"] = index

    st.session_state[_story_rotation_key(owner_id)] = (
        retain_history(_story_rotation_history(owner_id))
    )
    persist_workspace_if_changed(owner_id, force=True)

    return {
        "stories": scanned_stories,
        "pending": pending,
        "draft_error": draft_error,
        "recommendations": recommendations,
        "checked": len(scanned_stories),
        "available_people": available_people,
        "skipped_repeats": skipped_repeats,
        "target": target,
        "complete": len(recommendations) >= target,
        "batches": batches,
        "delegation_core_version": policy["marketing_passport_version"] if expanded else None,
    }


def _restore_partner_cards(owner_id, state_key):
    from neonia_pilot_daily import _find_telegram_wait, _save_telegram_wait, morning_access, TelegramSearchPaused
    choices = recent_choices(
        _story_rotation_history(owner_id),
        st.session_state.get(f"neona_first_message_sent_log_{owner_id}") or [], datetime.now(UTC),
    )[:DAILY_STORY_TARGET]
    if not choices or not st.button("Вернуть последние сторис", key=f"restore_stories_{owner_id}",
                                    help="Загрузить ещё доступные сторис из истории за сутки без оплаты ИИ."):
        return
    pairs = {(row["telegram_id"], row["story_id"]): row for row in choices}
    try:
        if not morning_access(owner_id):
            st.warning("Для этого кабинета восстановление недоступно.")
            return
        _find_telegram_wait(owner_id, datetime.now(UTC))
        with st.spinner("Проверяю, какие из последних сторис ещё доступны…"):
            feed = _run(fetch_telegram_story_feed(owner_id, partner_card=True,
                restore_pairs=set(pairs), public_captions_only=read_owner_policy(owner_id) is not None))
    except TelegramSearchPaused as exc:
        st.warning(str(exc))
        return
    except FloodWaitError as exc:
        _save_telegram_wait(owner_id, exc.seconds)
        st.warning(f"Пауза Telegram на {exc.seconds} сек.")
        return
    except Exception:
        st.warning("Не удалось загрузить сторис. Проверьте подключение Telegram.")
        return
    cards = {}
    for item in feed["stories"]:
        pair = item["telegram_id"], item["story_id"]
        if pair in pairs:
            cards[pair] = dict(item, reply=pairs[pair].get("draft_reply", ""))
    if not cards:
        st.info("В ленте уже нет этих сторис. Можно найти новые.")
        return
    st.session_state[state_key] = {**feed, "restored": True,
        "recommendations": [cards[pair] for pair in pairs if pair in cards]}
    st.rerun()


def _offer_missing_drafts(owner_id, cards):
    def key(item):
        return f"telegram_story_reply_{owner_id}_{item['telegram_id']}_{item['story_id']}"
    missing = [item for item in cards if not st.session_state.get(key(item), item.get("reply", "")).strip()]
    if not missing:
        return
    st.caption("В старых подборках тексты не сохранялись. Вставьте свой ответ или закажите новый текст.")
    if read_owner_policy(owner_id) is not None or not st.button(
        "Подготовить недостающие комментарии (платно)", key=f"redraft_{owner_id}"):
        return
    try:
        excluded = stored_dismissals(owner_id)
        missing = [item for item in missing if int(item["telegram_id"]) not in excluded]
        if not missing:
            return
        drafts = _analyze_story_feed(missing)
        for draft in drafts:
            st.session_state[key(draft)] = draft["reply"]
            for row in _story_rotation_history(owner_id):
                if isinstance(row, dict) and row.get("action") == "shown" and key(row) == key(draft):
                    row["draft_reply"] = draft["reply"]
        if drafts:
            persist_workspace_if_changed(owner_id, force=True)
        st.info(f"Подготовлено текстов — {len(drafts)} из {len(missing)}. Остальные можно написать вручную.")
    except Exception:
        st.warning("Не удалось завершить подготовку или сохранение. Проверьте тексты в карточках.")


def _partner_card(owner_id, item, reply_key, stored):
    from zoneinfo import ZoneInfo
    from neona_story_delivery import DeliveryUncertain, reply_state, send_partner_reply
    from neonia_pilot_daily import TelegramSearchPaused
    row = reply_state(owner_id, item, stored or {})
    if row and row.get("status") == "Выполнено" and (row.get("result") or {}).get("message_id"):
        st.success("Telegram подтвердил отправку. Повтор отключён.")
        return
    if row:
        st.warning("В журнале есть попытка отправки. Проверьте в Telegram, был ли доставлен ответ.")
    expires = _parse_iso_datetime(item.get("expire_date"))
    if expires:
        stamp = expires.astimezone(ZoneInfo("Europe/Berlin"))
        st.caption(f"Сторис доступна до {stamp:%d.%m %H:%M} по Берлину, если автор её не удалит.")
    with st.form(reply_key + "_actions", enter_to_submit=False):
        text = st.text_area("Ответ на сторис", key=reply_key, height=120, max_chars=3000,
                            label_visibility="collapsed")
        send = st.form_submit_button("Отправить ответ на сторис", type="primary",
            disabled=stored is None or bool(row), use_container_width=True)
        st.caption("Если уже ответили в приложении Telegram, вставьте точный текст выше и нажмите только проверку.")
        verify_only = st.form_submit_button("Проверить уже отправленный ответ", use_container_width=True)
    if verify_only:
        _confirm_manual_story(owner_id, item, text)
        return
    if not send or stored is None or row:
        return
    try:
        with st.spinner("Проверяю сторис и отправляю один ответ…"):
            receipt = _run(send_partner_reply(owner_id, item, text, _load_session(owner_id), _api_credentials()))
    except (ConfirmationProblem, TelegramSearchPaused) as exc:
        st.warning(f"{exc} Новый ответ не отправлен.")
    except FloodWaitError as exc:
        st.warning(f"Telegram приостановил проверку на {exc.seconds} сек. Отправка не начиналась.")
    except DeliveryUncertain:
        st.warning("Отправка не подтверждена. Проверьте Telegram. Повтор из кабинета заблокирован.")
    except Exception as exc:
        print(f"[PartnerStory] preflight={type(exc).__name__}", flush=True)
        st.error("Проверка не завершена. Отправка не начиналась. Проверьте подключение Telegram.")
    else:
        st.session_state[f"telegram_story_registered_{owner_id}_{item['telegram_id']}_{item['story_id']}"] = True
        try:
            _register_story_reply_for_neona(owner_id, item, partner_receipt=receipt, manual_text=text.strip())
        except Exception:
            st.warning("Ответ отправлен. Подключение Неоны не подтверждено. Повторно не отправляйте.")
        else:
            st.rerun()


def render_telegram_stories_radar(owner_id: int) -> None:
    owner_id = int(owner_id)
    state_key = f"telegram_stories_radar_{owner_id}"
    result = st.session_state.get(state_key)

    from neonia_delegation_policy import PILOT_OWNER
    pilot_owner = owner_id == PILOT_OWNER
    st.markdown("### 🌿 Радар Stories Telegram")
    if pilot_owner:
        st.caption("Неония проверяет ленту в фоне. До 5 готовых одновременно; после освобождения места можно пополнить подборку, до 10 новых авторов за день. Отправку выбираете вы.")
    else:
        st.caption("Кнопка запускает поиск и подготовку ответов через OpenAI. Подготовка платная. Стоимость зависит от модели и объёма Stories.")
    if pilot_owner:
        with st.expander("Диагностика партнёрского радара"):
            if st.button("Проверить доступ к модели без генерации", key="partner_story_model_check"):
                try:
                    selected, verified = _partner_story_model()
                except StoryDraftError as exc:
                    st.warning(str(exc))
                else:
                    if selected in {PARTNER_STORY_MODEL, "gpt-5.4-mini-2026-03-17"}:
                        st.caption("Партнёрский радар использует GPT-5.4 mini.")
                    else:
                        st.caption("В настройках задана другая модель.")
                    if verified:
                        st.success("Модель партнёрского радара есть в списке OpenAI. Генерация не запускалась.")
                    else:
                        st.info("Список моделей недоступен. Генерация не запускалась.")
        from neona_story_drafts import StoryPreparationUnavailable, search_and_prepare_replies
        from neonia_pilot_daily import TelegramSearchPaused, _find_telegram_wait, load_story_reply_topics, telegram_pause_notice
        notice = telegram_pause_notice(owner_id)
        if notice:
            st.warning(f"{notice} Поиск и отправка комментариев из кабинета временно недоступны. Сохранённые тексты можно читать.")
            st.button("Обновить статус Telegram", key=f"telegram_stories_status_{owner_id}")

        if st.button(
            "Найти 5 Stories", key=f"telegram_stories_run_{owner_id}", disabled=bool(notice),
            type="primary", use_container_width=True,
        ):
            with st.spinner("Неония ищет актуальные Stories, Неона готовит комментарии…"):
                try:
                    st.info(search_and_prepare_replies(owner_id))
                except FloodWaitError as exc:
                    try:
                        _find_telegram_wait(owner_id, datetime.now(UTC))
                    except TelegramSearchPaused as pause:
                        st.warning(str(pause))
                    except requests.RequestException:
                        st.warning(f"Telegram ограничил чтение на {exc.seconds} сек. Проверить запись паузы не удалось.")
                    else:
                        st.warning(f"Telegram ограничил чтение на {exc.seconds} сек.")
                except (StoryPreparationUnavailable, TelegramStoriesError, TelegramSearchPaused) as exc:
                    st.warning(str(exc))
                except requests.HTTPError as exc:
                    code = exc.response.status_code if exc.response is not None else "неизвестен"
                    st.warning(f"Хранилище Stories отклонило запрос. Код HTTP {code}.")
                except (TimeoutError, requests.Timeout):
                    st.warning("Истекло время ожидания Telegram или хранилища Stories.")
                except Exception as exc:
                    st.warning(f"Операция Stories прервана. Тип ошибки: {type(exc).__name__}.")
        try:
            result = load_story_reply_topics(owner_id)
        except Exception as exc:
            st.error(f"Не удалось загрузить сохранённую подборку Stories. Тип ошибки: {type(exc).__name__}.")
            return
    else:
        st.info("Проверьте текст под каждой сторис и нажмите «Отправить ответ на сторис». "
                "Автор получит личный ответ в Telegram. Неона сможет продолжить диалог после его ответа.")
        _render_manual_history(owner_id)
        if not isinstance(result, dict) or not result.get("recommendations"):
            _restore_partner_cards(owner_id, state_key)
        cols = st.columns([2.2, 1])
        with cols[0]:
            if st.button(
                "🔎 Найти 5 новых Stories Telegram",
                key=f"telegram_stories_run_{owner_id}",
                type="primary",
                use_container_width=True,
            ):
                try:
                    with st.spinner("Неона проходит всю доступную ленту, пропускает повторы и собирает 5 новых авторов..."):
                        result = prepare_telegram_stories_radar(owner_id, target=5)
                    if result.get("draft_error"):
                        previous = st.session_state.get(state_key) or {}
                        result["previous"] = [
                            item for key in ("recommendations", "previous")
                            for item in previous.get(key) or []
                        ]
                    st.session_state[state_key] = result
                    st.rerun()
                except FloodWaitError as exc:
                    from neonia_pilot_daily import _save_telegram_wait
                    _save_telegram_wait(owner_id, exc.seconds)
                    print("[StoryConfirm] flood_source=partner_feed", flush=True)
                    st.warning(f"Telegram ограничил чтение на {exc.seconds} сек.")
                except Exception:
                    from neonia_pilot_daily import telegram_pause_notice
                    st.error(telegram_pause_notice(owner_id) or "Не удалось обновить подборку Stories. Автоматического повтора не будет.")

        with cols[1]:
            if isinstance(result, dict) and st.button(
                "🧹 Очистить",
                key=f"telegram_stories_clear_{owner_id}",
                use_container_width=True,
            ):
                st.session_state.pop(state_key, None)
                for key in list(st.session_state.keys()):
                    if str(key).startswith(f"telegram_story_reply_{owner_id}_"):
                        st.session_state.pop(key, None)
                st.rerun()

    if not isinstance(result, dict):
        if pilot_owner:
            st.info("Готовых комментариев пока нет.")
        return

    stories = list(result.get("stories") or [])
    dismissed = dismissed_authors(_story_rotation_history(owner_id))
    if not pilot_owner:
        try:
            dismissed.update(stored_dismissals(owner_id))
        except Exception:
            st.warning("Не удалось проверить исключённых авторов сторис. Обновите страницу.")
            return
    recommendations = [
        item for item in result.get("recommendations") or []
        if int(item["telegram_id"]) not in dismissed
    ]
    pending = []
    previous = []
    if pilot_owner:
        from neona_story_delivery import send_story_reply
        from neona_story_drafts import daily_story_comment_summary, present_story_selection
        try:
            recommendations = present_story_selection(owner_id, recommendations)
        except Exception as exc:
            st.error(f"Не удалось загрузить комментарии. Тип ошибки: {type(exc).__name__}.")
            return
        try:
            prepared_count, sent_count, unresolved = daily_story_comment_summary(
                owner_id, datetime.now(UTC), result.get("recommendations", []))
        except (requests.RequestException, RuntimeError, ValueError, TypeError, KeyError):
            st.caption("Дневной журнал комментариев временно недоступен.")
        else:
            st.caption(f"Сегодня подготовлено для уникальных авторов · {prepared_count}/10 · Отправлено · {sent_count}")
            if unresolved:
                st.caption(f"Старые черновики без подтверждённых авторов · {unresolved}. Новая платная подготовка приостановлена до сверки.")
        with_comments = sum(bool(item["draft"].get("reply")) for item in recommendations)
        st.caption(f"Stories в работе · {len(recommendations)}/{DAILY_STORY_TARGET} · "
                   f"С комментариями · {with_comments}")
        if with_comments < DAILY_STORY_TARGET:
            st.caption("«Найти 5 Stories» проверяет ленту. При исчерпанном бюджете платная подготовка приостановлена.")
        if not recommendations:
            st.info("Готовых комментариев пока нет.")
            return
    else:
        now = datetime.now(UTC)
        seen = set()

        def active(item):
            key = int(item["telegram_id"]), int(item["story_id"])
            expires = _parse_iso_datetime(item.get("expire_date"))
            if key in seen or key[0] in dismissed or expires is None or expires <= now:
                return False
            seen.add(key)
            return True

        recommendations = [item for item in recommendations if active(item)]
        if result.get("draft_error"):
            st.warning("Stories получены из Telegram. Подготовка ответов остановлена. "
                       + result["draft_error"] + " Автоматического повтора не будет.")
            previous = [item for item in result.get("previous", []) if active(item)]
            pending = [item for item in result.get("pending", []) if active(item)]
        with st.container(border=True):
            st.markdown("#### 📊 Статистика Stories")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Активных авторов", int(result.get("available_people") or 0))
            m2.metric("Повторов пропущено", int(result.get("skipped_repeats") or 0))
            m3.metric("Новых просмотрено", int(result.get("checked", len(stories))))
            m4.metric("В этой подборке", f"{len(recommendations)}/{int(result.get('target') or DAILY_STORY_TARGET)}")
        _render_recent_story_reply_history(owner_id)
        if not (recommendations or pending or previous):
            st.info("Пока нет актуальных Stories для ответа.")
            return

        if result.get("restored"):
            _offer_missing_drafts(owner_id, recommendations)
        if result.get("recommendations") and not recommendations:
            st.info("В этой подборке больше нет доступных сторис. Можно найти новые.")
        from neona_story_delivery import stored_replies
        try:
            stored = stored_replies(owner_id, recommendations + previous + pending)
        except Exception:
            stored = None
            st.warning("Не удалось проверить журнал отправки. Обновите страницу перед отправкой.")

    for item in recommendations + previous + pending:
        if previous and item is previous[0]:
            st.markdown("#### Из прошлой подборки")
        if pending and item is pending[0]:
            st.markdown("#### Stories без комментария Неоны")
            st.caption("Можно написать свой ответ. Эти Stories не засчитаны как готовые.")
        idx = int(item.get("story_index") or 0)
        name = str(item.get("name") or "Telegram-контакт")
        username = str(item.get("username") or "").strip()
        contact_id = int(item.get("telegram_id") or 0)
        story_id = int(item.get("story_id") or 0)
        reply_key = (
            f"telegram_story_reply_{owner_id}_{contact_id}_{story_id}"
        )

        draft = item["draft"] if pilot_owner else {}
        with st.container(border=True):
            heading, actions = st.columns([4, 1])
            heading.markdown(f"#### {name}")
            if contact_id > 0 and story_id > 0 and actions.button(
                "Удалить", key=f"{reply_key}_dismiss", help="Больше не показывать сторис этого автора в вашем кабинете.",
            ):
                try:
                    _dismiss_radar_story(owner_id, item)
                except (requests.RequestException, RuntimeError, ValueError):
                    st.error("Не удалось сохранить удаление. Story осталась в радаре.")
                else:
                    st.rerun()
            if username:
                st.caption(f"@{username}")
            if pilot_owner and item.get("audience_reason"):
                st.caption(item["audience_reason"])
            if item.get("preview_b64"):
                try:
                    st.image(base64.b64decode(item["preview_b64"]), width=360)
                except Exception:
                    pass
            caption = str(item.get("caption") or "").strip()
            description = draft.get("description") or caption
            if description:
                st.write(description)
            if not pilot_owner:
                reason = str(item.get("reason") or "").strip()
                if reason:
                    st.caption(f"Почему Неона выбрала эту Story: {reason}")

            story_url = str(item.get("story_url") or "").strip()
            if story_url:
                st.link_button("Открыть Story в Telegram", story_url, use_container_width=False)
            else:
                st.caption("У автора нет публичного username — откройте его Story в ленте Telegram.")

            if pilot_owner:
                with st.form(f"{reply_key}_send"):
                    reply = st.text_area("Комментарий Неоны", value=draft["reply"],
                        key=reply_key, height=110, max_chars=3000)
                    send = st.form_submit_button("Отправить комментарий", disabled=bool(notice))
                if send and not notice:
                    try:
                        receipt = _run(send_story_reply(
                            owner_id, item, reply, _load_session(owner_id), _api_credentials(),
                        ))
                    except TelegramSearchPaused as exc:
                        st.warning(f"{exc} Отправка не начиналась.")
                    except ValueError as exc:
                        st.warning(str(exc))
                    except FloodWaitError as exc:
                        st.warning(f"Telegram приостановил отправку на {exc.seconds} сек.")
                    except Exception:
                        st.error("Отправка не подтверждена. Повтор из кабинета отключён.")
                    else:
                        st.success("Ответ отправлен.")
                        if pilot_owner:
                            try:
                                _register_story_reply_for_neona(owner_id, item, receipt=receipt)
                            except Exception:
                                st.warning("Ответ отправлен. Подключение Неоны не подтверждено.")
                continue

            if item in pending or result.get("delegation_core_version") is not None:
                st.markdown("**Ваш ответ на Story:**")
            else:
                st.markdown("**Ответ Неоны:**")
            if reply_key not in st.session_state:
                st.session_state[reply_key] = str(item.get("reply") or "")
            registered_key = (
                f"telegram_story_registered_{owner_id}_{contact_id}_{story_id}"
            )

            # Если событие уже сохранено в рабочем sent_log, состояние переживает rerun.
            sent_log_key = f"neona_first_message_sent_log_{owner_id}"
            current_sent_log = st.session_state.get(sent_log_key, [])
            if isinstance(current_sent_log, list):
                registered_from_log = any(
                    isinstance(event, dict)
                    and str(event.get("kind") or "") == "story_reply"
                    and int(event.get("telegram_id") or 0) == contact_id
                    and int(event.get("story_id") or 0) == story_id
                    and int(event.get("message_id") or 0) > 0 and event.get("story_sent_at")
                    for event in current_sent_log
                )
                if registered_from_log:
                    st.session_state[registered_key] = True

            if st.session_state.get(registered_key):
                st.success("Telegram подтвердил ответ на эту сторис. Повторная отправка отключена.")
            else:
                _partner_card(owner_id, item, reply_key, stored)

    if not pilot_owner:
        st.caption("Неона продолжает общение после подтверждённого ответа на Story.")
