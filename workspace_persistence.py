import os
import hashlib
from copy import deepcopy
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
import streamlit as st


def _runtime_secret(name, default=""):
    value = os.getenv(name)
    if value not in (None, ""):
        return str(value).strip()
    try:
        value = st.secrets.get(name, default)
    except Exception:
        value = default
    return str(value if value is not None else default).strip()


def _require_runtime_secret(name):
    value = _runtime_secret(name)
    if not value:
        raise RuntimeError(f"Не найдена настройка {name} в Render Environment.")
    return value
from cryptography.fernet import Fernet, InvalidToken


def _get_cipher():
    key = _runtime_secret("FERNET_KEY")
    if not key:
        raise RuntimeError(
            "FERNET_KEY не найден в Streamlit Secrets."
        )
    return Fernet(str(key).encode("utf-8"))


def get_workspace_state_keys(telegram_id):
    telegram_id = str(telegram_id)
    return {
        "passport": (
            f"neonia_target_audience_passport_{telegram_id}"
        ),
        "contacts": (
            f"neonia_telegram_contacts_{telegram_id}"
        ),
        "contacts_search_done": (
            f"neonia_contacts_search_done_{telegram_id}"
        ),
        "chats": (
            f"neonia_telegram_chats_{telegram_id}"
        ),
        "chats_search_done": (
            f"neonia_chats_search_done_{telegram_id}"
        ),
        "selected_source_chat": (
            f"neonia_selected_source_chat_{telegram_id}"
        ),
        "daily_source_mode": (
            f"neonia_daily_source_mode_{telegram_id}"
        ),
        "chat_members": (
            f"neonia_chat_members_{telegram_id}"
        ),
        "chat_candidates": (
            f"neonia_chat_candidates_{telegram_id}"
        ),
        "chat_offsets": (
            f"neonia_chat_offsets_{telegram_id}"
        ),
        "candidates": (
            f"neonia_candidates_{telegram_id}"
        ),
        "selection_offset": (
            f"neonia_selection_offset_{telegram_id}"
        ),
        "selected_candidates": (
            f"neonia_selected_candidates_{telegram_id}"
        ),
        "processed_candidates": (
            f"neonia_processed_candidates_{telegram_id}"
        ),
        "source_progress": (
            f"neonia_source_progress_{telegram_id}"
        ),
        "story_rotation_history": (
            f"telegram_story_rotation_history_{telegram_id}"
        ),
        "owner_known_contacts": (
            f"neonia_owner_known_contacts_{telegram_id}"
        ),
        "neona_drafts": (
            f"neona_first_message_drafts_{telegram_id}"
        ),
        "sent_log": (
            f"neona_first_message_sent_log_{telegram_id}"
        ),
        "blocked_first_messages": (
            f"neona_first_message_blocked_{telegram_id}"
        ),
        "excluded_candidates": (
            f"neonia_excluded_candidates_{telegram_id}"
        ),
        "accessibility_talkback": (
            f"agency_accessibility_talkback_{telegram_id}"
        ),
    }


