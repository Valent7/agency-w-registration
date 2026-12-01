from __future__ import annotations

"""Agency W — background worker for VK Partner Scout.

Работает отдельно от Streamlit UI. Первый холодный контакт не рассылает автоматически;
для начатых VK-веток готовит черновики ответов.
Цикл:
1) читает активных партнёров Агентства W;
2) берёт сохранённый живой портрет ЦА из agency_workspace_states;
3) обновляет общий пул кандидатов из настроенных VK-сообществ;
4) просит Неонию оценить кандидатов;
5) резервирует до 5 VK-кандидатов на текущий день;
6) отдельно и чаще проверяет опубликованные комментарии Неоны и подхватывает реальные ответы.

Первый комментарий по-прежнему публикуется владельцем вручную. После регистрации
комментария worker следит за веткой, а владелец подтверждает публикацию ответа.
"""

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

import requests
from cryptography.fernet import Fernet, InvalidToken

from vk_scout_oauth import (
    VKScoutOAuthError,
    force_refresh_vk_scout_access_token,
    get_valid_vk_scout_access_token,
)

from neonia_control_budget import CONTROL_RUN_ID, cloud_vk_assessor
from neonia_network_proof import network_only
from neonia_delegation_policy import PILOT_OWNER, approved_for_owner
from vk_quality_daily import ensure_quality_vk_assignments

from vk_scout import (
    _sb_post as _insert_vk_row,
    _vk_request_token,
    _vk_public_read,
    VKScoutError,
    ensure_daily_vk_assignments,
    load_today_vk_assignments,
    load_vk_sources,
    release_expired_vk_assignments,
    scan_vk_sources,
    score_vk_candidates,
    watch_vk_comment_threads,
)

UTC = timezone.utc


def _env(name: str, default: str = "") -> str:
    return str(os.getenv(name, default) or default).strip()


def _required_env(name: str) -> str:
    value = _env(name)
    if not value:
        raise RuntimeError(f"Не найдена переменная окружения {name}")
    return value


def _supabase_config() -> tuple[str, str]:
    url = _required_env("SUPABASE_URL").rstrip("/")
    key = _env("SUPABASE_SECRET_KEY") or _env("SUPABASE_SERVICE_ROLE_KEY")
    if not key:
        raise RuntimeError(
            "Не найдена SUPABASE_SECRET_KEY или SUPABASE_SERVICE_ROLE_KEY"
        )
    return url, key


