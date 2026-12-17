from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import requests
from neonia_candidate_policy import BUSINESS_GATE_RULES, apply_business_gate
import neonia_chat_daily_worker
from neonia_network_proof import network_only
from neonia_delegation_policy import approved_for_owner
from neonia_daily_source import owner_source, CANDIDATE_POLICY_VERSION
from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.contacts import GetContactsRequest, GetStatusesRequest, SearchRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import (
    UserStatusEmpty,
    UserStatusLastMonth,
    UserStatusLastWeek,
    UserStatusOffline,
    UserStatusOnline,
    UserStatusRecently,
)


UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
DEFAULT_INTERVAL_SECONDS = 3600
DAILY_TARGET = 5
MIN_DAILY_AUDIENCE_FIT_SCORE = 50
RESERVE_TARGET = 50
OUTREACH_COOLDOWN_DAYS = 7


def _env(name: str, default: str = "") -> str:
    return str(os.getenv(name, default) or default).strip()


def _required_env(name: str) -> str:
    value = _env(name)
    if not value:
        raise RuntimeError(f"Не найдена настройка {name}")
    return value


def _supabase_url() -> str:
    return _required_env("SUPABASE_URL").rstrip("/")


def _supabase_key() -> str:
    return _required_env("SUPABASE_SECRET_KEY")


def _headers(prefer: str | None = None) -> dict[str, str]:
    key = _supabase_key()
    result = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    if prefer:
        result["Prefer"] = prefer
    return result


def _cipher() -> Fernet:
    return Fernet(_required_env("FERNET_KEY").encode("utf-8"))