def collect_workspace_state(telegram_id):
    keys = get_workspace_state_keys(telegram_id)

    owner_contacts = st.session_state.get(
        keys["owner_known_contacts"],
        {},
    )
    drafts = st.session_state.get(
        keys["neona_drafts"],
        {},
    )
    sent_log = st.session_state.get(
        keys["sent_log"],
        [],
    )
    processed_candidates = st.session_state.get(
        keys["processed_candidates"],
        [],
    )
    if not isinstance(processed_candidates, list):
        processed_candidates = []
    source_progress = st.session_state.get(
        keys["source_progress"],
        {},
    )
    if not isinstance(source_progress, dict):
        source_progress = {}
    story_rotation_history = st.session_state.get(
        keys["story_rotation_history"],
        [],
    )
    if not isinstance(story_rotation_history, list):
        story_rotation_history = []
    blocked_first_messages = st.session_state.get(
        keys["blocked_first_messages"],
        [],
    )
    if not isinstance(blocked_first_messages, list):
        blocked_first_messages = []
    excluded_candidates = st.session_state.get(
        keys["excluded_candidates"],
        [],
    )
    if not isinstance(excluded_candidates, list):
        excluded_candidates = []

    return {
        "schema_version": 10,
        "passport": st.session_state.get(
            keys["passport"]
        ),
        "contacts": st.session_state.get(
            keys["contacts"],
            [],
        ),
        "contacts_search_done": bool(
            st.session_state.get(
                keys["contacts_search_done"],
                False,
            )
        ),
        "chats": st.session_state.get(
            keys["chats"],
            [],
        ),
        "chats_search_done": bool(
            st.session_state.get(
                keys["chats_search_done"],
                False,
            )
        ),
        "selected_source_chat": st.session_state.get(
            keys["selected_source_chat"]
        ),
        "daily_source_mode": str(
            st.session_state.get(
                keys["daily_source_mode"],
                "contacts",
            )
            or "contacts"
        ),
        "chat_members": st.session_state.get(
            keys["chat_members"],
            {},
        ),
        "chat_candidates": st.session_state.get(
            keys["chat_candidates"],
            {},
        ),
        "chat_offsets": st.session_state.get(
            keys["chat_offsets"],
            {},
        ),
        "candidates": st.session_state.get(
            keys["candidates"],
            [],
        ),
        "selection_offset": int(
            st.session_state.get(
                keys["selection_offset"],
                0,
            )
            or 0
        ),
        "selected_candidates": [
            int(contact_id)
            for contact_id in st.session_state.get(
                keys["selected_candidates"],
                [],
            )
        ],
        "processed_candidates": [
            int(contact_id)
            for contact_id in processed_candidates
            if str(contact_id).lstrip("-").isdigit()
        ],
        "source_progress": source_progress,
        "story_rotation_history": [
            item
            for item in story_rotation_history
            if isinstance(item, dict)
        ][-2000:],
        "owner_known_contacts": [
            contact
            for contact in owner_contacts.values()
        ],
        "neona_drafts": [
            {
                "telegram_id": int(contact_id),
                **draft,
            }
            for contact_id, draft in drafts.items()
        ],
        "sent_log": [
            event
            for event in sent_log
            if isinstance(event, dict)
        ],
        "blocked_first_messages": [
            item
            for item in blocked_first_messages
            if isinstance(item, dict)
        ],
        "excluded_candidates": [
            item
            for item in excluded_candidates
            if isinstance(item, dict)
        ][-5000:],
        "accessibility_talkback": bool(
            st.session_state.get(
                keys["accessibility_talkback"],
                False,
            )
        ),
    }