def _sb_headers() -> dict[str, str]:
    _, key = _supabase_config()
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def _sb_get(table: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    url, _ = _supabase_config()
    response = requests.get(
        f"{url}/rest/v1/{table}",
        headers=_sb_headers(),
        params=params,
        timeout=30,
    )
    response.raise_for_status()
    data = response.json() if response.text.strip() else []
    return data if isinstance(data, list) else []


def _log(message: str) -> None:
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[VK Scout] {stamp} | {message}", flush=True)


def _load_members() -> list[dict[str, Any]]:
    return _sb_get(
        "agency_members",
        {
            "select": "telegram_id,first_name,username,member_code,referrer_code",
            "order": "telegram_id.asc",
            "limit": 10000,
        },
    )


def _load_confirmed_ids(member_ids: list[int]) -> set[int]:
    """Возвращает партнёров с подтверждённым доступом.

    Корневой/старый владелец обычно имеет legacy_active. Если таблица активаций
    временно недоступна, worker не блокирует всех: вернёт исходный список.
    """
    if not member_ids:
        return set()

    confirmed: set[int] = set()
    try:
        for start in range(0, len(member_ids), 200):
            chunk = member_ids[start:start + 200]
            rows = _sb_get(
                "partner_activations",
                {
                    "telegram_id": "in.(" + ",".join(str(x) for x in chunk) + ")",
                    "status": "in.(confirmed,legacy_active)",
                    "select": "telegram_id,status",
                    "limit": 1000,
                },
            )
            for row in rows:
                try:
                    confirmed.add(int(row.get("telegram_id")))
                except (TypeError, ValueError):
                    pass
    except requests.HTTPError as exc:
        _log(
            "Не удалось прочитать partner_activations; "
            f"временно не фильтрую по активации: {exc}"
        )
        return set(member_ids)

    return confirmed


def _workspace_cipher() -> Fernet:
    key = _required_env("FERNET_KEY")
    return Fernet(key.encode("utf-8"))


def _decrypt_workspace_state(encrypted_state: str) -> dict[str, Any]:
    if not encrypted_state:
        return {}
    try:
        raw = _workspace_cipher().decrypt(encrypted_state.encode("utf-8"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}


def _load_target_profiles(member_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Читает сохранённые живые портреты ЦА из зашифрованного workspace."""
    result: dict[int, dict[str, Any]] = {}
    if not member_ids:
        return result

    for start in range(0, len(member_ids), 100):
        chunk = member_ids[start:start + 100]
        rows = _sb_get(
            "agency_workspace_states",
            {
                "telegram_id": "in.(" + ",".join(str(x) for x in chunk) + ")",
                "select": "telegram_id,encrypted_state",
                "limit": 1000,
            },
        )
        for row in rows:
            try:
                owner_id = int(row.get("telegram_id"))
            except (TypeError, ValueError):
                continue

            state = _decrypt_workspace_state(
                str(row.get("encrypted_state") or "")
            )
            passport = state.get("passport")
            if not isinstance(passport, dict):
                continue

            profile = passport.get("profile")
            if not isinstance(profile, dict):
                continue

            # Повторяем правило текущего интерфейса: старый смешанный вариант ЦА
            # не используем, нужен именно новый «живой портрет».
            is_live_profile = bool(
                profile.get("portrait")
                and (profile.get("who_is_this") or profile.get("current_situation"))
            )
            if not is_live_profile:
                continue

            analysis = passport.get("analysis")
            result[owner_id] = (
                analysis if isinstance(analysis, dict) and analysis else profile
            )

    from marketing_interview import pilot_project
    from marketing_passport import current_passport, scout_audience

    for owner_id in member_ids:
        project_id = pilot_project(owner_id, os.getenv("AGENCY_MARKETING_PILOT_OWNER"),
                                   os.getenv("AGENCY_MARKETING_PILOT_PROJECT"))
        if project_id is None:
            continue
        try:
            approved = current_passport(_sb_get, _decrypt_workspace_state, owner_id, project_id)
        except (requests.RequestException, ValueError, RuntimeError):
            _log(f"{owner_id}: утверждённый маркетинговый паспорт временно недоступен")
            result.pop(owner_id, None)
            continue
        if approved:
            version, passport = approved
            profile = scout_audience(passport, version)
            if profile:
                result[owner_id] = {**profile, "marketing_project_id": project_id}
            else:
                result.pop(owner_id, None)

    # The owner-approved 50-question core supersedes the legacy passport.
    from uuid import NAMESPACE_URL, uuid5
    for owner_id in member_ids:
        core_project = str(uuid5(NAMESPACE_URL, f"agency-w:marketing:{int(owner_id)}"))
        try:
            rows = _sb_get("marketing_interviews", {
                "owner_id": f"eq.{int(owner_id)}", "project_id": f"eq.{core_project}",
                "select": "revision,encrypted_state", "limit": 2,
            })
            if not rows:
                continue
            if len(rows) != 1:
                raise ValueError("Unexpected marketing core row count")
            state = _decrypt_workspace_state(rows[0]["encrypted_state"])
            if state.get("schema") != 1:
                raise ValueError("Cannot decrypt marketing core")
            chat = state.get("audience_chat_v2", {})
            approved = chat.get("approved")
            if not approved:
                result.pop(owner_id, None)
                _log(f"{owner_id}: новое маркетинговое ядро ещё не утверждено")
                continue
            summary = approved.get("summary")
            version = approved.get("version")
            if not isinstance(summary, str) or not summary.strip() or type(version) is not int or version < 1:
                raise ValueError("Invalid approved marketing core")
            from neonia_delegation_policy import approved_core_target

            result[owner_id] = approved_core_target(core_project, version, summary)
            _log(f"{owner_id}: используется утверждённое маркетинговое ядро версии {version}")
        except (requests.RequestException, KeyError, TypeError, ValueError, RuntimeError):
            result.pop(owner_id, None)
            _log(f"{owner_id}: чтение маркетингового ядра не подтверждено; старый портрет не используется")
    return result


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


def _ask_openai(system_prompt: str, user_message: str, *, bounded=False) -> str:
    api_key = _required_env("OPENAI_API_KEY")
    model = _env("VK_SCOUT_OPENAI_MODEL", "gpt-5-mini") or "gpt-5-mini"
    url = "https://api.openai.com/v1/responses"
    payload = {
        "model": model,
        "instructions": str(system_prompt or ""),
        "input": user_message,
        "store": False,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    if bounded:
        payload["input"] = "Верни результат в формате JSON.\n\n" + user_message
        payload["max_output_tokens"] = 10000
        if model.startswith("gpt-5-mini"):
            payload["reasoning"] = {"effort": "low"}
        payload["text"] = {"format": {"type": "json_object"}}
        payload["instructions"] += "\nОтветь JSON-объектом с единственным ключом candidates, содержащим массив записей. Одна запись на каждый входной профиль. Краткие формулировки; цитаты доказательств дословные. Не добавляй пояснений вне JSON."
    retryable = {429, 500, 502, 503, 504}
    delays = (0,) if bounded else (0, 2, 5, 10)
    last_error: Exception | None = None

    for attempt, delay in enumerate(delays, start=1):
        if delay:
            time.sleep(delay)
        try:
            response = requests.post(
                url,
                headers=headers,
                json=payload,
                timeout=120,
            )
            if response.status_code == 429:
                try:
                    error = response.json().get("error", {})
                except (ValueError, AttributeError):
                    error = {}
                code = str(error.get("code") or "").lower()
                kind = str(error.get("type") or "").lower()
                if {code, kind} & {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active"}:
                    _log("OpenAI: исчерпан баланс или квота; повтор запроса отменён")
                    raise RuntimeError("OpenAI: недостаточно средств или исчерпана квота. Платный анализ остановлен.")
            if response.status_code in retryable:
                last_error = RuntimeError(
                    f"OpenAI временно недоступен: HTTP {response.status_code}"
                )
                _log(
                    f"OpenAI временный сбой HTTP {response.status_code}; "
                    f"повтор {attempt}/{len(delays)}"
                )
                continue
            if 400 <= response.status_code < 500:
                try:
                    err = response.json().get("error") or {}
                except (ValueError, AttributeError):
                    err = {}
                code = str(err.get("code") or "unknown")
                param = str(err.get("param") or "unknown")
                # Only log known safe identifier characters, never raw response bodies.
                code = code if code.replace("_", "").isalnum() else "unknown"
                param = param if param.replace("_", "").replace(".", "").isalnum() else "unknown"
                raise RuntimeError(f"OpenAI: HTTP {response.status_code}; code={code}; param={param}. Автоматический повтор отменён.")
            response.raise_for_status()
            result = response.json()
            usage = result.get("usage") or {}
            details = usage.get("input_tokens_details") or {}
            _log(f"API_USAGE agent=neonia channel=vk model={model} "
                 f"input_tokens={usage.get('input_tokens', 0)} "
                 f"cached_tokens={details.get('cached_tokens', 0)} "
                 f"output_tokens={usage.get('output_tokens', 0)} "
                 f"request_id={result.get('id', 'unknown')}")
            status = str(result.get("status") or "")
            reason = str((result.get("incomplete_details") or {}).get("reason") or "")
            output_details = usage.get("output_tokens_details") or {}
            _log(f"VK_STAGE stage=response_status status={status or 'unknown'} reason={reason or 'none'} reasoning_tokens={output_details.get('reasoning_tokens', 0)}")
            if status and status != "completed":
                raise RuntimeError(f"OpenAI: анализ не завершён (status={status}, reason={reason or 'unknown'}). Повтор автоматически не выполняется.")
            answer = _extract_response_text(result)
            if not answer:
                raise RuntimeError("OpenAI не вернул текст")
            return answer
        except requests.RequestException as exc:
            last_error = exc
            if attempt >= len(delays):
                break
            _log(
                f"OpenAI запрос временно не выполнен ({type(exc).__name__}); "
                f"повтор {attempt}/{len(delays)}"
            )

    raise RuntimeError(
        "OpenAI временно недоступен. Неония не потеряла очередь кандидатов — "
        "повторите «Добрать кандидатов» через несколько секунд."
    ) from last_error


def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(_env(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _reserve_marketing_spend(payload):
    url, _ = _supabase_config()
    response = requests.post(f"{url}/rest/v1/rpc/marketing_reserve_spend",
                             headers=_sb_headers(), json=payload, timeout=15)
    response.raise_for_status()
    return response.json()


def _marketing_vk_analysis(owner_id, version, project_id=None):
    # The recovery pilot has permission for the separately reserved control
    # request. Keep ordinary scoring off for this owner/project.
    if owner_id == PILOT_OWNER:
        def require_control_search(system, prompt):
            raise RuntimeError("Пилот VK доступен только через контрольный поиск с резервом.")
        return require_control_search
    if version is None:
        return _ask_openai
    from marketing_budget import guarded_request
    from marketing_interview import pilot_project

    project_id = project_id or pilot_project(owner_id, os.getenv("AGENCY_MARKETING_PILOT_OWNER"),
                               os.getenv("AGENCY_MARKETING_PILOT_PROJECT"))
    if not project_id:
        raise RuntimeError("Проект пилота не подтверждён.")
    return guarded_request(
        _reserve_marketing_spend, lambda system, prompt: _ask_openai(system, prompt, bounded=True),
        owner_id=owner_id, project_id=project_id, agent="neonia",
        ceiling_cents=_int_env("AGENCY_MARKETING_VK_MAX_REQUEST_CENTS", 0, 0, 100000000),
        model=_env("VK_SCOUT_OPENAI_MODEL", "gpt-5-mini") or "gpt-5-mini",
    )


def _needs_more_candidates(prepared, target_profile, daily_limit):
    if prepared.get("complete"):
        return False
    if (prepared.get("diagnostics") or {}).get("insert_errors"):
        return False
    return True


def _score_until_daily_five(
    owner_id: int,
    member_code: str,
    target_profile: dict[str, Any],
    *,
    daily_limit: int,
    min_score: int,
    analysis_limit: int,
    max_rounds: int = 200,
    priority_ids: list[int] | None = None,
    allow_paid: bool = True,
) -> tuple[dict[str, Any], int, int | None]:
    """Keep scoring fresh VK profiles until today's 5/5 is complete or pool is exhausted."""
    passport_version = target_profile.get("marketing_passport_version")
    version_filter = {
        "passport_version": passport_version,
        "marketing_project_id": target_profile["marketing_project_id"],
    } if passport_version is not None else {}
    if approved_for_owner(owner_id, target_profile):
        version_filter["expanded"] = True
    total_analyzed = 0
    total_passed = 0
    total_created = 0
    best_score: int | None = None

    prepared = ensure_quality_vk_assignments(
        owner_id,
        member_code,
        limit=daily_limit,
        min_score=min_score,
        **version_filter,
    )
    total_created += int(prepared.get("created") or 0)
    if (prepared.get("diagnostics") or {}).get("insert_errors") and not prepared.get("complete"):
        _log(f"VK_STAGE owner={owner_id} stage=paid_search_stopped reason=assignment_insert_errors")
        return prepared, total_analyzed, best_score
    _log(f"VK_STAGE owner={owner_id} stage=existing_assignments count={prepared.get('count', 0)} created={total_created} complete={bool(prepared.get('complete'))}")
    if not _needs_more_candidates(prepared, target_profile, daily_limit):
        return prepared, total_analyzed, best_score

    if not allow_paid:
        return prepared, total_analyzed, best_score

    budgeted_pilot = (owner_id == 235805138 and bool(target_profile.get("approved_marketing_core"))
                      and target_profile.get("marketing_project_id") == "a7155944-3308-5ead-a160-152c6c74ff62"
                      and passport_version is not None)
    if network_only(owner_id) and not budgeted_pilot:
        return {**prepared, "paid_search_blocked": True}, total_analyzed, best_score

    expanded = approved_for_owner(owner_id, target_profile)
    ask_openai = None
    if not expanded:
        ask_openai = (_marketing_vk_analysis(owner_id, passport_version, target_profile["marketing_project_id"])
                      if target_profile.get("approved_marketing_core") else _marketing_vk_analysis(owner_id, passport_version))

    # score_vk_candidates excludes profiles already scored for this owner, so
    # every round advances through the fresh pool instead of repeating the same 30.
    for round_no in range(1, max(1, int(max_rounds)) + 1):
        _log(f"VK_STAGE owner={owner_id} stage=round_start round={round_no}")
        score_result = score_vk_candidates(
            owner_id,
            target_profile,
            ask_openai_fn=ask_openai,
            limit=min(analysis_limit, 10) if budgeted_pilot else analysis_limit,
            priority_ids=(priority_ids if round_no == 1 else None),
            reanalyze_exhausted=False,
            min_score=min_score,
            **({"batch_size": 10} if budgeted_pilot else {}),
            **({"local_delegation": True} if expanded else {}),
        )
        analyzed_now = int(score_result.get("analyzed") or 0)
        total_analyzed += analyzed_now
        passed_now = int(score_result.get("passed_threshold") or 0)
        total_passed += passed_now

        try:
            round_best = int(score_result.get("best_score"))
        except (TypeError, ValueError):
            round_best = None
        if round_best is not None:
            best_score = round_best if best_score is None else max(best_score, round_best)

        prepared = ensure_quality_vk_assignments(
            owner_id,
            member_code,
            limit=daily_limit,
            min_score=min_score,
            **version_filter,
        )
        total_created += int(prepared.get("created") or 0)
        _log(
            f"{owner_id}: VK отбор раунд={round_no}; "
            f"оценено_в_раунде={analyzed_now}; всего_оценено={total_analyzed}; "
            f"прошли_порог={passed_now}; выдано_в_раунде={prepared.get('created') or 0}; "
            f"готово={prepared.get('count') or 0}/{daily_limit}; "
            f"лучший_балл={round_best}; "
            f"диагностика={prepared.get('diagnostics') or {}}"
        )
        if not _needs_more_candidates(prepared, target_profile, daily_limit):
            break

        # No fresh rows left: score_vk_candidates switched to reanalysis.
        # Re-running the same pool would only spend money without finding new people.
        if analyzed_now <= 0 or str(score_result.get("mode") or "") == "повторный анализ":
            _log(f"VK_STAGE owner={owner_id} stage=round_stop reason={'no_new_scores' if analyzed_now <= 0 else 'reanalysis_pass_finished'}")
            break

    return {**prepared, "passed_threshold": total_passed, "created": total_created}, total_analyzed, best_score


@contextmanager
def _isolated_vk_access():
    scope = _vk_request_token.set("")
    public = _vk_public_read.set(False)
    try:
        yield
    finally:
        _vk_public_read.reset(public)
        _vk_request_token.reset(scope)


def _existing_top_up_vk_owner_now(
    owner_id: int,
    member_code: str,
    *,
    daily_limit: int = 5,
    min_score: int = 50,
    analysis_limit: int = 30,
    control_search: bool = False,
) -> dict[str, Any]:
    """Immediate manual top-up for one owner's VK daily five."""
    owner_id = int(owner_id)
    member_code = str(member_code or "").strip()

    if control_search and (owner_id != PILOT_OWNER or _env("NEONIA_VK_CONTROL_OWNER") != str(owner_id)):
        raise VKScoutError("Контрольный поиск доступен только владельцу пилота.")

    profiles = _load_target_profiles([owner_id])
    target_profile = profiles.get(owner_id)
    if not target_profile:
        raise VKScoutError("Не найден сохранённый живой портрет ЦА.")
    if control_search and not approved_for_owner(owner_id, target_profile):
        raise VKScoutError("Для контрольного запроса нужно утверждённое ядро по задаче №126.")

    sources = load_vk_sources(owner_id)
    if not sources:
        raise VKScoutError("Нет активных VK-источников.")

    service_access_token = _env("VK_SERVICE_TOKEN")
    legacy_access_token = _env("VK_ACCESS_TOKEN")
    fallback_access_token = service_access_token or legacy_access_token

    service_mode = _env("VK_SCOUT_SERVICE_MODE").casefold() in {"1", "true", "yes", "on"}
    if service_mode and service_access_token:
        os.environ["VK_SCOUT_ACCESS_TOKEN"] = service_access_token
    else:
        try:
            os.environ["VK_SCOUT_ACCESS_TOKEN"] = get_valid_vk_scout_access_token(owner_id)
        except VKScoutOAuthError:
            if not fallback_access_token:
                raise VKScoutError("Нет рабочего VK-токена для добора.")
            os.environ["VK_SCOUT_ACCESS_TOKEN"] = fallback_access_token

    # Сначала используем уже сохранённый большой пул. Кнопка «Добрать»
    # не должна ждать VK API, если в базе уже есть тысячи профилей.
    prepared, analyzed_total, best_score = _score_until_daily_five(
        owner_id,
        member_code,
        target_profile,
        daily_limit=max(1, min(5, int(daily_limit))),
        min_score=max(0, min(100, int(min_score))),
        analysis_limit=max(5, min(100, int(analysis_limit))),
        max_rounds=200,
        allow_paid=not control_search,
    )
    scan_result = {"candidates_found": 0}
    if _needs_more_candidates(prepared, target_profile, max(1, min(5, int(daily_limit)))):
        try:
            scan_result = scan_vk_sources(
                owner_id,
                per_source=1000,
                max_sources=min(10 if control_search or approved_for_owner(owner_id, target_profile) else 5, len(sources)),
                include_active_context=True,
                **({"expanded": True} if approved_for_owner(owner_id, target_profile) else {}),
                **({"include_author_posts": True} if control_search or (owner_id == 235805138 and target_profile.get("approved_marketing_core")) else {}),
            )
        except Exception as exc:
            _log(f"{owner_id}: обновление VK отложено; работаю из сохранённого пула: {exc}")
            scan_result = {"candidates_found": 0, "errors": [str(exc)]}
        if int(scan_result.get("candidates_found") or 0) > 0 and not control_search:
            prepared2, analyzed2, best2 = _score_until_daily_five(
                owner_id,
                member_code,
                target_profile,
                daily_limit=max(1, min(5, int(daily_limit))),
                min_score=max(0, min(100, int(min_score))),
                analysis_limit=max(5, min(100, int(analysis_limit))),
                max_rounds=200,
                priority_ids=[
                    int(x) for x in (scan_result.get("active_context_ids") or [])
                    if str(x).isdigit()
                ],
            )
            prepared = {
                **prepared2,
                "passed_threshold": int(prepared.get("passed_threshold") or 0)
                + int(prepared2.get("passed_threshold") or 0),
                "created": int(prepared.get("created") or 0) + int(prepared2.get("created") or 0),
            }
            analyzed_total += analyzed2
            if best2 is not None:
                best_score = best2 if best_score is None else max(best_score, best2)
    control_stats = {}
    if control_search and _needs_more_candidates(prepared, target_profile, daily_limit):
        reservations = _sb_get("neonia_vk_control_reservations", {
            "select": "run_id", "run_id": f"eq.{CONTROL_RUN_ID}", "limit": 1,
        })
        if reservations:
            raise VKScoutError("Разрешённый контрольный запрос уже зарезервирован.")
        assessor = cloud_vk_assessor(
            requests, owner_id, _required_env("OPENAI_API_KEY"),
            lambda claim: _insert_vk_row("neonia_vk_control_reservations", claim),
            control_stats,
        )
        scored = score_vk_candidates(
            owner_id, target_profile,
            ask_openai_fn=lambda instructions, prompt: _extract_response_text(assessor(instructions, prompt)),
            limit=30, batch_size=30, reanalyze_exhausted=False, min_score=min_score,
            priority_ids=scan_result.get("active_context_ids"),
        )
        analyzed_total += int(scored.get("analyzed") or 0)
        first_created = int(prepared.get("created") or 0)
        version = target_profile.get("marketing_passport_version")
        version_filter = {"passport_version": version, "marketing_project_id": target_profile["marketing_project_id"]} if version is not None else {}
        if approved_for_owner(owner_id, target_profile):
            version_filter["expanded"] = True
        prepared = ensure_quality_vk_assignments(owner_id, member_code, limit=5, min_score=min_score, **version_filter)
        prepared["created"] = first_created + int(prepared.get("created") or 0)
        prepared["passed_threshold"] = int(scored.get("passed_threshold") or 0)
        best_score = scored.get("best_score")

    diagnostics = prepared.get("diagnostics") or {}
    if prepared.get("complete"):
        reason = ""
    elif scan_result.get("errors"):
        reason = "Обновление источников VK завершилось с ошибкой."
    elif diagnostics.get("insert_errors"):
        reason = "При сохранении карточек произошла ошибка. Подробности в журнале worker."
    elif prepared.get("paid_search_blocked"):
        reason = "Платный анализ остановлен действующим ограничением расходов. Новая пятёрка не подтверждена."
    elif analyzed_total == 0:
        reason = "За этот запуск не найдено новых профилей, доступных для оценки."
    elif diagnostics.get("eligible_attempts"):
        reason = "Часть подходящих профилей не удалось выдать."
    else:
        reason = "В проверенных профилях не хватило кандидатов, прошедших порог и правила выдачи."
    return {
        "reason": reason,
        "ok": True,
        "count": int(prepared.get("count") or len(prepared.get("assignments") or [])),
        "complete": bool(prepared.get("complete")),
        "created": int(prepared.get("created") or 0),
        "analyzed": int(analyzed_total),
        "passed_threshold": int(prepared.get("passed_threshold") or 0),
        "best_score": best_score,
        "message": str(prepared.get("message") or "").strip(),
        "scan_found": int(scan_result.get("candidates_found") or 0),
        "author_walls_read": int(scan_result.get("author_walls_read") or 0),
        "scan_exclusions": scan_result.get("scan_exclusions") or {},
        **control_stats,
    }


@_isolated_vk_access()
def top_up_vk_owner_now(
    owner_id: int,
    member_code: str,
    *,
    daily_limit: int = 5,
    min_score: int = 50,
    analysis_limit: int = 30,
    control_search: bool = False,
    require_delegation: bool = False,
    source_offsets: dict | None = None,
) -> dict[str, Any]:
    """Run the Director's isolated pilot or the existing manual route."""
    if not require_delegation:
        return _existing_top_up_vk_owner_now(
            owner_id, member_code, daily_limit=daily_limit, min_score=min_score,
            analysis_limit=analysis_limit, control_search=control_search,
        )
    owner_id = int(owner_id)
    member_code = str(member_code or "").strip()

    if control_search and (owner_id != PILOT_OWNER or _env("NEONIA_VK_CONTROL_OWNER") != str(owner_id)):
        raise VKScoutError("Контрольный поиск доступен только владельцу пилота.")

    if require_delegation:
        from neonia_delegation_policy import require_pilot_core

        if control_search:
            raise ValueError("Платный контроль несовместим с бесплатным пилотом.")
        target_profile = require_pilot_core(owner_id)
    else:
        target_profile = _load_target_profiles([owner_id]).get(owner_id)
    if not target_profile:
        raise VKScoutError("Не найден сохранённый живой портрет ЦА.")
    if (control_search or require_delegation) and not approved_for_owner(owner_id, target_profile):
        raise VKScoutError("Для контрольного запроса нужно утверждённое ядро по задаче №126.")

    sources = load_vk_sources(owner_id)
    if not sources and not approved_for_owner(owner_id, target_profile):
        raise VKScoutError("Нет активных VK-источников.")

    service_access_token = _env("VK_SERVICE_TOKEN")

    service_mode = _env("VK_SCOUT_SERVICE_MODE").casefold() in {"1", "true", "yes", "on"}
    if require_delegation:
        _vk_public_read.set(True)
        _vk_request_token.set(service_access_token)
    elif service_mode and service_access_token and not approved_for_owner(owner_id, target_profile):
        _vk_request_token.set(service_access_token)
    else:
        try:
            _vk_request_token.set(get_valid_vk_scout_access_token(owner_id))
        except VKScoutOAuthError:
            if not service_access_token:
                raise VKScoutError("Нет рабочего VK-токена для добора.")
            _vk_request_token.set(service_access_token)

    # Сначала используем уже сохранённый большой пул. Кнопка «Добрать»
    # не должна ждать VK API, если в базе уже есть тысячи профилей.
    prepared, analyzed_total, best_score = _score_until_daily_five(
        owner_id,
        member_code,
        target_profile,
        daily_limit=max(1, min(5, int(daily_limit))),
        min_score=max(0, min(100, int(min_score))),
        analysis_limit=max(5, min(100, int(analysis_limit))),
        max_rounds=200,
        allow_paid=not control_search,
    )
    scan_result = {"candidates_found": 0}
    if _needs_more_candidates(prepared, target_profile, max(1, min(5, int(daily_limit)))):
        try:
            scan_result = scan_vk_sources(
                owner_id,
                per_source=1000,
                max_sources=10 if approved_for_owner(owner_id, target_profile) else min(10 if control_search else 5, len(sources)),
                include_active_context=True,
                **({"source_offsets": source_offsets} if source_offsets is not None else {}),
                **({"expanded": True} if approved_for_owner(owner_id, target_profile) else {}),
                **({"include_author_posts": True} if control_search or (owner_id == 235805138 and target_profile.get("approved_marketing_core")) else {}),
            )
        except Exception as exc:
            detail = type(exc).__name__ if require_delegation else str(exc)
            _log(f"{owner_id}: обновление VK отложено; работаю из сохранённого пула: {detail}")
            scan_result = {"candidates_found": 0, "errors": [detail]}
        if int(scan_result.get("candidates_found") or 0) > 0 and not control_search:
            prepared2, analyzed2, best2 = _score_until_daily_five(
                owner_id,
                member_code,
                target_profile,
                daily_limit=max(1, min(5, int(daily_limit))),
                min_score=max(0, min(100, int(min_score))),
                analysis_limit=max(5, min(100, int(analysis_limit))),
                max_rounds=200,
                priority_ids=[
                    int(x) for x in (scan_result.get("active_context_ids") or [])
                    if str(x).isdigit()
                ],
            )
            prepared = {
                **prepared2,
                "passed_threshold": int(prepared.get("passed_threshold") or 0)
                + int(prepared2.get("passed_threshold") or 0),
                "created": int(prepared.get("created") or 0) + int(prepared2.get("created") or 0),
            }
            analyzed_total += analyzed2
            if best2 is not None:
                best_score = best2 if best_score is None else max(best_score, best2)
    control_stats = {}
    if control_search and _needs_more_candidates(prepared, target_profile, daily_limit):
        reservations = _sb_get("neonia_vk_control_reservations", {
            "select": "run_id", "run_id": f"eq.{CONTROL_RUN_ID}", "limit": 1,
        })
        if reservations:
            raise VKScoutError("Разрешённый контрольный запрос уже зарезервирован.")
        assessor = cloud_vk_assessor(
            requests, owner_id, _required_env("OPENAI_API_KEY"),
            lambda claim: _insert_vk_row("neonia_vk_control_reservations", claim),
            control_stats,
        )
        scored = score_vk_candidates(
            owner_id, target_profile,
            ask_openai_fn=lambda instructions, prompt: _extract_response_text(assessor(instructions, prompt)),
            limit=30, batch_size=30, reanalyze_exhausted=False, min_score=min_score,
            priority_ids=scan_result.get("active_context_ids"),
        )
        analyzed_total += int(scored.get("analyzed") or 0)
        first_created = int(prepared.get("created") or 0)
        version = target_profile.get("marketing_passport_version")
        version_filter = {"passport_version": version, "marketing_project_id": target_profile["marketing_project_id"]} if version is not None else {}
        if approved_for_owner(owner_id, target_profile):
            version_filter["expanded"] = True
        prepared = ensure_quality_vk_assignments(owner_id, member_code, limit=5, min_score=min_score, **version_filter)
        prepared["created"] = first_created + int(prepared.get("created") or 0)
        prepared["passed_threshold"] = int(scored.get("passed_threshold") or 0)
        best_score = scored.get("best_score")

    diagnostics = prepared.get("diagnostics") or {}
    if prepared.get("complete"):
        reason = ""
    elif scan_result.get("errors"):
        reason = "Обновление источников VK завершилось с ошибкой."
    elif diagnostics.get("insert_errors"):
        reason = "При сохранении карточек произошла ошибка. Подробности в журнале worker."
    elif prepared.get("paid_search_blocked"):
        reason = "Платный анализ остановлен действующим ограничением расходов. Новая пятёрка не подтверждена."
    elif analyzed_total == 0:
        reason = "За этот запуск не найдено новых профилей, доступных для оценки."
    elif diagnostics.get("awaiting_contact_confirmation"):
        reason = "Квалифицированные VK-карточки ожидают проверки прав контакта для этого кабинета."
    elif diagnostics.get("eligible_attempts"):
        reason = "Часть подходящих профилей не удалось выдать."
    else:
        reason = "В проверенных профилях не хватило кандидатов, прошедших порог и правила выдачи."
    return {
        "reason": reason,
        "ok": True,
        "count": int(prepared.get("count") or len(prepared.get("assignments") or [])),
        "complete": bool(prepared.get("complete")),
        "created": int(prepared.get("created") or 0),
        "analyzed": int(analyzed_total),
        "passed_threshold": int(prepared.get("passed_threshold") or 0),
        "best_score": best_score,
        "message": str(prepared.get("message") or "").strip(),
        "scan_found": int(scan_result.get("candidates_found") or 0),
        "scan_stages": scan_result.get("stages") or {},
        "source_offsets": scan_result.get("source_offsets", source_offsets or {}),
        "scan_errors": scan_result.get("errors") or [],
        "manual_review": scan_result.get("manual_review") or [],
        "scan_saved": int(scan_result.get("candidates_saved") or 0),
        "author_walls_read": int(scan_result.get("author_walls_read") or 0),
        "scan_exclusions": scan_result.get("scan_exclusions") or {},
        **control_stats,
    }


def run_once() -> dict[str, int]:
    """Один проход качественного VK-поиска.

    Источники владельца обновляются, Неония оценивает публичные профили по
    сохранённому портрету ЦА, и только прошедшие порог попадают в дневную пятёрку.
    Первый контакт по-прежнему не отправляется автоматически.
    """
    cycle_started = time.monotonic()
    _log("VK_STAGE stage=cycle_start")
    members = _load_members()
    _log(f"VK_STAGE stage=members_loaded count={len(members)}")
    member_ids: list[int] = []
    member_by_id: dict[int, dict[str, Any]] = {}

    from agency_access_control import is_agency_access_revoked
    for member in members:
        try:
            owner_id = int(member.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        if is_agency_access_revoked(owner_id):
            continue
        member_code = str(member.get("member_code") or "").strip()
        if not member_code:
            continue
        member_ids.append(owner_id)
        member_by_id[owner_id] = member

    confirmed_ids = _load_confirmed_ids(member_ids)
    confirmed_ids.update(
        owner_id
        for owner_id, member in member_by_id.items()
        if not str(member.get("referrer_code") or "").strip()
    )

    root_owner_id = next(
        (
            owner_id
            for owner_id, member in member_by_id.items()
            if not str(member.get("referrer_code") or "").strip()
        ),
        None,
    )
    if root_owner_id is None:
        raise RuntimeError(
            "Не найден корневой владелец Агентства W для VK Scout OAuth"
        )

    service_access_token = _env("VK_SERVICE_TOKEN")
    legacy_access_token = _env("VK_ACCESS_TOKEN")
    fallback_access_token = service_access_token or legacy_access_token
    service_mode = _env("VK_SCOUT_SERVICE_MODE").casefold() in {"1", "true", "yes", "on"}

    if service_mode and service_access_token:
        # Agency W deliberately abandoned the blocked legacy VK ID application.
        # In service mode never touch its stored refresh token again.
        scout_access_token = service_access_token
        os.environ["VK_SCOUT_ACCESS_TOKEN"] = service_access_token
        _log("VK Scout работает только через VK_SERVICE_TOKEN; legacy VK ID отключён")
    else:
        try:
            scout_access_token = get_valid_vk_scout_access_token(root_owner_id)
            os.environ["VK_SCOUT_ACCESS_TOKEN"] = scout_access_token
        except VKScoutOAuthError as exc:
            if fallback_access_token:
                scout_access_token = fallback_access_token
                os.environ["VK_SCOUT_ACCESS_TOKEN"] = fallback_access_token
                if service_access_token:
                    _log(
                        "VK Scout OAuth недоступен; использую VK_SERVICE_TOKEN приложения; "
                        f"причина: {exc}"
                    )
                else:
                    _log(
                        "VK Scout OAuth недоступен; использую резервный VK_ACCESS_TOKEN "
                        "из прежней Streamlit-схемы"
                    )
            else:
                _log(f"VK Scout OAuth: {exc}")
                scout_access_token = ""

    _log(f"VK_STAGE stage=core_load_start owners={len(member_ids)}")
    target_profiles = _load_target_profiles(member_ids)
    _log(f"VK_STAGE stage=core_load_done loaded={len(target_profiles)}")

    stats = {
        "members": len(member_ids),
        "active": 0,
        "source_owners": 0,
        "assignments_ready": 0,
        "analyzed": 0,
        "errors": 0,
    }

    daily_limit = _int_env("VK_SCOUT_DAILY_LIMIT", 5, 1, 5)
    analysis_limit = _int_env("VK_SCOUT_ANALYSIS_LIMIT", 30, 5, 100)
    min_score = _int_env("VK_SCOUT_MIN_SCORE", 50, 0, 100)

    for owner_id in member_ids:
        if owner_id not in confirmed_ids:
            continue
        stats["active"] += 1
        _log(f"VK_STAGE owner={owner_id} stage=owner_start")

        if not scout_access_token:
            _log(f"VK_STAGE owner={owner_id} stage=owner_skipped reason=vk_auth_unavailable")
            continue

        member = member_by_id[owner_id]
        member_code = str(member.get("member_code") or "").strip()

        try:
            sources = load_vk_sources(owner_id)
        except Exception as exc:
            stats["errors"] += 1
            _log(f"{owner_id}: не удалось прочитать источники VK: {exc}")
            continue

        if not sources:
            _log(f"VK_STAGE owner={owner_id} stage=owner_skipped reason=no_sources")
            continue
        stats["source_owners"] += 1
        _log(f"VK_STAGE owner={owner_id} stage=sources_loaded count={len(sources)}")

        target_profile = target_profiles.get(owner_id)
        if not target_profile:
            _log(f"{owner_id}: нет сохранённого живого портрета ЦА — VK-пятёрку не выдаю")
            continue

        try:
            # Выдача дневной пятёрки не зависит от доступности VK API:
            # сначала работаем с уже сохранённым пулом, и только при нехватке
            # обновляем источники. Это убирает 45-секундные таймауты из критического пути.
            prepared, analyzed_total, best_score = _score_until_daily_five(
                owner_id,
                member_code,
                target_profile,
                daily_limit=daily_limit,
                min_score=min_score,
                analysis_limit=analysis_limit,
                max_rounds=200,
            )
            stats["analyzed"] += analyzed_total
            scan_result = {"candidates_found": 0, "errors": []}

            if _needs_more_candidates(prepared, target_profile, daily_limit):
                try:
                    scan_result = scan_vk_sources(
                        owner_id,
                        per_source=1000,
                        max_sources=min(5, len(sources)),
                        include_active_context=True,
                        **({"expanded": True} if approved_for_owner(owner_id, target_profile) else {}),
                        **({"include_author_posts": True} if owner_id == 235805138 and target_profile.get("approved_marketing_core") else {}),
                    )
                    for scan_error in scan_result.get("errors") or []:
                        _log(f"{owner_id}: VK источник: {scan_error}")
                except Exception as scan_exc:
                    _log(
                        f"{owner_id}: VK API не ответил; продолжаю из сохранённого пула: "
                        f"{scan_exc}"
                    )
                    scan_result = {"candidates_found": 0, "errors": [str(scan_exc)]}

                if int(scan_result.get("candidates_found") or 0) > 0:
                    prepared2, analyzed2, best2 = _score_until_daily_five(
                        owner_id,
                        member_code,
                        target_profile,
                        daily_limit=daily_limit,
                        min_score=min_score,
                        analysis_limit=analysis_limit,
                        max_rounds=200,
                        priority_ids=[
                            int(x) for x in (scan_result.get("active_context_ids") or [])
                            if str(x).isdigit()
                        ],
                    )
                    prepared = prepared2
                    analyzed_total += analyzed2
                    stats["analyzed"] += analyzed2
                    if best2 is not None:
                        best_score = best2 if best_score is None else max(best_score, best2)

            _log(
                f"{owner_id}: Неония проверила VK-пул; "
                f"найдено_свежих={scan_result.get('candidates_found') or 0}, "
                f"активных_с_контекстом={scan_result.get('active_context_count') or 0}, "
                f"оценено={analyzed_total}, "
                f"лучший_балл={best_score}"
            )
        except VKScoutError as exc:
            text_error = str(exc).lower()
            if (
                "another ip address" in text_error
                or "другому ip" in text_error
            ):
                try:
                    scout_access_token = force_refresh_vk_scout_access_token(
                        root_owner_id
                    )
                    os.environ["VK_SCOUT_ACCESS_TOKEN"] = scout_access_token
                    scan_result = scan_vk_sources(
                        owner_id,
                        per_source=1000,
                        max_sources=min(5, len(sources)),
                        include_active_context=True,
                    )
                    prepared, analyzed_total, _ = _score_until_daily_five(
                        owner_id,
                        member_code,
                        target_profile,
                        daily_limit=daily_limit,
                        min_score=min_score,
                        analysis_limit=analysis_limit,
                    )
                    stats["analyzed"] += analyzed_total
                except Exception as retry_exc:
                    if fallback_access_token:
                        try:
                            scout_access_token = fallback_access_token
                            os.environ["VK_SCOUT_ACCESS_TOKEN"] = fallback_access_token
                            scan_result = scan_vk_sources(
                                owner_id,
                                per_source=1000,
                                max_sources=min(5, len(sources)),
                                include_active_context=True,
                            )
                            prepared, analyzed_total, _ = _score_until_daily_five(
                                owner_id,
                                member_code,
                                target_profile,
                                daily_limit=daily_limit,
                                min_score=min_score,
                                analysis_limit=analysis_limit,
                            )
                            stats["analyzed"] += analyzed_total
                            _log(
                                f"{owner_id}: VK Scout восстановлен через резервный "
                                + ("VK_SERVICE_TOKEN" if service_access_token else "VK_ACCESS_TOKEN")
                            )
                        except Exception as legacy_exc:
                            stats["errors"] += 1
                            _log(
                                f"{owner_id}: резервный VK_ACCESS_TOKEN тоже не сработал: "
                                f"{legacy_exc}"
                            )
                            continue
                    else:
                        stats["errors"] += 1
                        _log(f"{owner_id}: VK очередь после обновления токена: {retry_exc}")
                        continue
            else:
                stats["errors"] += 1
                _log(f"{owner_id}: {exc}")
                continue
        except (requests.RequestException, RuntimeError) as exc:
            stats["errors"] += 1
            _log(f"{owner_id}: {exc}")
            continue
        except Exception as exc:
            stats["errors"] += 1
            _log(f"{owner_id}: непредвиденная ошибка: {exc}")
            continue

        _log(f"VK_STAGE owner={owner_id} stage=owner_done count={prepared.get('count', 0)} complete={bool(prepared.get('complete'))} analyzed={analyzed_total}")
        if prepared.get("complete"):
            stats["assignments_ready"] += 1
        elif target_profile.get("marketing_passport_version") is not None:
            _log(
                f"{owner_id}: отклонение от цели {prepared.get('count') or 0}/{daily_limit}. "
                f"Проверено профилей: {analyzed_total}. Диагностика: {prepared.get('diagnostics') or {}}. "
                "Сверьте доступность и тематику источников. При исчерпании пула расширьте список "
                "профильных источников в пределах разрешённых лимитов."
            )

        name = str(member.get("first_name") or owner_id).strip()
        _log(
            f"{name} ({owner_id}): "
            f"{prepared.get('message') or 'VK-очередь обновлена'}"
        )

    _log(
        f"VK_STAGE stage=cycle_done elapsed_ms={int((time.monotonic()-cycle_started)*1000)} | цикл завершён | "
        + ", ".join(f"{key}={value}" for key, value in stats.items())
    )
    return stats


def worker_forever(poll_seconds: int | None = None) -> None:
    """Runs heavy VK Scout periodically and checks live comment threads more often."""
    if poll_seconds is None:
        poll_seconds = _int_env(
            "VK_SCOUT_POLL_SECONDS",
            21600,   # полный поиск кандидатов раз в 6 часов
            900,
            86400,
        )

    comment_poll_seconds = _int_env(
        "VK_COMMENT_POLL_SECONDS",
        300,      # живые ответы проверяем каждые 5 минут
        300,
        3600,
    )

    _log(
        f"worker запущен; поиск кандидатов каждые {int(poll_seconds)} сек.; "
        f"VK-диалоги каждые {int(comment_poll_seconds)} сек."
    )
    next_scout_at = 0.0

    while True:
        now_mono = time.monotonic()
        if now_mono >= next_scout_at:
            try:
                run_once()
            except Exception as exc:
                # VK Scout never takes down Neona/the whole Render worker.
                _log(f"цикл поиска кандидатов не выполнен: {exc}")
            next_scout_at = time.monotonic() + max(900, int(poll_seconds))

        try:
            comment_stats = watch_vk_comment_threads(
                ask_openai_fn=_ask_openai,
                auto_send=False,
                limit=100,
            )
            if comment_stats.get("replies") or comment_stats.get("ready") or comment_stats.get("errors"):
                _log(
                    "VK-диалоги | "
                    + ", ".join(f"{key}={value}" for key, value in comment_stats.items())
                )
        except Exception as exc:
            _log(f"проверка VK-диалогов не выполнена: {exc}")

        time.sleep(max(300, int(comment_poll_seconds)))


if __name__ == "__main__":
    worker_forever()