def _decrypt_text(value: str) -> str:
    if not value:
        return ""
    try:
        return _cipher().decrypt(value.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        return ""


def _encrypt_json(value: dict[str, Any]) -> str:
    raw = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return _cipher().encrypt(raw).decode("utf-8")


def _decrypt_json(value: str) -> dict[str, Any]:
    raw = _decrypt_text(value)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _sb_get(table: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    response = requests.get(
        f"{_supabase_url()}/rest/v1/{table}",
        headers=_headers(),
        params=params,
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    return data if isinstance(data, list) else []


def _sb_post(table: str, payload: dict[str, Any], *, prefer: str = "return=representation") -> list[dict[str, Any]]:
    response = requests.post(
        f"{_supabase_url()}/rest/v1/{table}",
        headers=_headers(prefer),
        json=payload,
        timeout=30,
    )
    response.raise_for_status()
    if "return=representation" not in prefer:
        return []
    data = response.json()
    return data if isinstance(data, list) else []


def _sb_patch(
    table: str,
    filters: dict[str, Any],
    payload: dict[str, Any],
    *,
    prefer: str = "return=representation",
) -> list[dict[str, Any]]:
    response = requests.patch(
        f"{_supabase_url()}/rest/v1/{table}",
        headers=_headers(prefer),
        params=filters,
        json=payload,
        timeout=30,
    )
    response.raise_for_status()
    if "return=representation" not in prefer:
        return []
    data = response.json()
    return data if isinstance(data, list) else []


def _owner_sessions() -> list[dict[str, Any]]:
    return _sb_get(
        "telegram_sessions",
        {
            "select": "telegram_id,encrypted_session",
            "order": "telegram_id.asc",
            "limit": 1000,
        },
    )


def _workspace_row(owner_id: int) -> dict[str, Any] | None:
    rows = _sb_get(
        "agency_workspace_states",
        {
            "telegram_id": f"eq.{int(owner_id)}",
            "select": "telegram_id,encrypted_state,updated_at",
            "limit": 1,
        },
    )
    return rows[0] if rows else None


def _workspace_state(owner_id: int) -> tuple[dict[str, Any], str]:
    row = _workspace_row(owner_id)
    if not row:
        return {}, ""
    return (
        _decrypt_json(str(row.get("encrypted_state") or "")),
        str(row.get("updated_at") or ""),
    )


def _normalize_candidate_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        try:
            cid = int(item.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        result.append({**item, "telegram_id": cid})
    return result


def _merge_candidate_results(
    existing: list[dict[str, Any]],
    new_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    positions: dict[int, int] = {}

    for item in _normalize_candidate_list(existing):
        cid = int(item["telegram_id"])
        positions[cid] = len(merged)
        merged.append(item)

    for item in _normalize_candidate_list(new_results):
        cid = int(item["telegram_id"])
        if cid in positions:
            previous = merged[positions[cid]]
            # Сохраняем пользовательский статус/решение, но обновляем фактический контекст.
            preserved_status = previous.get("status")
            combined = {**previous, **item}
            if preserved_status:
                combined["status"] = preserved_status
            merged[positions[cid]] = combined
        else:
            positions[cid] = len(merged)
            merged.append(item)

    return merged


def _save_workspace_candidates(
    owner_id: int,
    contacts: list[dict[str, Any]],
    new_candidates: list[dict[str, Any]],
) -> bool:
    """Сохраняет только обновлённые контакты/кандидатов поверх самой свежей версии workspace."""
    for _attempt in range(3):
        row = _workspace_row(owner_id)
        if not row:
            return False

        current = _decrypt_json(str(row.get("encrypted_state") or ""))
        if not current:
            return False

        current["contacts"] = contacts
        current["contacts_search_done"] = True
        current["candidates"] = _merge_candidate_results(
            current.get("candidates", []),
            new_candidates,
        )
        current["schema_version"] = max(
            5,
            int(current.get("schema_version") or 5),
        )

        old_updated_at = str(row.get("updated_at") or "")
        now_iso = datetime.now(UTC).isoformat()
        filters: dict[str, Any] = {
            "telegram_id": f"eq.{int(owner_id)}",
        }
        if old_updated_at:
            filters["updated_at"] = f"eq.{old_updated_at}"

        changed = _sb_patch(
            "agency_workspace_states",
            filters,
            {
                "encrypted_state": _encrypt_json(current),
                "updated_at": now_iso,
            },
        )
        if changed:
            return True
        time.sleep(0.4)

    return False


def _save_candidate_results_only(
    owner_id: int,
    new_candidates: list[dict[str, Any]],
) -> bool:
    """Merge candidate cards into workspace without rewriting saved contacts."""
    if not new_candidates:
        return True
    for _attempt in range(3):
        row = _workspace_row(owner_id)
        if not row:
            return False
        current = _decrypt_json(str(row.get("encrypted_state") or ""))
        if not current:
            return False
        current["candidates"] = _merge_candidate_results(
            current.get("candidates", []),
            new_candidates,
        )
        current["schema_version"] = max(
            7,
            int(current.get("schema_version") or 7),
        )
        old_updated_at = str(row.get("updated_at") or "")
        filters: dict[str, Any] = {
            "telegram_id": f"eq.{int(owner_id)}",
        }
        if old_updated_at:
            filters["updated_at"] = f"eq.{old_updated_at}"
        changed = _sb_patch(
            "agency_workspace_states",
            filters,
            {
                "encrypted_state": _encrypt_json(current),
                "updated_at": datetime.now(UTC).isoformat(),
            },
        )
        if changed:
            return True
        time.sleep(0.4)
    return False


def _telegram_session_from_row(row: dict[str, Any]) -> str:
    return _decrypt_text(str(row.get("encrypted_session") or ""))


def _telegram_api_credentials() -> tuple[int, str]:
    return int(_required_env("TELEGRAM_API_ID")), _required_env("TELEGRAM_API_HASH")


def _activity_record(status: Any) -> dict[str, Any]:
    now_local = datetime.now(BERLIN)
    yesterday = now_local.date() - timedelta(days=1)
    result: dict[str, Any] = {
        "activity_eligible": False,
        "telegram_activity_label": "активность не подтверждена",
        "last_seen_at": "",
        "activity_precision": "unknown",
    }

    if isinstance(status, UserStatusOnline):
        result.update(
            {
                "activity_eligible": True,
                "telegram_activity_label": "сейчас онлайн",
                "last_seen_at": now_local.isoformat(),
                "activity_precision": "exact",
            }
        )
        return result

    if isinstance(status, UserStatusOffline):
        was_online = getattr(status, "was_online", None)
        if isinstance(was_online, (int, float)):
            was_online = datetime.fromtimestamp(was_online, tz=UTC)
        if isinstance(was_online, datetime):
            if was_online.tzinfo is None:
                was_online = was_online.replace(tzinfo=UTC)
            local_seen = was_online.astimezone(BERLIN)
            seen_date = local_seen.date()
            if seen_date == now_local.date():
                label = f"сегодня в {local_seen:%H:%M}"
            elif seen_date == yesterday:
                label = f"вчера в {local_seen:%H:%M}"
            else:
                label = f"{local_seen:%d.%m.%Y в %H:%M}"
            result.update(
                {
                    "activity_eligible": seen_date >= yesterday,
                    "telegram_activity_label": label,
                    "last_seen_at": local_seen.isoformat(),
                    "activity_precision": "exact",
                }
            )
        return result

    if isinstance(status, UserStatusRecently):
        result.update(
            {
                "telegram_activity_label": "был недавно — точное время скрыто",
                "activity_precision": "approx_recently",
            }
        )
        return result

    if isinstance(status, UserStatusLastWeek):
        result.update(
            {
                "telegram_activity_label": "был на прошлой неделе",
                "activity_precision": "approx_week",
            }
        )
        return result

    if isinstance(status, UserStatusLastMonth):
        result.update(
            {
                "telegram_activity_label": "был в прошлом месяце",
                "activity_precision": "approx_month",
            }
        )
        return result

    if isinstance(status, UserStatusEmpty) or status is None:
        return result
    return result


def _activity_tier(activity: dict[str, Any]) -> int | None:
    if activity.get("activity_eligible") is True:
        return 0

    precision = str(activity.get("activity_precision") or "").strip().lower()
    if precision == "approx_recently":
        return 1

    if precision == "exact":
        raw_seen = str(activity.get("last_seen_at") or "").strip()
        if raw_seen:
            try:
                seen_at = datetime.fromisoformat(raw_seen.replace("Z", "+00:00"))
                if seen_at.tzinfo is None:
                    seen_at = seen_at.replace(tzinfo=UTC)
                if datetime.now(UTC) - seen_at.astimezone(UTC) <= timedelta(days=7):
                    return 2
            except Exception:
                pass

    if precision == "approx_week":
        return 3
    return None


async def _fetch_contacts_and_statuses(session_string: str) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    api_id, api_hash = _telegram_api_credentials()
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return [], {}

        contacts_result = await client(GetContactsRequest(hash=0))
        contacts: list[dict[str, Any]] = []
        for user in contacts_result.users:
            if getattr(user, "deleted", False) or getattr(user, "bot", False):
                continue
            first_name = str(getattr(user, "first_name", "") or "").strip()
            last_name = str(getattr(user, "last_name", "") or "").strip()
            name = " ".join(part for part in (first_name, last_name) if part).strip()
            contacts.append(
                {
                    "telegram_id": int(user.id),
                    "name": name or "Без имени",
                    "first_name": first_name,
                    "username": str(getattr(user, "username", "") or "").strip(),
                    "phone": str(getattr(user, "phone", "") or "").strip(),
                }
            )

        statuses = await client(GetStatusesRequest())
        activity_by_id: dict[int, dict[str, Any]] = {}
        for item in statuses:
            try:
                cid = int(getattr(item, "user_id"))
            except (TypeError, ValueError):
                continue
            activity_by_id[cid] = _activity_record(getattr(item, "status", None))

        return contacts, activity_by_id
    finally:
        await client.disconnect()


async def _fetch_contexts(
    session_string: str,
    contacts_batch: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    api_id, api_hash = _telegram_api_credentials()
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    contexts: list[dict[str, Any]] = []
    try:
        if not await client.is_user_authorized():
            return []

        for contact in contacts_batch:
            context = {
                "telegram_id": int(contact["telegram_id"]),
                "name": str(contact.get("name") or "Без имени"),
                "first_name": str(contact.get("first_name") or ""),
                "username": str(contact.get("username") or ""),
                "about": "",
                "mutual_contact": False,
                "verified": False,
                "telegram_warning": False,
                "is_owner_contact": True,
                "recent_messages": [],
                "has_message_history": False,
                "message_history_count": 0,
                "activity_eligible": bool(contact.get("activity_eligible", False)),
                "telegram_activity_label": str(
                    contact.get("telegram_activity_label") or "активность не подтверждена"
                ),
                "last_seen_at": str(contact.get("last_seen_at") or ""),
                "activity_precision": str(contact.get("activity_precision") or "unknown"),
                "_stagirite_activity_tier": contact.get("_stagirite_activity_tier"),
            }
            try:
                entity = await client.get_entity(int(contact["telegram_id"]))
                context["mutual_contact"] = bool(getattr(entity, "mutual_contact", False))
                context["verified"] = bool(getattr(entity, "verified", False))
                context["telegram_warning"] = bool(
                    getattr(entity, "scam", False) or getattr(entity, "fake", False)
                )

                try:
                    full_user = await client(GetFullUserRequest(entity))
                    context["about"] = str(
                        getattr(full_user.full_user, "about", "") or ""
                    )[:700]
                except Exception:
                    pass

                try:
                    async for message in client.iter_messages(entity, limit=6):
                        context["has_message_history"] = True
                        context["message_history_count"] = int(context.get("message_history_count") or 0) + 1
                        message_text = str(getattr(message, "message", "") or "").strip()
                        context["recent_messages"].append(
                            {
                                "direction": "от владельца" if getattr(message, "out", False) else "от контакта",
                                "text": message_text[:500],
                                "date": message.date.isoformat() if getattr(message, "date", None) else "",
                            }
                        )
                except Exception:
                    pass
            except Exception:
                pass
            contexts.append(context)
        return contexts
    finally:
        await client.disconnect()


def _parse_message_time(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _latest_owner_outreach_at(source: dict[str, Any]) -> datetime | None:
    latest: datetime | None = None
    for item in source.get("recent_messages", []) if isinstance(source.get("recent_messages"), list) else []:
        if not isinstance(item, dict) or item.get("direction") != "от владельца":
            continue
        dt = _parse_message_time(item.get("date"))
        if dt is not None and (latest is None or dt > latest):
            latest = dt
    return latest


def _normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").lower().replace("ё", "е")).strip()


def _looks_like_explicit_refusal(value: Any) -> bool:
    text = _normalize_text(value)
    if not text:
        return False
    patterns = (
        r"\bнет[, ]+(?:мне )?не ?интерес",
        r"\bне ?интересно\b",
        r"\bнеинтересно\b",
        r"\bне хочу\b",
        r"\bне надо мне\b",
        r"\bне пишите\b",
        r"\bне пиши\b",
        r"\bне беспокойте\b",
        r"\bне беспокой\b",
        r"\bнет[, ]+спасибо\b",
        r"\bkein interesse\b",
        r"\bnicht interessiert\b",
        r"\bnot interested\b",
        r"\bno thanks\b",
        r"\bplease stop\b",
        r"\bstop messaging\b",
    )
    return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in patterns)


def _classify_workability(
    source: dict[str, Any],
    *,
    already_sent_ids: set[int],
    known_contact_ids: set[int],
    blocked_ids: set[int],
) -> dict[str, Any]:
    cid = int(source["telegram_id"])
    if cid in blocked_ids:
        return {
            "work_state": "blocked",
            "work_state_label": "Контакт отложен/заблокирован для первого сообщения",
            "selection_blocked": True,
            "block_reason": "архив первого сообщения",
        }

    recent = source.get("recent_messages", []) if isinstance(source.get("recent_messages"), list) else []
    inbound = [
        item for item in recent
        if isinstance(item, dict)
        and item.get("direction") == "от контакта"
        and str(item.get("text") or "").strip()
    ]
    outbound = [
        item for item in recent
        if isinstance(item, dict)
        and item.get("direction") == "от владельца"
        and str(item.get("text") or "").strip()
    ]

    latest_inbound = str(inbound[0].get("text") or "") if inbound else ""
    if _looks_like_explicit_refusal(latest_inbound):
        return {
            "work_state": "explicit_refusal",
            "work_state_label": "Явный отказ — не предлагать",
            "selection_blocked": True,
            "block_reason": "явный отказ",
        }

    # Для ежедневной холодной пятёрки допускаются только контакты без любой
    # прежней истории личной переписки. Знакомых/старые диалоги владелец может
    # открыть отдельно через сценарий «Найти знакомого».
    if bool(source.get("has_message_history")) or bool(recent):
        return {
            "work_state": "existing_history",
            "work_state_label": "Есть история переписки — не выдавать как новый холодный контакт",
            "selection_blocked": True,
            "block_reason": "есть прежняя история личной переписки",
        }

    if cid in already_sent_ids:
        return {
            "work_state": "already_contacted",
            "work_state_label": "Первое сообщение уже отправлено — ждём ответ",
            "selection_blocked": True,
            "block_reason": "первое сообщение уже отправлено",
        }

    last_outreach = _latest_owner_outreach_at(source)
    if last_outreach is not None:
        age = datetime.now(UTC) - last_outreach.astimezone(UTC)
        cooldown = timedelta(days=OUTREACH_COOLDOWN_DAYS)
        if timedelta(0) <= age < cooldown:
            remaining = cooldown - age
            remaining_days = max(1, int((remaining.total_seconds() + 86399) // 86400))
            return {
                "work_state": "cooldown",
                "work_state_label": f"Пауза после недавнего обращения — ещё {remaining_days} дн.",
                "selection_blocked": True,
                "block_reason": "слишком недавнее обращение",
                "last_owner_outreach_at": last_outreach.astimezone(BERLIN).isoformat(),
                "cooldown_until": (last_outreach.astimezone(UTC) + cooldown).isoformat(),
            }

    if inbound and outbound:
        return {
            "work_state": "dialogue_started",
            "work_state_label": "Диалог уже начат",
            "selection_blocked": True,
            "block_reason": "диалог уже начат",
        }

    if cid in known_contact_ids:
        return {
            "work_state": "warm_contact",
            "work_state_label": "Уже в тёплых контактах владельца",
            "selection_blocked": True,
            "block_reason": "уже в тёплых контактах",
        }

    if bool(source.get("telegram_warning")):
        return {
            "work_state": "telegram_warning",
            "work_state_label": "Профиль Telegram требует осторожности",
            "selection_blocked": True,
            "block_reason": "предупреждение Telegram",
        }

    return {
        "work_state": "available",
        "work_state_label": "Можно начинать новый разговор",
        "selection_blocked": False,
        "block_reason": "",
    }


def _split_analysis_value(contexts: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    informative: list[dict[str, Any]] = []
    empty: list[dict[str, Any]] = []
    for source in contexts:
        chunks: list[str] = []
        for key in ("about", "bio", "description", "context", "dialogue", "messages", "recent_messages", "public_info"):
            value = source.get(key)
            if isinstance(value, list):
                value = " ".join(str(item) for item in value if str(item).strip())
            if value is not None and str(value).strip():
                chunks.append(str(value).strip())
        if len(" ".join(chunks).strip()) >= 40:
            informative.append(source)
        else:
            empty.append(source)
    return informative, empty


def _build_no_data_candidate(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "telegram_id": int(source["telegram_id"]),
        "name": source.get("name") or "Без имени",
        "first_name": source.get("first_name") or "",
        "username": source.get("username") or "",
        "activity_eligible": bool(source.get("activity_eligible", False)),
        "telegram_activity_label": str(source.get("telegram_activity_label") or "активность не подтверждена"),
        "last_seen_at": str(source.get("last_seen_at") or ""),
        "activity_precision": str(source.get("activity_precision") or "unknown"),
        "work_state": str(source.get("work_state") or "available"),
        "work_state_label": str(source.get("work_state_label") or "Можно начинать новый разговор"),
        # Единая политика Неонии: без подтверждённого бизнес-сигнала
        # контакт не попадает в рекомендованную холодную пятёрку.
        "selection_blocked": True,
        "block_reason": "нет подтверждённой бизнес-релевантности",
        "network_business_signal": False,
        "ai_provider_or_expert": False,
        "automation_need_signal": False,
        "analysis_policy_version": CANDIDATE_POLICY_VERSION,
        "business_relevant": False,
        "business_evidence": [],
        "business_gate_reason": "Недостаточно данных для подтверждения бизнес-релевантности.",
        "last_owner_outreach_at": str(source.get("last_owner_outreach_at") or ""),
        "cooldown_until": str(source.get("cooldown_until") or ""),
        "potential_interest": "неясно",
        "actuality": "активен сейчас",
        "warmth": "неясно",
        "obstacles": ["недостаточно данных"],
        "short_portrait": "Данных о человеке пока недостаточно. Неония не видит признаков для уверенной оценки интереса.",
        "owner_hint": "Если вы знаете этого человека лично, решение о разговоре лучше принять на основании вашего знакомства.",
        "message_angle": "Начать с обычного человеческого обращения без предположений об интересах.",
        "project_name": "",
        "project_url": "",
        "project_evidence": "",
        "segment": "Недостаточно данных",
        "score": 0,
        "confidence": "данных недостаточно",
        "reasons": ["Недостаточно содержательных данных для ИИ-анализа"],
        "recommendation": "Решает владелец",
        "status": "Проанализирован без OpenAI",
        "analysis_cost_mode": "local_no_ai",
        "analyzed_at": datetime.now(BERLIN).isoformat(),
        "is_owner_contact": True,
    }


def _extract_response_text(data: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in data.get("output", []) if isinstance(data, dict) else []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []) or []:
            if isinstance(content, dict) and content.get("type") == "output_text":
                value = str(content.get("text") or "").strip()
                if value:
                    parts.append(value)
    return "\n".join(parts).strip()


def _ask_openai(system_prompt: str, user_message: str) -> str:
    api_key = _required_env("OPENAI_API_KEY")
    model = _env("TELEGRAM_SCOUT_OPENAI_MODEL", "gpt-5-mini") or "gpt-5-mini"
    response = requests.post(
        "https://api.openai.com/v1/responses",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "instructions": system_prompt,
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": user_message}],
                }
            ],
            "store": False,
        },
        timeout=180,
    )
    response.raise_for_status()
    result = response.json()
    usage = result.get("usage") or {}
    print(f"[Telegram Scout] API_USAGE agent=neonia channel=telegram model={model} "
          f"input_tokens={usage.get('input_tokens', 0)} "
          f"output_tokens={usage.get('output_tokens', 0)} "
          f"request_id={result.get('id', 'unknown')}", flush=True)
    if result.get("status") not in {None, "completed"}:
        raise RuntimeError("OpenAI не завершил оценку Telegram.")
    text = _extract_response_text(result)
    if not text:
        raise RuntimeError("OpenAI не вернул текст")
    return text


def _json_array_from_text(text: str) -> list[dict[str, Any]]:
    cleaned = str(text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start < 0 or end < start:
        return []
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError:
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


def _analyze_candidates(passport_analysis: Any, contexts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not contexts:
        return []

    system_prompt = f"""
Ты — Неония, аналитик людей Агентства W.
У тебя есть сохранённый портрет целевой аудитории проекта владельца и данные контактов Telegram.
Оценивай только по имеющимся данным, ничего не выдумывай и не решай за владельца.

{BUSINESS_GATE_RULES}

Для каждого контакта верни JSON-объект с полями:
telegram_id;
potential_interest — строго «высокий», «средний» или «низкий»;
actuality — «активен сейчас», «неясно» или «давно неактивен»;
warmth — «знакомый», «поверхностно знакомый» или «холодный»;
obstacles — 0–3 реальных препятствия;
short_portrait — 1–2 предложения;
owner_hint — короткая спокойная рекомендация;
message_angle — с какой человеческой стороны начать разговор;
project_name, project_url, project_evidence — только если явно есть в данных;
network_business_signal — true/false: есть ли подтверждение сетевого/партнёрского бизнеса;
ai_provider_or_expert — true/false: профессионально ли человек делает/продаёт/обучает ИИ или AI-автоматизации;
automation_need_signal — true/false: есть ли ручная рутина/нехватка времени/повторяющиеся задачи;
business_relevant — true/false;
business_evidence — 1–3 конкретных свидетельства из переданных данных;
business_gate_reason — короткая причина решения.

Важно: профессиональная деятельность в ИИ/нейросетях/AI-агентах/автоматизации — причина ИСКЛЮЧИТЬ человека из текущей ЦА. Приоритет — сетевой/партнёрский бизнес с командой, поиском людей и ручной рутиной. Обычное использование ChatGPT не считать профессией. Другой действующий проект отражай в obstacles; если данных мало, прямо говори об этом; не оценивай по имени, полу, возрасту, национальности или фотографии.
Верни ТОЛЬКО JSON-массив без Markdown.
""".strip()

    request = (
        "ПОРТРЕТ ЦЕЛЕВОЙ АУДИТОРИИ — ОРИЕНТИР:\n"
        + json.dumps(passport_analysis, ensure_ascii=False, default=str)
        + "\n\nКОНТАКТЫ:\n"
        + json.dumps(contexts, ensure_ascii=False, default=str)
    )
    raw = _json_array_from_text(_ask_openai(system_prompt, request))
    if not raw:
        raise RuntimeError("OpenAI не вернул записи оценки Telegram в формате JSON.")
    source_by_id = {int(item["telegram_id"]): item for item in contexts}
    normalized: list[dict[str, Any]] = []

    allowed_interest = {"высокий", "средний", "низкий"}
    allowed_actuality = {"активен сейчас", "неясно", "давно неактивен"}
    allowed_warmth = {"знакомый", "поверхностно знакомый", "холодный"}

    for item in raw:
        try:
            cid = int(item.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        source = source_by_id.get(cid)
        if not source:
            continue

        interest = str(item.get("potential_interest") or "средний").strip().lower()
        if interest not in allowed_interest:
            interest = "средний"
        actuality = str(item.get("actuality") or "неясно").strip().lower()
        if actuality not in allowed_actuality:
            actuality = "неясно"
        warmth = str(item.get("warmth") or "холодный").strip().lower()
        if warmth not in allowed_warmth:
            warmth = "холодный"
        obstacles = item.get("obstacles") or []
        if isinstance(obstacles, str):
            obstacles = [obstacles]
        if not isinstance(obstacles, list):
            obstacles = []
        obstacles = [str(value).strip()[:250] for value in obstacles[:3] if str(value).strip()]
        score = {"высокий": 75, "средний": 50, "низкий": 25}[interest]

        score, recommendation, business_evidence, business_gate_reason = apply_business_gate(
            item,
            score,
            pass_recommendation="Решает владелец",
            reject_recommendation=None,
        )
        business_relevant = bool(item.get("business_relevant") is True and business_evidence)
        gate_blocked = not business_relevant
        if gate_blocked:
            # Даже высокий "потенциальный интерес" не может обойти бизнес-фильтр.
            interest = "низкий"

        normalized.append(
            {
                "telegram_id": cid,
                "name": source.get("name") or "Без имени",
                "first_name": source.get("first_name") or "",
                "username": source.get("username") or "",
                "activity_eligible": bool(source.get("activity_eligible", False)),
                "telegram_activity_label": str(source.get("telegram_activity_label") or "активность не подтверждена"),
                "last_seen_at": str(source.get("last_seen_at") or ""),
                "activity_precision": str(source.get("activity_precision") or "unknown"),
                "work_state": str(source.get("work_state") or "available"),
                "work_state_label": str(source.get("work_state_label") or "Можно начинать новый разговор"),
                "selection_blocked": bool(source.get("selection_blocked", False)) or gate_blocked,
                "block_reason": (
                    str(source.get("block_reason") or "")
                    if not gate_blocked
                    else (business_gate_reason or "нет подтверждённой бизнес-релевантности")
                ),
                "network_business_signal": bool(item.get("network_business_signal") is True),
                "ai_provider_or_expert": bool(item.get("ai_provider_or_expert") is True),
                "automation_need_signal": bool(item.get("automation_need_signal") is True),
                "analysis_policy_version": CANDIDATE_POLICY_VERSION,
                "business_relevant": business_relevant,
                "business_evidence": business_evidence,
                "business_gate_reason": business_gate_reason,
                "last_owner_outreach_at": str(source.get("last_owner_outreach_at") or ""),
                "cooldown_until": str(source.get("cooldown_until") or ""),
                "potential_interest": interest,
                "actuality": actuality,
                "warmth": warmth,
                "obstacles": obstacles,
                "short_portrait": str(item.get("short_portrait") or "Данных пока немного.").strip()[:700],
                "owner_hint": str(item.get("owner_hint") or "Решение о разговоре принимает владелец.").strip()[:500],
                "message_angle": str(item.get("message_angle") or "Спокойное человеческое знакомство").strip()[:500],
                "project_name": str(item.get("project_name") or "")[:180],
                "project_url": str(item.get("project_url") or "")[:900],
                "project_evidence": str(item.get("project_evidence") or "")[:500],
                "segment": interest.capitalize() + " потенциальный интерес",
                "score": score,
                "confidence": "аналитическая оценка",
                "reasons": [str(item.get("short_portrait") or "Данных пока немного.")[:300]],
                "recommendation": recommendation,
                "status": "Проанализирован",
                "analysis_cost_mode": "openai",
                "analyzed_at": datetime.now(BERLIN).isoformat(),
                "is_owner_contact": True,
            }
        )

    returned = {int(item["telegram_id"]) for item in normalized}
    for source in contexts:
        cid = int(source["telegram_id"])
        if cid not in returned:
            normalized.append(_build_no_data_candidate(source))
    return normalized


def _qualified_personal_candidate(item: dict[str, Any]) -> bool:
    """Quality gate for the daily personal-contact shortlist.

    The score is a conservative heuristic (0–100), NOT an empirical
    probability or a literal percentage of target-audience match.
    """
    if not isinstance(item, dict):
        return False
    if str(item.get("analysis_policy_version") or "") != CANDIDATE_POLICY_VERSION:
        return False
    if item.get("network_business_signal") is not True:
        return False
    if item.get("ai_provider_or_expert") is True:
        return False
    if item.get("business_relevant") is not True:
        return False
    evidence = item.get("business_evidence")
    if not isinstance(evidence, list) or not any(str(v).strip() for v in evidence):
        return False
    if item.get("work_state") != "available" or bool(item.get("selection_blocked")):
        return False
    if item.get("_stagirite_activity_tier") is None:
        return False
    try:
        return float(item.get("score")) >= MIN_DAILY_AUDIENCE_FIT_SCORE
    except (TypeError, ValueError):
        return False


def _candidate_priority(item: dict[str, Any]) -> tuple[Any, ...]:
    interest = str(item.get("potential_interest") or "неясно").strip().lower()
    obstacles_text = " ".join(str(value).lower() for value in (item.get("obstacles") or []))
    competing = any(
        token in obstacles_text
        for token in (
            "другой проект",
            "других сетев",
            "другие сетев",
            "сетевых",
            "заработных предлож",
            "активно продвигает",
            "конкурирующ",
        )
    )
    if competing:
        group = 4
    elif interest == "высокий":
        group = 0
    elif interest == "средний":
        group = 1
    elif item.get("analysis_cost_mode") == "local_no_ai" or interest == "неясно":
        group = 2
    else:
        group = 3

    warmth_rank = {
        "знакомый": 0,
        "поверхностно знакомый": 1,
        "холодный": 2,
        "неясно": 3,
    }.get(str(item.get("warmth") or "").strip().lower(), 3)
    tier = int(item.get("_stagirite_activity_tier") or 0)
    raw_seen = str(item.get("last_seen_at") or "").strip()
    try:
        seen_rank = -datetime.fromisoformat(raw_seen.replace("Z", "+00:00")).timestamp()
    except Exception:
        seen_rank = 0.0
    return (group, warmth_rank, tier, seen_rank, str(item.get("name") or "").lower())


def _ids_from_list(value: Any) -> set[int]:
    result: set[int] = set()
    if not isinstance(value, list):
        return result
    for item in value:
        try:
            if isinstance(item, dict):
                item = item.get("telegram_id")
            result.add(int(item))
        except (TypeError, ValueError):
            continue
    return result


def _known_contact_ids(state: dict[str, Any]) -> set[int]:
    raw = state.get("owner_known_contacts", [])
    if isinstance(raw, dict):
        values = list(raw.values())
    elif isinstance(raw, list):
        values = raw
    else:
        values = []
    return _ids_from_list(values)


def _sent_ids(state: dict[str, Any]) -> set[int]:
    return _ids_from_list(state.get("sent_log", []))


def _blocked_ids(state: dict[str, Any]) -> set[int]:
    blocked = _ids_from_list(state.get("blocked_first_messages", []))
    blocked.update(_ids_from_list(state.get("excluded_candidates", [])))
    return blocked


def _load_tasks(owner_id: int) -> list[dict[str, Any]]:
    return _sb_get(
        "agency_stagirite_tasks",
        {
            "owner_telegram_id": f"eq.{int(owner_id)}",
            "select": "*",
            "order": "created_at.desc",
            "limit": 100,
        },
    )


def _shown_candidate_ids(tasks: list[dict[str, Any]], *, exclude_day: str = "") -> set[int]:
    shown: set[int] = set()
    for task in tasks:
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        for container_name in ("daily_candidate_feed", "weekly_goal"):
            container = result.get(container_name)
            if not isinstance(container, dict):
                continue
            batches = container.get("daily_batches")
            if not isinstance(batches, dict):
                continue
            for day_key, info in batches.items():
                if exclude_day and str(day_key) == exclude_day:
                    continue
                if not isinstance(info, dict):
                    continue
                shown.update(_ids_from_list(info.get("candidate_ids", [])))
                shown.update(_ids_from_list(info.get("approved_ids", [])))
    return shown


def _active_weekly_task(tasks: list[dict[str, Any]], today) -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        goal = result.get("weekly_goal") if isinstance(result.get("weekly_goal"), dict) else None
        if not goal:
            continue
        try:
            start = datetime.fromisoformat(str(goal.get("period_start") or today.isoformat())).date()
            end = datetime.fromisoformat(str(goal.get("period_end") or today.isoformat())).date()
        except Exception:
            start, end = today, today + timedelta(days=6)

        assignment = str(task.get("assignment") or "")
        if start > today and not re.search(r"\b\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?\b|\b\d{4}-\d{2}-\d{2}\b", assignment):
            start = today
            end = today + timedelta(days=6)
            goal = {**goal, "period_start": start.isoformat(), "period_end": end.isoformat()}
            result = {**result, "weekly_goal": goal}
            task = {**task, "result": result}

        if today < start or today > end:
            continue
        desired = int(goal.get("desired") or 5)
        progress = result.get("progress_summary") if isinstance(result.get("progress_summary"), dict) else {}
        if int(progress.get("scheduled", 0) or 0) >= desired:
            continue
        candidates.append(task)

    candidates.sort(key=lambda item: str(item.get("created_at") or item.get("updated_at") or ""), reverse=True)
    return candidates[0] if candidates else None


def _daily_task(tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    for task in tasks:
        if str(task.get("task_kind") or "") == "daily_candidates":
            return task
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        if isinstance(result.get("daily_candidate_feed"), dict):
            return task
    return None


def _ensure_daily_task(owner_id: int, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    existing = _daily_task(tasks)
    if existing:
        return existing
    now = datetime.now(UTC).isoformat()
    rows = _sb_post(
        "agency_stagirite_tasks",
        {
            "owner_telegram_id": int(owner_id),
            "assignment": "Ежедневная рабочая пятёрка Стагирита",
            "task_kind": "daily_candidates",
            "status": "В работе",
            "plan": {
                "steps": [
                    "Использовать уже найденный пул контактов/кандидатов.",
                    "Подготовить рабочую пятёрку на новый день.",
                    "Передать выбранных владельцем людей Неоне.",
                ]
            },
            "result": {
                "daily_candidate_feed": {
                    "daily_target": DAILY_TARGET,
                    "reserve_target": RESERVE_TARGET,
                    "daily_batches": {},
                    "created_at": now,
                },
                "selected_candidate_ids": [],
            },
            "created_at": now,
            "updated_at": now,
        },
    )
    if rows:
        return rows[0]
    raise RuntimeError("Не удалось создать ежедневную задачу Стагирита")


def _current_batch_info(owner_id: int) -> dict[str, Any]:
    today = datetime.now(BERLIN).date()
    today_key = today.isoformat()
    tasks = _load_tasks(owner_id)
    task = _active_weekly_task(tasks, today) or _daily_task(tasks)
    if not task:
        return {"count": 0, "complete": False, "candidate_ids": [], "approved_ids": []}
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    container = result.get("weekly_goal") if isinstance(result.get("weekly_goal"), dict) else result.get("daily_candidate_feed")
    if not isinstance(container, dict):
        return {"count": 0, "complete": False, "candidate_ids": [], "approved_ids": []}
    batches = container.get("daily_batches") if isinstance(container.get("daily_batches"), dict) else {}
    info = batches.get(today_key) if isinstance(batches.get(today_key), dict) else {}
    ids = list(_ids_from_list(info.get("candidate_ids", [])))
    approved_ids = list(_ids_from_list(info.get("approved_ids", [])))
    return {
        "count": len(ids),
        "complete": len(ids) >= int(container.get("daily_target") or DAILY_TARGET),
        "candidate_ids": ids,
        "approved_ids": approved_ids,
    }


def _write_daily_batch(
    owner_id: int,
    ranked_ids: list[int],
    reserve_ids: list[int],
    *,
    replace_existing: bool = False,
    fallback_from_group_reason: str = "",
    revalidate_network: bool = False,
) -> dict[str, Any]:
    today = datetime.now(BERLIN).date()
    today_key = today.isoformat()
    tasks = _load_tasks(owner_id)
    task = _active_weekly_task(tasks, today)
    if not task:
        task = _ensure_daily_task(owner_id, tasks)

    task_id = str(task.get("id") or "")
    if not task_id:
        raise RuntimeError("У задачи Стагирита нет id")

    # Повторно читаем самую свежую задачу, чтобы не потерять approved_ids.
    fresh_rows = _sb_get(
        "agency_stagirite_tasks",
        {"id": f"eq.{task_id}", "select": "*", "limit": 1},
    )
    if fresh_rows:
        task = fresh_rows[0]

    result = dict(task.get("result")) if isinstance(task.get("result"), dict) else {}
    if isinstance(result.get("weekly_goal"), dict):
        container_key = "weekly_goal"
        container = dict(result["weekly_goal"])
    else:
        container_key = "daily_candidate_feed"
        container = dict(result.get("daily_candidate_feed") or {})

    daily_target = int(container.get("daily_target") or DAILY_TARGET)
    reserve_target = int(container.get("reserve_target") or RESERVE_TARGET)
    batches = dict(container.get("daily_batches")) if isinstance(container.get("daily_batches"), dict) else {}
    today_info = dict(batches.get(today_key)) if isinstance(batches.get(today_key), dict) else {}

    current_ids = list(_ids_from_list(today_info.get("candidate_ids", [])))
    approved_ids = list(_ids_from_list(today_info.get("approved_ids", [])))
    merged = [] if replace_existing else list(current_ids)
    # Уже утверждённые владельцем кандидаты не исчезают при фоновой перепроверке.
    if replace_existing:
        for cid in approved_ids:
            if revalidate_network and cid not in ranked_ids:
                continue
            if cid not in merged:
                merged.append(int(cid))
    for cid in ranked_ids:
        cid = int(cid)
        if cid not in merged:
            merged.append(cid)
        if len(merged) >= daily_target:
            break

    now_iso = datetime.now(UTC).isoformat()
    fallback_from_group_reason = str(fallback_from_group_reason or "").strip()
    source_name = (
        "telegram_contacts_fallback_after_group_empty"
        if fallback_from_group_reason
        else "telegram_scout_background"
    )
    today_info.update(
        {
            "candidate_ids": merged[:daily_target],
            "approved_ids": [cid for cid in approved_ids if cid in merged],
            "prepared_at": str(today_info.get("prepared_at") or now_iso),
            "last_topup_attempt_at": now_iso,
            "source": source_name,
            "source_signature": "contacts",
            "source_mode": "contacts",
            "fallback_from_group": bool(fallback_from_group_reason),
            "group_fallback_reason": fallback_from_group_reason,
            "complete": len(merged) >= daily_target,
        }
    )
    if len(merged) >= daily_target:
        today_info["completed_at"] = now_iso
    else:
        today_info.pop("completed_at", None)

    batches[today_key] = today_info
    container["daily_batches"] = batches
    container["last_daily_prepare_date"] = today_key
    unique_reserve: list[int] = []
    for cid in reserve_ids:
        cid = int(cid)
        if cid not in unique_reserve:
            unique_reserve.append(cid)
        if len(unique_reserve) >= reserve_target:
            break
    container["weekly_pool_ids"] = unique_reserve
    result[container_key] = container

    _sb_patch(
        "agency_stagirite_tasks",
        {"id": f"eq.{task_id}"},
        {
            "status": "В работе",
            "result": result,
            "updated_at": now_iso,
        },
        prefer="return=minimal",
    )
    return {
        "candidate_ids": merged[:daily_target],
        "complete": len(merged) >= daily_target,
        "task_id": task_id,
    }


async def _accessible_group_ids(
    session_string: str,
) -> set[int]:
    """Return group IDs actually visible to the authenticated Telegram session."""
    api_id, api_hash = _telegram_api_credentials()
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return set()
        result: set[int] = set()
        async for dialog in client.iter_dialogs(limit=500):
            if not bool(getattr(dialog, "is_group", False)):
                continue
            try:
                cid = int(getattr(dialog.entity, "id", 0) or 0)
            except (TypeError, ValueError):
                continue
            if cid > 0:
                result.add(cid)
        return result
    finally:
        await client.disconnect()


async def _accessible_group_catalog(
    session_string: str,
) -> list[dict[str, Any]]:
    """Return the owner's currently accessible Telegram groups as live scan sources."""
    api_id, api_hash = _telegram_api_credentials()
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return []
        rows: list[dict[str, Any]] = []
        async for dialog in client.iter_dialogs(limit=500):
            if not bool(getattr(dialog, "is_group", False)):
                continue
            try:
                cid = int(getattr(dialog.entity, "id", 0) or 0)
            except (TypeError, ValueError):
                continue
            if cid <= 0:
                continue
            title = str(
                getattr(dialog, "name", "")
                or getattr(dialog.entity, "title", "")
                or "Telegram-чат"
            ).strip()
            try:
                participants = int(
                    getattr(dialog.entity, "participants_count", 0) or 0
                )
            except (TypeError, ValueError):
                participants = 0
            rows.append(
                {
                    "chat_id": cid,
                    "title": title,
                    "type": "Супергруппа",
                    "participants_count": participants,
                    "_live_dialog": True,
                }
            )
        return rows
    finally:
        await client.disconnect()


async def _discover_public_business_groups(session_string, *, network_first=False, followup=False,
                                           defer_limit=False):
    api_id, api_hash = _telegram_api_credentials()
    client = TelegramClient(StringSession(session_string), api_id, api_hash, flood_sleep_threshold=0)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return []
        groups = {}
        queries = (("сетевой маркетинг", "млм чат", "бизнес партнёры") if network_first else
                   ("бизнес партнёры", "предприниматели деловые предложения", "представители бизнес"))
        if followup:
            queries = ("нетворкинг предприниматели", "бизнес знакомства", "чат предпринимателей")
        for query in queries:
            result = await client(SearchRequest(q=query, limit=12))
            for entity in result.chats:
                username = str(getattr(entity, "username", "") or "")
                if not username or not getattr(entity, "megagroup", False):
                    continue
                groups.setdefault(entity.id, {
                    "chat_id": entity.id, "title": entity.title,
                    "public_username": username, "type": "Супергруппа",
                    "participants_count": getattr(entity, "participants_count", 0),
                })
        choices = list(groups.values())
        if network_first and len(choices) > 8:
            start = (datetime.now(timezone.utc).toordinal() * 37) % len(choices)
            choices = choices[start:] + choices[:start]
        # The director filters the already discovered list before reading up to eight groups.
        return choices if defer_limit else choices[:8]
    finally:
        await client.disconnect()


def _topup_from_other_telegram_groups(
    owner_id: int,
    session_string: str,
    state: dict[str, Any],
    *,
    needed: int,
    excluded_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Добирает Telegram-кандидатов из других доступных групп владельца.

    Выбранная пользователем группа остаётся первым источником. Эта функция
    включается только если она и личные Telegram-контакты не собрали дневную
    пятёрку. Качество не снижается: используется тот же фильтр Неонии
    (активность, деловая релевантность, score >= 50).
    """
    needed = max(0, int(needed))
    if needed <= 0:
        return []

    mode, selected_chat_id = owner_source(state)
    if mode != "chats":
        return []

    excluded = set(excluded_ids or set())
    try:
        excluded.update(
            neonia_chat_daily_worker._from_history(
                state,
                __import__(__name__),
                int(owner_id),
            )
        )
    except Exception:
        pass

    try:
        live_chats = asyncio.run(
            asyncio.wait_for(
                _accessible_group_catalog(session_string),
                timeout=30,
            )
        )
        accessible_ids = {
            int(item.get("chat_id") or 0)
            for item in live_chats
            if int(item.get("chat_id") or 0) > 0
        }
    except Exception as exc:
        print(
            f"[Telegram Scout] owner={owner_id}: cannot list accessible groups: "
            f"{type(exc).__name__}",
            flush=True,
        )
        live_chats = []
        accessible_ids = set()

    chats = []
    stale_chat_ids = []
    for raw in state.get("chats", []) or []:
        if not isinstance(raw, dict):
            continue
        if raw.get("type") not in {"Группа", "Супергруппа"}:
            continue
        try:
            cid = int(raw.get("chat_id") or 0)
        except (TypeError, ValueError):
            continue
        if cid <= 0 or cid == int(selected_chat_id or 0):
            continue
        if accessible_ids and cid not in accessible_ids:
            stale_chat_ids.append(cid)
            continue
        chats.append(raw)

    if stale_chat_ids:
        print(
            f"[Telegram Scout] owner={owner_id}: skipped "
            f"{len(stale_chat_ids)} stale/inaccessible saved Telegram group(s)",
            flush=True,
        )

    # Добавляем живые группы прямо из текущей Telegram-сессии, даже если старый
    # список кабинета их ещё не содержит. Неония не должна оставаться на 0/5
    # только потому, что сохранённый перечень чатов устарел.
    known_chat_ids = {
        int(item.get("chat_id") or 0)
        for item in chats
        if int(item.get("chat_id") or 0) > 0
    }
    for raw in live_chats:
        try:
            cid = int(raw.get("chat_id") or 0)
        except (TypeError, ValueError):
            continue
        if cid <= 0 or cid == int(selected_chat_id or 0) or cid in known_chat_ids:
            continue
        chats.append(raw)
        known_chat_ids.add(cid)

    if live_chats:
        print(
            f"[Telegram Scout] owner={owner_id}: live accessible groups="
            f"{len(live_chats)}, scan queue={len(chats)}",
            flush=True,
        )

    # Сначала более крупные/живые доступные группы. Неония проходит несколько
    # источников, но на каждый ставит тайм-аут, чтобы один чат не блокировал день.
    network_source = re.compile(r"сетев|\bmlm\b|\bмлм\b|прямые продажи|faberlic|amway|oriflame|herbalife|golden connect|solidar club|oneshop", re.I)
    expanded_version = state.get("delegation_core_version")
    strict_network = network_only(owner_id) and expanded_version is None
    chats.sort(key=lambda item: (
        strict_network and not network_source.search(str(item.get("title") or item.get("name") or "")),
        -int(item.get("participants_count") or 0),
    ))
    if expanded_version is not None:
        try:
            discovered = asyncio.run(asyncio.wait_for(_discover_public_business_groups(session_string), 30))
        except Exception as exc:
            print(f"[Telegram Scout] owner={owner_id} discovery_error={type(exc).__name__}", flush=True)
            discovered = []
        discovered = [item for item in discovered if item["chat_id"] != selected_chat_id]
        ids = {item["chat_id"] for item in discovered}
        chats = discovered + [item for item in chats if int(item.get("chat_id") or 0) not in ids]
    api_id, api_hash = _telegram_api_credentials()
    found: list[dict[str, Any]] = []
    found_ids: set[int] = set()

    seen_ids = set(excluded)
    for chat in chats[:20]:
        if len(found) >= needed:
            break
        try:
            authors, _scanned = asyncio.run(
                asyncio.wait_for(
                    neonia_chat_daily_worker._read_active_group_authors(
                        session_string,
                        api_id,
                        api_hash,
                        chat,
                        seen_ids,
                        desired=max(60, (needed - len(found)) * 20),
                        message_limit=900,
                        **({"public_only": True} if expanded_version is not None else {}),
                    ),
                    timeout=30,
                )
            )
            seen_ids.update(int(author["telegram_id"]) for author in authors)
            ranked = neonia_chat_daily_worker._rank_active_group_authors(
                state,
                __import__(__name__),
                authors,
                max(1, needed - len(found)),
                strict_network=strict_network,
                **({"expanded_version": expanded_version} if expanded_version is not None else {}),
            )
        except neonia_chat_daily_worker.TelegramQualificationUnavailable:
            break
        except Exception as exc:
            print(
                f"[Telegram Scout] owner={owner_id}: alternate group "
                f"{chat.get('chat_id')} scan failed: {type(exc).__name__}",
                flush=True,
            )
            continue

        for item in ranked:
            try:
                candidate_id = int(item.get("telegram_id") or 0)
            except (TypeError, ValueError):
                continue
            if candidate_id <= 0 or candidate_id in excluded or candidate_id in found_ids:
                continue
            found.append(item)
            found_ids.add(candidate_id)
            if len(found) >= needed:
                break

    if found:
        print(
            f"[Telegram Scout] owner={owner_id}: alternate Telegram groups "
            f"added {len(found)} candidate(s)",
            flush=True,
        )
    return found


def process_owner_once(owner_id: int, session_string: str, *, require_delegation: bool = False) -> dict[str, Any]:
    owner_id = int(owner_id)
    # Keep the original contact/group route. An approved core supplies audience
    # context, not a switch that disables the entire search.
    from vk_scout_worker import _load_target_profiles
    target = _load_target_profiles([owner_id]).get(owner_id)
    if require_delegation and not approved_for_owner(owner_id, target):
        return {"owner_id": owner_id, "status": "skip", "reason": "Нет действующего утверждённого ядра №126."}
    approved_core = target.get("approved_marketing_core") if target else None
    if not approved_core and network_only(owner_id):
        return {"owner_id": owner_id, "status": "skip", "reason": "Утверждённое маркетинговое ядро для сетевого поиска недоступно"}
    from neona_inbound_draft import excluded_telegram_contacts

    contact_exclusions = excluded_telegram_contacts(owner_id, _sb_get)
    state, _ = _workspace_state(owner_id)
    expanded_version = target["marketing_passport_version"] if approved_for_owner(owner_id, target) else None
    state = {**state, "delegation_core_version": expanded_version}
    if approved_core:
        state["passport"] = {"analysis": approved_core}

    # v7+ supports *both* selected groups and personal Telegram contacts.
    # Only route to group worker when that source was actually selected.
    # The group worker deliberately skips contact mode; routing all v7
    # accounts to it silently disables the personal daily five.
    try:
        schema_version = int(state.get("schema_version") or 0)
    except (TypeError, ValueError):
        schema_version = 0
    group_fallback_reason = ""
    chat_mode = schema_version >= 7 and owner_source(state)[0] == "chats"
    if expanded_version is not None and not chat_mode:
        return {"owner_id": owner_id, "status": "skip", "count": 0,
                "reason": "Для доказательной выдачи выберите публичную профессиональную группу Telegram."}
    if chat_mode:
        if network_only(owner_id) or expanded_version is not None:
            current = _current_batch_info(owner_id)
            current_ids = current.get("candidate_ids") or []
            saved_cards = {int(x["telegram_id"]): x for x in _normalize_candidate_list(state.get("candidates", []))}
            # Remove only unqualified recommendations from today's feed.
            # Do not delete candidate records, sent history, or dialogues.
            valid_ids = [cid for cid in current_ids if cid in saved_cards and cid not in contact_exclusions
                         and neonia_chat_daily_worker._recommended_group_candidate(saved_cards[cid], strict_network=True, expanded_version=expanded_version)
                         and saved_cards[cid].get("ai_provider_or_expert") is not True]
            if valid_ids != current_ids:
                _write_daily_batch(owner_id, valid_ids, [], replace_existing=True,
                                   revalidate_network=True)
                print(f"[Telegram Scout] owner={owner_id} stage=revalidate_daily removed={len(current_ids)-len(valid_ids)} retained={len(valid_ids)}", flush=True)
        group_result = neonia_chat_daily_worker.process(
            owner_id, session_string, state, storage=__import__(__name__)
        )
        group_status = str(group_result.get("status") or "")
        group_count = int(group_result.get("count") or 0)
        group_reason = str(group_result.get("reason") or "").strip()
        legacy_switch_block = (
            group_status == "skip"
            and "new chat takes effect tomorrow" in group_reason.lower()
        )
        if group_status == "qualification_stopped":
            return group_result
        if group_status == "ready" and group_count >= DAILY_TARGET:
            return group_result

        # В режиме "группы" не вызываем GetContactsRequest до добора из групп:
        # Telegram может дать FloodWait на адресную книгу, хотя чтение групп
        # остаётся доступным. Уже найденные/утверждённые ID сохраняются.
        current_batch = _current_batch_info(owner_id)
        current_ids = [
            int(x) for x in (current_batch.get("candidate_ids") or [])
            if int(x) not in contact_exclusions
        ]
        missing = max(0, DAILY_TARGET - len(current_ids))
        if missing > 0:
            alternate = _topup_from_other_telegram_groups(
                owner_id,
                session_string,
                state,
                needed=missing,
                excluded_ids=(
                    set(current_ids)
                    | _sent_ids(state)
                    | _blocked_ids(state)
                    | contact_exclusions
                ),
            )
            if alternate:
                if not _save_candidate_results_only(owner_id, alternate):
                    return {"owner_id": owner_id, "status": "storage_error",
                            "count": len(current_ids), "missing": missing,
                            "reason": "Не подтверждено сохранение карточек Telegram."}
                merged_ids = list(current_ids)
                for item in alternate:
                    cid = int(item["telegram_id"])
                    if cid not in merged_ids:
                        merged_ids.append(cid)
                    if len(merged_ids) >= DAILY_TARGET:
                        break
                batch = _write_daily_batch(
                    owner_id,
                    merged_ids,
                    [],
                    replace_existing=True,
                    fallback_from_group_reason=(
                        "Telegram-пятёрка добрана из нескольких доступных групп"
                    ),
                )
                final_ids = [
                    int(x) for x in (batch.get("candidate_ids") or [])
                ]
                if len(final_ids) >= DAILY_TARGET:
                    return {
                        "owner_id": owner_id,
                        "status": "ready",
                        "count": len(final_ids),
                        "complete": True,
                        "missing": 0,
                        "alternate_group_added": len(alternate),
                    }
                current_ids = final_ids

        # Если группы пока дали меньше пяти, возвращаем честный Telegram-результат
        # и не блокируем цикл многоминутным FloodWait адресной книги.
        group_fallback_reason = (
            group_reason
            or "доступные Telegram-группы пока не дали полную пятёрку"
        )
        if current_ids:
            return {
                "owner_id": owner_id,
                "status": "prepared",
                "count": len(current_ids),
                "complete": False,
                "missing": max(0, DAILY_TARGET - len(current_ids)),
                "fallback_from_group": True,
                "group_fallback_reason": group_fallback_reason,
            }

        if network_only(owner_id) or expanded_version is not None:
            return {"owner_id": owner_id, "status": "empty", "count": 0,
                    "missing": DAILY_TARGET, "reason": group_fallback_reason}

    passport = state.get("passport") if isinstance(state.get("passport"), dict) else None
    if not passport:
        return {"owner_id": owner_id, "status": "skip", "reason": "нет портрета ЦА"}

    current_batch = _current_batch_info(owner_id)

    contacts, activity_by_id = asyncio.run(_fetch_contacts_and_statuses(session_string))
    if not contacts:
        result = {"owner_id": owner_id, "status": "empty", "reason": "Telegram не вернул контакты"}
        if group_fallback_reason:
            result["group_fallback_reason"] = group_fallback_reason
        return result

    sent_ids = _sent_ids(state)
    blocked_ids = _blocked_ids(state) | contact_exclusions
    known_ids = _known_contact_ids(state)

    reserve_contacts: list[dict[str, Any]] = []
    for contact in contacts:
        cid = int(contact["telegram_id"])
        if cid in sent_ids or cid in blocked_ids or cid in known_ids:
            continue
        activity = activity_by_id.get(cid) or {}
        tier = _activity_tier(activity)
        if tier is None:
            continue
        reserve_contacts.append(
            {
                **contact,
                **activity,
                "is_owner_contact": True,
                "_stagirite_activity_tier": tier,
            }
        )

    def activity_sort(item: dict[str, Any]) -> tuple[Any, ...]:
        tier = int(item.get("_stagirite_activity_tier") or 0)
        raw_seen = str(item.get("last_seen_at") or "").strip()
        try:
            timestamp = datetime.fromisoformat(raw_seen.replace("Z", "+00:00")).timestamp()
        except Exception:
            timestamp = 0.0
        return (tier, -timestamp, str(item.get("name") or "").lower())

    reserve_contacts.sort(key=activity_sort)
    reserve_contacts = reserve_contacts[:RESERVE_TARGET]
    reserve_by_id = {int(item["telegram_id"]): item for item in reserve_contacts}

    tasks = _load_tasks(owner_id)
    today_key = datetime.now(BERLIN).date().isoformat()
    previously_shown = _shown_candidate_ids(tasks, exclude_day=today_key)
    current_today_order = [int(x) for x in (current_batch.get("candidate_ids") or [])]
    approved_today = {int(x) for x in (current_batch.get("approved_ids") or [])}

    existing_candidates = _normalize_candidate_list(state.get("candidates", []))
    existing_by_id = {int(item["telegram_id"]): item for item in existing_candidates}

    # Перепроверяем уже выданную сегодняшнюю пятёрку. Это важно после изменения
    # правил: старый контакт с прежней перепиской должен исчезнуть из холодной пятёрки
    # в тот же день, а не только завтра.
    safe_current_today: list[int] = []
    current_probe = [
        reserve_by_id[cid]
        for cid in current_today_order
        if cid in reserve_by_id and cid not in sent_ids and cid not in blocked_ids and cid not in known_ids
    ]
    current_state_by_id: dict[int, dict[str, Any]] = {}
    for start in range(0, len(current_probe), 10):
        contexts = asyncio.run(_fetch_contexts(session_string, current_probe[start : start + 10]))
        for source in contexts:
            state_info = _classify_workability(
                source,
                already_sent_ids=sent_ids,
                known_contact_ids=known_ids,
                blocked_ids=blocked_ids,
            )
            current_state_by_id[int(source["telegram_id"])] = state_info

    for cid in current_today_order:
        state_info = current_state_by_id.get(cid) or {}
        old = existing_by_id.get(cid) or {}
        current_activity = activity_by_id.get(cid) or {}
        enriched = {**old, **current_activity,
                    **state_info, "_stagirite_activity_tier": _activity_tier(current_activity)}
        if (
            str(old.get("analysis_policy_version") or "") == CANDIDATE_POLICY_VERSION
            and _qualified_personal_candidate(enriched)
        ):
            safe_current_today.append(cid)

    if len(safe_current_today) >= DAILY_TARGET and len(current_today_order) >= DAILY_TARGET:
        if safe_current_today[:DAILY_TARGET] != current_today_order[:DAILY_TARGET]:
            reserve_ids = [int(item["telegram_id"]) for item in reserve_contacts]
            _write_daily_batch(
                owner_id,
                safe_current_today[:DAILY_TARGET],
                reserve_ids,
                replace_existing=True,
            )
        return {
            "owner_id": owner_id,
            "status": "ready",
            "count": DAILY_TARGET,
        }

    excluded = set(sent_ids) | set(blocked_ids) | set(known_ids) | set(previously_shown) | set(safe_current_today)

    # Сначала пытаемся добрать уже проанализированными кандидатами, но обязательно
    # заново проверяем историю личной переписки перед выдачей.
    existing_probe: list[dict[str, Any]] = []
    for contact in reserve_contacts:
        cid = int(contact["telegram_id"])
        if cid in excluded:
            continue
        old = existing_by_id.get(cid)
        if not old:
            continue
        # Старый анализ не переиспользуем после смены ЦА.
        if str(old.get("analysis_policy_version") or "") != CANDIDATE_POLICY_VERSION:
            continue
        if bool(old.get("selection_blocked")) or bool(old.get("telegram_warning")):
            continue
        if str(old.get("status") or "") == "Отправлено":
            continue
        existing_probe.append({**contact, "_old_candidate": old})

    existing_probe.sort(
        key=lambda item: _candidate_priority({**(item.get("_old_candidate") or {}), **item})
    )

    ranked_candidates: list[dict[str, Any]] = []
    need_existing = max(0, DAILY_TARGET - len(safe_current_today))
    for start in range(0, len(existing_probe), 10):
        if len(ranked_candidates) >= need_existing:
            break
        batch_contacts = [
            {k: v for k, v in item.items() if k != "_old_candidate"}
            for item in existing_probe[start : start + 10]
        ]
        contexts = asyncio.run(_fetch_contexts(session_string, batch_contacts))
        context_by_id = {int(item["telegram_id"]): item for item in contexts}
        for probe_item in existing_probe[start : start + 10]:
            cid = int(probe_item["telegram_id"])
            source = context_by_id.get(cid)
            if not source:
                continue
            state_info = _classify_workability(
                source,
                already_sent_ids=sent_ids,
                known_contact_ids=known_ids,
                blocked_ids=blocked_ids,
            )
            if state_info.get("work_state") != "available" or bool(state_info.get("selection_blocked")):
                continue
            old = probe_item.get("_old_candidate") or {}
            candidate = {
                **old,
                **{k: v for k, v in probe_item.items() if k != "_old_candidate"},
                **state_info,
            }
            if not _qualified_personal_candidate(candidate):
                continue
            ranked_candidates.append(candidate)
            if len(ranked_candidates) >= need_existing:
                break

    needed = max(0, DAILY_TARGET - len(safe_current_today) - len(ranked_candidates))
    new_results: list[dict[str, Any]] = []

    if needed > 0:
        raw_new = [
            item for item in reserve_contacts
            if int(item["telegram_id"]) not in excluded
            and (
                int(item["telegram_id"]) not in existing_by_id
                or str(
                    (existing_by_id.get(int(item["telegram_id"])) or {}).get(
                        "analysis_policy_version"
                    ) or ""
                ) != CANDIDATE_POLICY_VERSION
            )
        ]

        for start in range(0, len(raw_new), 10):
            if len(ranked_candidates) + len(new_results) >= DAILY_TARGET - len(safe_current_today):
                break
            contexts = asyncio.run(_fetch_contexts(session_string, raw_new[start : start + 10]))
            workable: list[dict[str, Any]] = []
            for source in contexts:
                state_info = _classify_workability(
                    source,
                    already_sent_ids=sent_ids,
                    known_contact_ids=known_ids,
                    blocked_ids=blocked_ids,
                )
                enriched = {**source, **state_info}
                if enriched.get("work_state") == "available" and not bool(enriched.get("selection_blocked")):
                    workable.append(enriched)

            informative, empty = _split_analysis_value(workable)
            batch_results = [_build_no_data_candidate(item) for item in empty]
            if informative:
                try:
                    passport_analysis = passport.get("analysis") or passport.get("profile") or passport
                    batch_results.extend(_analyze_candidates(passport_analysis, informative))
                except Exception as exc:
                    print(
                        f"[Telegram Scout] {owner_id}: OpenAI analysis failed: {exc}; using local fallback",
                        flush=True,
                    )
                    response = getattr(exc, "response", None)
                    if response is not None and response.status_code == 429:
                        # Keep earlier successful batches and leave the failed
                        # profiles available for a later run.
                        break
                    batch_results.extend(_build_no_data_candidate(item) for item in informative)

            for item in batch_results:
                activity = activity_by_id.get(int(item["telegram_id"])) or {}
                item.update(activity)
                item["_stagirite_activity_tier"] = _activity_tier(activity)
                item["is_owner_contact"] = True
            batch_results = [
                item for item in batch_results
                if item.get("work_state") == "available"
                and not bool(item.get("selection_blocked"))
                and item.get("_stagirite_activity_tier") is not None
                and _qualified_personal_candidate(item)
            ]
            batch_results.sort(key=_candidate_priority)
            new_results.extend(batch_results)

    all_ranked = ranked_candidates + new_results
    dedup: dict[int, dict[str, Any]] = {}
    for item in all_ranked:
        cid = int(item["telegram_id"])
        if cid not in safe_current_today:
            dedup[cid] = item
    all_ranked = list(dedup.values())
    all_ranked.sort(key=_candidate_priority)

    # Сохраняем новый анализ в общий пул Неонии.
    _save_workspace_candidates(owner_id, contacts, new_results)

    latest_state, _ = _workspace_state(owner_id)
    latest_sent = _sent_ids(latest_state)
    latest_blocked = _blocked_ids(latest_state) | excluded_telegram_contacts(owner_id, _sb_get)
    ranked_ids = [cid for cid in safe_current_today if cid not in latest_blocked]
    for item in all_ranked:
        cid = int(item["telegram_id"])
        if cid in latest_sent or cid in latest_blocked or not _qualified_personal_candidate(item):
            continue
        if cid not in ranked_ids:
            ranked_ids.append(cid)
        if len(ranked_ids) >= DAILY_TARGET:
            break

    # В резерв для Стагирита не включаем контакты, которые уже показали историю
    # переписки в текущей проверке. Остальные будут окончательно проверены перед выдачей.
    invalid_history_ids = {
        cid
        for cid, info in current_state_by_id.items()
        if info.get("work_state") == "existing_history"
    }
    reserve_ids = [
        int(item["telegram_id"])
        for item in reserve_contacts
        if int(item["telegram_id"]) not in invalid_history_ids
    ]

    batch = _write_daily_batch(
        owner_id,
        ranked_ids,
        reserve_ids,
        replace_existing=True,
        fallback_from_group_reason=group_fallback_reason,
    )

    # Если выбранный Telegram-чат и личные контакты вместе всё ещё дали
    # меньше пяти, Неония продолжает искать В TELEGRAM — в других доступных
    # группах владельца. Уже найденные/утверждённые кандидаты сохраняются.
    current_ids = [int(x) for x in (batch.get("candidate_ids") or [])]
    missing_after_primary = max(0, DAILY_TARGET - len(current_ids))
    alternate_group_candidates: list[dict[str, Any]] = []
    if (
        missing_after_primary > 0
        and schema_version >= 7
        and owner_source(state)[0] == "chats"
    ):
        alternate_group_candidates = _topup_from_other_telegram_groups(
            owner_id,
            session_string,
            state,
            needed=missing_after_primary,
            excluded_ids=set(current_ids) | set(latest_sent) | set(latest_blocked),
        )
        if alternate_group_candidates:
            _save_workspace_candidates(
                owner_id,
                contacts,
                alternate_group_candidates,
            )
            merged_ids = list(current_ids)
            for item in alternate_group_candidates:
                cid = int(item["telegram_id"])
                if cid not in merged_ids:
                    merged_ids.append(cid)
                if len(merged_ids) >= DAILY_TARGET:
                    break
            batch = _write_daily_batch(
                owner_id,
                merged_ids,
                reserve_ids,
                replace_existing=True,
                fallback_from_group_reason=(
                    group_fallback_reason
                    or "выбранный Telegram-чат не дал полную пятёрку; добор выполнен из других Telegram-групп"
                ),
            )
            current_ids = [int(x) for x in (batch.get("candidate_ids") or [])]

    return {
        "owner_id": owner_id,
        "status": "ready" if len(current_ids) >= DAILY_TARGET else (
            "prepared" if current_ids else "empty"
        ),
        "count": len(current_ids),
        "complete": len(current_ids) >= DAILY_TARGET,
        "missing": max(0, DAILY_TARGET - len(current_ids)),
        "reserve": len(reserve_ids),
        "new_analyzed": len(new_results),
        "alternate_group_added": len(alternate_group_candidates),
        "removed_old_dialogues": max(0, len(current_today_order) - len(safe_current_today)),
        "fallback_from_group": bool(group_fallback_reason),
        "group_fallback_reason": group_fallback_reason,
    }


def process_cycle_once() -> dict[str, int]:
    totals = {
        "owners": 0,
        "ready": 0,
        "prepared": 0,
        "empty": 0,
        "skipped": 0,
        "errors": 0,
    }
    for row in _owner_sessions():
        try:
            owner_id = int(row.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        # A departing account must not remain in the auto-scout queue.
        from agency_access_control import is_agency_access_revoked
        if is_agency_access_revoked(owner_id):
            continue
        session_string = _telegram_session_from_row(row)
        if not session_string:
            continue

        totals["owners"] += 1
        try:
            result = process_owner_once(owner_id, session_string)
            status = str(result.get("status") or "")
            if status == "ready":
                totals["ready"] += 1
            elif status == "prepared":
                totals["prepared"] += 1
            elif status == "empty":
                totals["empty"] += 1
            else:
                totals["skipped"] += 1
            print(f"[Telegram Scout] {result}", flush=True)
        except Exception as exc:
            totals["errors"] += 1
            print(f"[Telegram Scout] {owner_id}: error={exc}", flush=True)

    return totals


def worker_forever(poll_seconds: int | None = None) -> None:
    interval = int(
        poll_seconds
        or _env("TELEGRAM_SCOUT_INTERVAL_SECONDS", str(DEFAULT_INTERVAL_SECONDS))
        or DEFAULT_INTERVAL_SECONDS
    )
    interval = max(300, interval)
    print(f"Telegram Scout worker started; interval={interval}s", flush=True)

    while True:
        started = time.monotonic()
        try:
            stats = process_cycle_once()
            print(f"[Telegram Scout] cycle complete: {stats}", flush=True)
        except Exception as exc:
            print(f"[Telegram Scout] cycle error={exc}", flush=True)

        elapsed = time.monotonic() - started
        time.sleep(max(30, interval - int(elapsed)))


if __name__ == "__main__":
    worker_forever()