def _normalize_workspace_state(state):
    state = state if isinstance(state, dict) else {}

    contacts = (
        state.get("contacts")
        if isinstance(state.get("contacts"), list)
        else []
    )
    for contact in contacts:
        if isinstance(contact, dict):
            try:
                contact["telegram_id"] = int(
                    contact.get("telegram_id")
                )
            except (TypeError, ValueError):
                pass

    chats = (
        state.get("chats")
        if isinstance(state.get("chats"), list)
        else []
    )
    for chat in chats:
        if not isinstance(chat, dict):
            continue
        try:
            chat["chat_id"] = int(chat.get("chat_id"))
        except (TypeError, ValueError):
            pass
        for numeric_key in (
            "participants_count",
            "unread_count",
        ):
            try:
                chat[numeric_key] = int(
                    chat.get(numeric_key, 0) or 0
                )
            except (TypeError, ValueError):
                chat[numeric_key] = 0

    daily_source_mode = str(
        state.get("daily_source_mode") or "contacts"
    ).strip().lower()
    if daily_source_mode not in {"contacts", "chats"}:
        daily_source_mode = "contacts"

    selected_source_chat = state.get("selected_source_chat")
    try:
        selected_source_chat = (
            int(selected_source_chat)
            if selected_source_chat is not None
            else None
        )
    except (TypeError, ValueError):
        selected_source_chat = None

    chat_members_raw = state.get("chat_members", {})
    if not isinstance(chat_members_raw, dict):
        chat_members_raw = {}
    chat_members = {}
    for chat_id, members in chat_members_raw.items():
        if not isinstance(members, list):
            continue
        normalized_members = []
        for member in members:
            if not isinstance(member, dict):
                continue
            try:
                member["telegram_id"] = int(
                    member.get("telegram_id")
                )
            except (TypeError, ValueError):
                continue
            try:
                member["source_chat_id"] = int(
                    member.get("source_chat_id", chat_id)
                )
            except (TypeError, ValueError):
                pass
            access_hash = member.get("access_hash")
            if access_hash is not None:
                try:
                    member["access_hash"] = int(access_hash)
                except (TypeError, ValueError):
                    member["access_hash"] = None
            normalized_members.append(member)
        chat_members[str(chat_id)] = normalized_members

    chat_candidates_raw = state.get("chat_candidates", {})
    if not isinstance(chat_candidates_raw, dict):
        chat_candidates_raw = {}
    chat_candidates = {}
    for chat_id, items in chat_candidates_raw.items():
        if not isinstance(items, list):
            continue
        normalized_items = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                item["telegram_id"] = int(
                    item.get("telegram_id")
                )
            except (TypeError, ValueError):
                continue
            try:
                item["source_chat_id"] = int(
                    item.get("source_chat_id", chat_id)
                )
            except (TypeError, ValueError):
                pass
            normalized_items.append(item)
        chat_candidates[str(chat_id)] = normalized_items

    chat_offsets_raw = state.get("chat_offsets", {})
    if not isinstance(chat_offsets_raw, dict):
        chat_offsets_raw = {}
    chat_offsets = {}
    for chat_id, offset in chat_offsets_raw.items():
        try:
            chat_offsets[str(chat_id)] = max(0, int(offset or 0))
        except (TypeError, ValueError):
            chat_offsets[str(chat_id)] = 0

    candidates = (
        state.get("candidates")
        if isinstance(state.get("candidates"), list)
        else []
    )
    for candidate in candidates:
        if isinstance(candidate, dict):
            try:
                candidate["telegram_id"] = int(
                    candidate.get("telegram_id")
                )
            except (TypeError, ValueError):
                pass

    owner_raw = state.get(
        "owner_known_contacts",
        [],
    )
    if isinstance(owner_raw, dict):
        owner_raw = list(owner_raw.values())
    if not isinstance(owner_raw, list):
        owner_raw = []

    owner_contacts = {}
    for contact in owner_raw:
        if not isinstance(contact, dict):
            continue
        try:
            contact_id = int(contact.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        contact["telegram_id"] = contact_id
        owner_contacts[contact_id] = contact

    drafts_raw = state.get("neona_drafts", [])
    if isinstance(drafts_raw, dict):
        drafts_raw = [
            {
                "telegram_id": contact_id,
                **draft,
            }
            for contact_id, draft in drafts_raw.items()
            if isinstance(draft, dict)
        ]
    if not isinstance(drafts_raw, list):
        drafts_raw = []

    drafts = {}
    for draft in drafts_raw:
        if not isinstance(draft, dict):
            continue
        try:
            contact_id = int(draft.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        drafts[contact_id] = {
            key: value
            for key, value in draft.items()
            if key != "telegram_id"
        }

    selected_candidates = []
    for contact_id in state.get(
        "selected_candidates",
        [],
    ):
        try:
            selected_candidates.append(int(contact_id))
        except (TypeError, ValueError):
            continue

    processed_candidates = []
    for contact_id in state.get(
        "processed_candidates",
        [],
    ):
        try:
            contact_id = int(contact_id)
        except (TypeError, ValueError):
            continue
        if contact_id not in processed_candidates:
            processed_candidates.append(contact_id)

    source_progress = state.get("source_progress", {})
    if not isinstance(source_progress, dict):
        source_progress = {}

    story_rotation_raw = state.get("story_rotation_history", [])
    if not isinstance(story_rotation_raw, list):
        story_rotation_raw = []
    story_rotation_history = []
    for item in story_rotation_raw:
        if not isinstance(item, dict):
            continue
        try:
            story_owner_id = int(item.get("telegram_id") or 0)
            story_id = int(item.get("story_id") or 0)
        except (TypeError, ValueError):
            continue
        if story_owner_id <= 0 or story_id <= 0:
            continue
        story_rotation_history.append(
            {
                **item,
                "telegram_id": story_owner_id,
                "story_id": story_id,
            }
        )

    try:
        selection_offset = int(
            state.get("selection_offset", 0) or 0
        )
    except (TypeError, ValueError):
        selection_offset = 0

    sent_log_raw = state.get("sent_log", [])
    if not isinstance(sent_log_raw, list):
        sent_log_raw = []

    sent_log = []
    for event in sent_log_raw:
        if not isinstance(event, dict):
            continue
        try:
            event_contact_id = int(event.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        sent_log.append(
            {
                **event,
                "telegram_id": event_contact_id,
            }
        )

    blocked_raw = state.get("blocked_first_messages", [])
    if not isinstance(blocked_raw, list):
        blocked_raw = []
    blocked_first_messages = []
    for item in blocked_raw:
        if not isinstance(item, dict):
            continue
        try:
            contact_id = int(item.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        blocked_first_messages.append(
            {**item, "telegram_id": contact_id}
        )

    excluded_raw = state.get("excluded_candidates", [])
    if not isinstance(excluded_raw, list):
        excluded_raw = []
    excluded_candidates = []
    seen_excluded = set()
    for item in excluded_raw:
        if not isinstance(item, dict):
            continue
        try:
            contact_id = int(item.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        if contact_id in seen_excluded:
            continue
        seen_excluded.add(contact_id)
        excluded_candidates.append({**item, "telegram_id": contact_id})

    return {
        "passport": (
            state.get("passport")
            if isinstance(state.get("passport"), dict)
            else None
        ),
        "contacts": contacts,
        "contacts_search_done": bool(
            state.get("contacts_search_done", False)
        ),
        "chats": chats,
        "chats_search_done": bool(
            state.get("chats_search_done", False)
        ),
        "selected_source_chat": selected_source_chat,
        "daily_source_mode": daily_source_mode,
        "chat_members": chat_members,
        "chat_candidates": chat_candidates,
        "chat_offsets": chat_offsets,
        "candidates": candidates,
        "selection_offset": max(0, selection_offset),
        "selected_candidates": selected_candidates,
        "processed_candidates": processed_candidates,
        "source_progress": source_progress,
        "story_rotation_history": story_rotation_history[-2000:],
        "owner_known_contacts": owner_contacts,
        "neona_drafts": drafts,
        "sent_log": sent_log,
        "blocked_first_messages": blocked_first_messages,
        "excluded_candidates": excluded_candidates,
        "accessibility_talkback": bool(
            state.get("accessibility_talkback", False)
        ),
    }


def _state_digest(state):
    canonical = json.dumps(
        state,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()


def _encrypt_state(state):
    raw_state = json.dumps(
        state,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return _get_cipher().encrypt(
        raw_state
    ).decode("utf-8")


def _decrypt_state(encrypted_state):
    if not encrypted_state:
        return {}

    try:
        raw_state = _get_cipher().decrypt(
            encrypted_state.encode("utf-8")
        )
        return json.loads(raw_state.decode("utf-8"))
    except (
        InvalidToken,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ):
        return {}


QUEUE_FIELDS = (
    "daily_source_mode", "selected_source_chat", "source_progress",
    "chat_offsets", "selection_offset", "candidates", "processed_candidates",
)


def _merge_candidate_statuses(initial, local, remote):
    """Only reapply local status changes. Never resurrect removed cards."""
    if not all(isinstance(items, list) for items in (initial, local, remote)):
        return None
    def indexed(items):
        return {str(c["telegram_id"]): c for c in items if isinstance(c, dict) and c.get("telegram_id")}
    before, edited, live = map(indexed, (initial, local, remote))
    if any(len(index) != len(items) for index, items in zip((before, edited, live), (initial, local, remote))):
        return None
    if list(before) != list(edited):
        return None
    for uid, card in edited.items():
        old = before[uid]
        if old == card:
            continue
        if {k:v for k,v in old.items() if k != "status"} != {k:v for k,v in card.items() if k != "status"}:
            return None
        if uid not in live or "status" not in card or live[uid].get("status") not in (old.get("status"),card["status"]):
            return None
        live[uid] = {**live[uid], "status":card["status"]}
    return list(live.values())


def _merge_search_queue(state, baseline, durable):
    merged = dict(state)
    for field in QUEUE_FIELDS:
        local, initial, remote = state[field], baseline.get(field), durable[field]
        if local == initial:
            merged[field] = remote
        elif remote != initial and remote != local:
            if field == "candidates":
                updated = _merge_candidate_statuses(initial, local, remote)
                if updated is not None:
                    merged[field] = updated
                    continue
            raise RuntimeError("Очередь уже обновлена в другой вкладке. Обновите кабинет перед поиском.")
    remote_dismissals = [
        event for event in durable.get("story_rotation_history", [])
        if event.get("action") == "dismissed"
    ]
    if remote_dismissals:
        events = {}
        for event in [*merged.get("story_rotation_history", []), *remote_dismissals]:
            key = (event.get("telegram_id"), event.get("story_id"), event.get("action"))
            events.setdefault(key, event)
        merged["story_rotation_history"] = sorted(
            events.values(), key=lambda event: str(event.get("at") or ""),
        )[-2000:]
    return merged


def _save_to_supabase(telegram_id, state, baseline):
    url = f"{_require_runtime_secret('SUPABASE_URL')}/rest/v1/agency_workspace_states"
    key = _require_runtime_secret("SUPABASE_SECRET_KEY")
    headers = {"apikey": key, "Authorization": "Bearer " + key, "Content-Type": "application/json"}
    filters = {"telegram_id": f"eq.{int(telegram_id)}"}
    for _ in range(3):
        read = requests.get(url, headers=headers,
                            params={**filters, "select": "encrypted_state,updated_at", "limit": 1}, timeout=30)
        read.raise_for_status()
        rows = read.json()
        merged = state
        if rows:
            remote = _decrypt_state(rows[0]["encrypted_state"])
            if not remote or not rows[0].get("updated_at"):
                raise RuntimeError("Не удалось проверить сохранённую очередь Неонии.")
            merged = _merge_search_queue(state, baseline, _normalize_workspace_state(remote))
        payload = {"encrypted_state": _encrypt_state(merged),
                   "updated_at": datetime.now(ZoneInfo("UTC")).isoformat()}
        if rows:
            saved = requests.patch(
                url, headers={**headers, "Prefer": "return=representation"},
                params={**filters, "updated_at": f"eq.{rows[0]['updated_at']}", "select": "telegram_id"},
                json=payload, timeout=30,
            )
        else:
            saved = requests.post(
                url, headers={**headers, "Prefer": "resolution=ignore-duplicates,return=representation"},
                json={"telegram_id": int(telegram_id), **payload}, timeout=30,
            )
        saved.raise_for_status()
        if saved.json():
            return merged
    raise RuntimeError("Очередь изменилась во время сохранения. Обновите кабинет.")


def _load_from_supabase(telegram_id):
    response = requests.get(
        (
            f"{_require_runtime_secret("SUPABASE_URL")}"
            "/rest/v1/agency_workspace_states"
        ),
        headers={
            "apikey": _require_runtime_secret("SUPABASE_SECRET_KEY"),
            "Authorization": (
                "Bearer "
                f"{_require_runtime_secret("SUPABASE_SECRET_KEY")}"
            ),
        },
        params={
            "telegram_id": f"eq.{int(telegram_id)}",
            "select": "encrypted_state",
            "limit": 1,
        },
        timeout=30,
    )
    response.raise_for_status()
    rows = response.json()

    if not rows:
        return {}

    return _decrypt_state(
        rows[0].get("encrypted_state", "")
    )


def persist_neonia_source_preference(telegram_id, mode, selected_chat_id=None,
                                    selected_chat_title=""):
    """Atomically save and reread the owner's explicit choice, not just UI state.

    Unlike a generic workspace snapshot, this updates only the two source
    settings and their progress note against the latest encrypted snapshot.
    A stale tab cannot silently overwrite a newer selection on click.
    """
    owner_id = int(telegram_id)
    mode = str(mode or "").strip().lower()
    if mode not in {"contacts", "chats"}:
        raise ValueError("Неизвестный источник Неонии.")
    chat_id = None
    if mode == "chats":
        try:
            chat_id = int(selected_chat_id)
        except (TypeError, ValueError):
            raise ValueError("Сначала выберите Telegram-группу.")
        if chat_id <= 0:
            raise ValueError("Неверный ID группы.")

    base = str(_require_runtime_secret("SUPABASE_URL")).rstrip("/")
    key = str(_require_runtime_secret("SUPABASE_SECRET_KEY"))
    headers = {
        "apikey": key, "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    }
    url = base + "/rest/v1/agency_workspace_states"
    for attempt in range(3):
        response = requests.get(
            url, headers=headers,
            params={"telegram_id": f"eq.{owner_id}",
                    "select": "encrypted_state,updated_at", "limit": 1},
            timeout=30,
        )
        response.raise_for_status()
        rows = response.json()
        if not rows:
            raise RuntimeError("Рабочее пространство не найдено в базе.")
        old = rows[0]
        state = _decrypt_state(old.get("encrypted_state", ""))
        if not isinstance(state, dict) or not state:
            raise RuntimeError("Не удалось прочитать сохранённые настройки.")
        if mode == "chats":
            chats = state.get("chats") or []
            allowed = {
                int(chat.get("chat_id")) for chat in chats
                if isinstance(chat, dict)
                and str(chat.get("chat_id", "")).isdigit()
                and chat.get("type") in {"Группа", "Супергруппа", "Канал"}
            }
            if chat_id not in allowed:
                raise RuntimeError(
                    "Выбранная Telegram-группа отсутствует среди сохранённых. "
                    "Обновите список групп."
                )
        same_source = (
            str(state.get("daily_source_mode") or "contacts") == mode
            and (mode != "chats" or str(state.get("selected_source_chat")) == str(chat_id))
        )
        if not same_source:
            state["daily_source_mode"] = mode
            state["selected_source_chat"] = chat_id if mode == "chats" else None
            progress = state.get("source_progress")
            progress = dict(progress) if isinstance(progress, dict) else {}
            progress["preferred_source_mode"] = mode
            progress["source_mode"] = mode
            progress["preferred_chat_id"] = chat_id if mode == "chats" else None
            progress["preferred_chat_title"] = (
                str(selected_chat_title or "")[:160] if mode == "chats" else ""
            )
            progress["source_type"] = (
                "telegram_chat" if mode == "chats" else "telegram_contacts"
            )
            progress["source_name"] = (
                "Telegram-чат: " + str(selected_chat_title or "")[:160]
                if mode == "chats" else "Личные контакты Telegram"
            )
            progress["updated_at"] = datetime.now(
                ZoneInfo("Europe/Berlin")).isoformat()
            state["source_progress"] = progress
            old_timestamp = str(old.get("updated_at") or "")
            if not old_timestamp:
                raise RuntimeError("У сохранённых данных нет версии updated_at.")
            result = requests.patch(
                url, headers={**headers, "Prefer": "return=representation"},
                params={"telegram_id": f"eq.{owner_id}",
                        "updated_at": f"eq.{old_timestamp}",
                        "select": "telegram_id"},
                json={
                    "encrypted_state": _encrypt_state(state),
                    "updated_at": datetime.now(ZoneInfo("UTC")).isoformat(),
                },
                timeout=30,
            )
            result.raise_for_status()
            if not result.json():
                continue
            # Confirm an actual round-trip through Supabase.
            verified = _load_from_supabase(owner_id)
            if (str(verified.get("daily_source_mode") or "") != mode
                or (mode == "chats" and
                    str(verified.get("selected_source_chat") or "") != str(chat_id))):
                continue
            state = verified
        progress = state.get("source_progress") or {}
        keys = get_workspace_state_keys(owner_id)
        st.session_state[keys["daily_source_mode"]] = mode
        st.session_state[keys["selected_source_chat"]] = (
            chat_id if mode == "chats" else None
        )
        st.session_state[keys["source_progress"]] = progress
        baseline_key = f"agency_workspace_queue_baseline_{owner_id}"
        baseline = st.session_state.get(baseline_key, {})
        st.session_state[baseline_key] = {**baseline, **deepcopy({
            "daily_source_mode": mode, "selected_source_chat": chat_id, "source_progress": progress,
        })}
        st.session_state[f"agency_workspace_digest_{owner_id}"] = (
            _state_digest(collect_workspace_state(owner_id))
        )
        st.session_state[f"agency_workspace_last_saved_{owner_id}"] = (
            datetime.now(ZoneInfo("Europe/Berlin")).isoformat()
        )
        return True
    raise RuntimeError(
        "Источник не подтвердился в базе. Повторите сохранение."
    )


def hydrate_workspace_state_once(telegram_id):
    loaded_flag = (
        f"agency_workspace_loaded_{telegram_id}"
    )
    ready_flag = (
        f"agency_workspace_persistence_ready_{telegram_id}"
    )
    digest_key = (
        f"agency_workspace_digest_{telegram_id}"
    )

    if st.session_state.get(loaded_flag):
        return

    try:
        raw_state = _load_from_supabase(telegram_id)
        state = _normalize_workspace_state(raw_state)
        keys = get_workspace_state_keys(telegram_id)

        if state["passport"] is not None:
            st.session_state[
                keys["passport"]
            ] = state["passport"]

        st.session_state[
            keys["contacts"]
        ] = state["contacts"]
        st.session_state[
            keys["contacts_search_done"]
        ] = state["contacts_search_done"]
        st.session_state[
            keys["chats"]
        ] = state["chats"]
        st.session_state[
            keys["chats_search_done"]
        ] = state["chats_search_done"]
        st.session_state[
            keys["selected_source_chat"]
        ] = state["selected_source_chat"]
        st.session_state[
            keys["daily_source_mode"]
        ] = state["daily_source_mode"]
        st.session_state[
            keys["chat_members"]
        ] = state["chat_members"]
        st.session_state[
            keys["chat_candidates"]
        ] = state["chat_candidates"]
        st.session_state[
            keys["chat_offsets"]
        ] = state["chat_offsets"]
        st.session_state[
            keys["candidates"]
        ] = state["candidates"]
        st.session_state[
            keys["selection_offset"]
        ] = state["selection_offset"]
        st.session_state[
            keys["selected_candidates"]
        ] = state["selected_candidates"]
        st.session_state[
            keys["processed_candidates"]
        ] = state["processed_candidates"]
        st.session_state[
            keys["source_progress"]
        ] = state["source_progress"]
        st.session_state[
            keys["story_rotation_history"]
        ] = state["story_rotation_history"]
        st.session_state[
            keys["owner_known_contacts"]
        ] = state["owner_known_contacts"]
        st.session_state[
            keys["neona_drafts"]
        ] = state["neona_drafts"]
        st.session_state[
            keys["sent_log"]
        ] = state["sent_log"]
        st.session_state[
            keys["blocked_first_messages"]
        ] = state["blocked_first_messages"]
        st.session_state[
            keys["excluded_candidates"]
        ] = state["excluded_candidates"]
        st.session_state[
            keys["accessibility_talkback"]
        ] = state["accessibility_talkback"]

        current_state = collect_workspace_state(
            telegram_id
        )
        st.session_state[digest_key] = (
            _state_digest(current_state)
        )
        st.session_state[f"agency_workspace_queue_baseline_{telegram_id}"] = deepcopy(
            {field: current_state[field] for field in QUEUE_FIELDS}
        )
        st.session_state[ready_flag] = True
        st.session_state.pop(
            f"agency_workspace_load_error_{telegram_id}",
            None,
        )

    except Exception as exc:
        st.session_state[ready_flag] = False
        st.session_state[
            f"agency_workspace_load_error_{telegram_id}"
        ] = str(exc)

    finally:
        st.session_state[loaded_flag] = True


def persist_workspace_if_changed(
    telegram_id,
    force=False,
):
    ready_flag = (
        f"agency_workspace_persistence_ready_{telegram_id}"
    )
    digest_key = (
        f"agency_workspace_digest_{telegram_id}"
    )

    if not st.session_state.get(ready_flag, False):
        return False

    state = collect_workspace_state(telegram_id)
    digest = _state_digest(state)

    if (
        not force
        and st.session_state.get(digest_key) == digest
    ):
        return False

    baseline_key = f"agency_workspace_queue_baseline_{telegram_id}"
    baseline = st.session_state.get(baseline_key, {})
    saved = _save_to_supabase(telegram_id, state, baseline)
    keys = get_workspace_state_keys(telegram_id)
    for field in QUEUE_FIELDS:
        st.session_state[keys[field]] = saved[field]
    st.session_state[keys["story_rotation_history"]] = saved["story_rotation_history"]
    st.session_state[baseline_key] = deepcopy({field: saved[field] for field in QUEUE_FIELDS})
    st.session_state[digest_key] = _state_digest(saved)
    st.session_state[
        f"agency_workspace_last_saved_{telegram_id}"
    ] = datetime.now(
        ZoneInfo("Europe/Berlin")
    ).isoformat()

    return True
