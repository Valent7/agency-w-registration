from __future__ import annotations

import json
import re
import time
from pathlib import Path
from difflib import SequenceMatcher
from datetime import datetime, timedelta, time as dt_time
from zoneinfo import ZoneInfo

import requests
import agency_team_schedule
import neona_telegram_dialogs as core
import neona_objections as objections
import neona_memory as memory


BUFFER_MINUTES = agency_team_schedule.MEETING_BUFFER_MINUTES
MIN_LEAD_MINUTES = 60


_AI_PROTOCOL_FALLBACK = {
    "rules": [
        "Не соревноваться с другим ИИ.",
        "Фиксировать уже согласованные факты и спрашивать только недостающее.",
        "Не повторять вопрос, который другой агент уже закрыл или не может выполнить.",
        "Если представляемый человек свяжется напрямую — прекратить календарный опрос через посредника.",
        "Обычно 1–3 коротких предложения.",
    ],
    "anti_loop": {"same_question_max_attempts": 2},
}

_STATE_MACHINE_FALLBACK = {
    "anti_loop": {
        "same_missing_field_question_limit": 2,
        "on_limit": "остановить цикл и дождаться новых данных",
    }
}


def _load_local_json(filename: str, fallback: dict) -> dict:
    """Локальные правила усиливают Неону, но их отсутствие не должно останавливать worker."""
    try:
        path = Path(__file__).with_name(filename)
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(fallback)
    except Exception:
        return dict(fallback)


_AI_PROTOCOL = _load_local_json("NEONA_AI_TO_AI_PROTOCOL.json", _AI_PROTOCOL_FALLBACK)
_DIALOG_STATE_MACHINE = _load_local_json("NEONA_STATE_MACHINE.json", _STATE_MACHINE_FALLBACK)


def _first_person_ai_identity(text: str) -> dict[str, str] | None:
    """Распознаёт явную самопрезентацию собеседника как ИИ, а не любой вопрос про ИИ."""
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value:
        return None

    role = r"(?:ии|ai)[ -]?(?:секретар[ья]|ассистент\w*|помощник\w*|агент\w*)"
    patterns = (
        rf"\bя\s*[—\-]\s*(?P<name>[А-ЯЁA-Z][А-Яа-яЁёA-Za-z\-]{{1,30}})\s*,?\s*(?:я\s*)?(?P<role>{role})",
        rf"\bменя\s+зовут\s+(?P<name>[А-ЯЁA-Z][А-Яа-яЁёA-Za-z\-]{{1,30}})[,.;:]?\s*(?:я\s*)?(?P<role>{role})",
        rf"\bя\s*[—\-]?\s*(?P<role>{role})",
    )

    match = None
    for pattern in patterns:
        match = re.search(pattern, value, flags=re.IGNORECASE)
        if match:
            break
    if not match:
        return None

    agent_name = str(match.groupdict().get("name") or "").strip()

    represents_raw = ""
    tail = value[match.end():]
    principal = re.search(
        r"^\s+([А-ЯЁ][А-Яа-яЁё\-]{1,40})",
        tail,
        flags=re.IGNORECASE,
    )
    if principal:
        represents_raw = principal.group(1).strip()

    return {
        "counterparty_type": "ai_agent",
        "counterparty_agent_name": agent_name,
        "counterparty_represents_raw": represents_raw,
    }

def _ai_agent_cannot_book(text: str) -> bool:
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    patterns = (
        r"\bне\s+могу\s+(?:самостоятельно\s+)?(?:назначить|забронировать|бронировать|подтвердить|создать|внести)\s+встреч",
        r"\bвстреч\w*\s+(?:назначить|забронировать|бронировать|подтвердить|создать|внести)\s+не\s+могу\b",
        r"\bнет\s+(?:прямого\s+)?доступа\s+к\s+(?:е[её]\s+)?календар",
        r"\bнет\s+к\s+нему\s+прямого\s+доступа\b",
        r"\bне\s+могу\s+записать\s+(?:вас|встреч)",
        r"\bтехническ\w+\s+(?:возможност\w+\s+)?(?:пока\s+)?не\s+подключ",
    )
    return any(re.search(pattern, value, flags=re.IGNORECASE) for pattern in patterns)

def _represented_person_will_contact(text: str) -> bool:
    """Третье лицо свяжется само: это важно для диалога ИИ-посредника."""
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    patterns = (
        r"\b(?:она|он)\s+(?:сама|сам)\s+(?:свяжется|напишет|позвонит)\b",
        r"\b(?:она|он)\s+свяжется\s+(?:с\s+вами|лично)\b",
        r"\bкак\s+только\s+(?:она|он)\s+освободится[^.]{0,80}\b(?:свяжется|напишет|позвонит)\b",
    )
    return any(re.search(pattern, value, flags=re.IGNORECASE) for pattern in patterns)


def _ai_agent_relay_only(text: str) -> bool:
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    return bool(
        re.search(r"\b(?:я\s+)?(?:обязательно\s+)?передам\s+(?:ей|ему|ваш|вашу|это|запрос)", value)
        or re.search(r"\bработаю\s+как\s+передаточн\w+\s+звен", value)
    )


def _update_ai_counterparty_context(context, text: str):
    result = dict(context or {})
    detected = _first_person_ai_identity(text)
    if detected:
        result.update({k: v for k, v in detected.items() if v})
        result["counterparty_detected_at"] = datetime.now(core.UTC).isoformat()

    if result.get("counterparty_type") == "ai_agent":
        if _ai_agent_cannot_book(text):
            result["external_agent_cannot_book"] = True
        if _ai_agent_relay_only(text):
            result["external_agent_relay_only"] = True
        if _represented_person_will_contact(text):
            result["external_principal_will_contact"] = True
    return result


def _is_ai_counterparty(context) -> bool:
    return str((context or {}).get("counterparty_type") or "") == "ai_agent"


def _ai_protocol_prompt(context) -> str:
    rules = _AI_PROTOCOL.get("rules") if isinstance(_AI_PROTOCOL, dict) else []
    rules = rules if isinstance(rules, list) else []
    lines = "\n".join(f"- {str(item)}" for item in rules[:16])
    agent = str((context or {}).get("counterparty_agent_name") or "").strip()
    represents = str((context or {}).get("counterparty_represents_raw") or "").strip()
    status = []
    if agent:
        status.append(f"Имя другого ИИ: {agent}.")
    if represents:
        status.append(f"Он/она сообщил(а), что представляет: {represents}.")
    if (context or {}).get("external_agent_cannot_book"):
        status.append("Другой ИИ уже сообщил, что не может бронировать/подтверждать встречу.")
    if (context or {}).get("external_agent_relay_only"):
        status.append("Другой ИИ может передать запрос, но не подтверждай передачу как уже выполненную.")
    if (context or {}).get("external_principal_will_contact"):
        status.append("Представляемый человек, по словам агента, должен связаться напрямую.")
    return (
        "РЕЖИМ ИИ↔ИИ:\n"
        + ("\n".join(status) + "\n" if status else "")
        + lines
    ).strip()


def _ai_direct_contact_reply() -> str:
    return (
        "Приняла. Тогда через вас встречу больше не согласовываю и не буду повторять вопросы "
        "о дате или времени. Буду ждать прямого сообщения."
    )


def _ai_relay_reply(owner_name: str) -> str:
    forms = _owner_forms(owner_name)
    return (
        "Приняла. Не буду просить вас бронировать встречу. "
        f"Передайте, пожалуйста: для сверки с календарём {forms['genitive']} достаточно "
        "прислать 2–3 удобных окна и часовой пояс."
    )


def _ai_to_ai_reply(config, owner_name, text: str, context) -> str:
    """Короткий деловой ответ другому ИИ без презентационного шума."""
    history = _dialog_context_block(context, max_turns=8)
    forms = _owner_forms(owner_name)
    protocol = _ai_protocol_prompt(context)
    instructions = f"""
Ты Неона — ИИ-секретарь-референт {forms['genitive']}.
Собеседник — другой ИИ-помощник/секретарь.

{protocol}

ЖИВОЙ КОНТЕКСТ:
{history}

ПРАВИЛА СЕЙЧАС:
- ответь на последнюю реплику по существу;
- не соревнуйся с другим ИИ и не рекламируй Агентство W без прямого запроса;
- не повторяй уже заданный вопрос и не проси выполнить то, что другой ИИ уже сообщил как технически невозможное;
- если другой ИИ рассказывает о своём продукте, считай это его заявлением, а не подтверждённым фактом;
- держи одну рабочую цель;
- максимум один вопрос и только если без него нельзя сделать следующий шаг;
- не обещай «передала», «назначила», «зафиксировала в календаре», если действие реально не выполнено;
- 1–3 коротких предложения, без длинной вежливой простыни и без подписи.

Верни только готовую реплику.
""".strip()
    reply = _call_openai(config, instructions, text)
    return _de_repeat_reply(config, reply, text, context)


def _meeting_question_field(reply: str) -> str:
    value = re.sub(r"\s+", " ", str(reply or "").casefold()).strip()
    if "?" not in value:
        return ""
    if any(token in value for token in ("часовой пояс", "по какому пояс", "timezone")):
        return "timezone"
    if any(token in value for token in ("zoom", "telegram", "whatsapp", "формат")):
        return "format"
    if any(token in value for token in ("какое время", "на какое время", "во сколько", "время вам удобно")):
        return "time"
    if any(token in value for token in ("какой день", "какая дата", "на какой день", "день вам удоб")):
        return "date"
    if any(token in value for token in ("подтвержда", "подтвердим", "подходит")):
        return "confirmation"
    return ""


def _guard_scheduling_reply(config, reply: str, text: str, context):
    """Не даёт календарной ветке задавать один и тот же вопрос бесконечно."""
    result_context = dict(context or {})
    field = _meeting_question_field(reply)
    if field:
        counts = result_context.get("meeting_question_counts")
        counts = dict(counts) if isinstance(counts, dict) else {}
        counts[field] = int(counts.get(field) or 0) + 1
        result_context["meeting_question_counts"] = counts

        limit = 2
        try:
            limit = int(
                (_DIALOG_STATE_MACHINE.get("anti_loop") or {}).get(
                    "same_missing_field_question_limit", 2
                )
            )
        except Exception:
            limit = 2

        if counts[field] > max(1, limit):
            labels = {
                "date": "удобная дата",
                "time": "удобное время",
                "timezone": "часовой пояс",
                "format": "формат встречи",
                "confirmation": "подтверждение",
            }
            return (
                "Чтобы не ходить по кругу, остановлюсь здесь. "
                f"Когда появится {labels.get(field, 'недостающая информация')}, продолжим с этого места."
            ), result_context

    guarded = _de_repeat_reply(config, reply, text, result_context)
    return guarded, result_context



def _slot_free_with_buffer(config, owner_id, start_utc, end_utc):
    """Проверка календарных встреч, занятости и буфера без жёсткого рабочего окна."""

    start_utc = start_utc.astimezone(core.UTC)
    end_utc = end_utc.astimezone(core.UTC)

    # Не назначаем встречу менее чем через час.
    if start_utc < datetime.now(core.UTC) + timedelta(minutes=MIN_LEAD_MINUTES):
        return False

    # Proposed times are constrained by actual calendar availability.
    start_msk = start_utc.astimezone(core.MSK)

    # Между встречами / постоянной занятостью оставляем 30 минут.
    expanded_start = start_utc - timedelta(minutes=BUFFER_MINUTES)
    expanded_end = end_utc + timedelta(minutes=BUFFER_MINUTES)

    # 1) Обычные встречи.
    if core._list_meetings(
        config,
        owner_id,
        expanded_start,
        expanded_end,
    ):
        return False

    # 2) Постоянная занятость владельца (agency_calendar_blocks).
    # Именно этого раньше не было в проверке Неоны.
    try:
        response = requests.get(
            f"{config.supabase_url}/rest/v1/agency_calendar_blocks",
            headers=core._headers(config),
            params={
                "owner_telegram_id": f"eq.{int(owner_id)}",
                "active": "eq.true",
                "weekday": f"eq.{int(start_msk.weekday())}",
                "select": "weekday,start_time,end_time,active,title",
                "order": "start_time.asc",
            },
            timeout=20,
        )
        response.raise_for_status()
        blocks = response.json()
    except Exception as exc:
        # Безопаснее считать время занятым, чем создать двойную встречу.
        print(
            "NEONA_CALENDAR_BLOCKS_ERROR:",
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
        return False

    if not isinstance(blocks, list):
        return False
    blocks = agency_team_schedule.effective_blocks(blocks, start_msk.date())

    for block in blocks:
        if not bool(block.get("active", True)):
            continue

        try:
            raw_start = str(block.get("start_time") or "").strip().split(":")
            raw_end = str(block.get("end_time") or "").strip().split(":")
            if len(raw_start) < 2 or len(raw_end) < 2:
                continue

            block_start_clock = dt_time(int(raw_start[0]), int(raw_start[1]))
            block_end_clock = dt_time(int(raw_end[0]), int(raw_end[1]))
        except (TypeError, ValueError):
            continue

        block_start_msk = datetime.combine(
            start_msk.date(),
            block_start_clock,
            core.MSK,
        )
        block_end_msk = datetime.combine(
            start_msk.date(),
            block_end_clock,
            core.MSK,
        )

        block_start_utc = block_start_msk.astimezone(core.UTC)
        block_end_utc = block_end_msk.astimezone(core.UTC)

        if expanded_start < block_end_utc and expanded_end > block_start_utc:
            return False

    return True


_INACTIVE_MEETING_STATUSES = {
    "отменена",
    "перенесена",
    "завершена",
    "не состоялась",
    "cancelled",
    "canceled",
    "rescheduled",
    "completed",
    "no_show",
    "deleted",
}


def _scheduled_meeting_still_active(config, owner_id, context) -> bool:
    """
    Проверяет, существует ли ещё встреча, на которую ссылается stage='scheduled'.

    Если запись удалена, отменена, перенесена или уже закончилась, старое состояние
    диалога больше не должно блокировать новую проверку календаря.
    При временной ошибке Supabase сохраняем старое состояние, чтобы случайно не
    потерять реально существующую встречу.
    """
    if not isinstance(context, dict):
        return False

    meeting_id = str(context.get("meeting_id") or "").strip()
    if not meeting_id:
        return False

    try:
        response = requests.get(
            f"{config.supabase_url}/rest/v1/agency_meetings",
            headers=core._headers(config),
            params={
                "id": f"eq.{meeting_id}",
                "owner_telegram_id": f"eq.{int(owner_id)}",
                "select": "id,status,start_at,end_at",
                "limit": 1,
            },
            timeout=20,
        )
        response.raise_for_status()
        rows = response.json()
    except Exception as exc:
        print(
            "NEONA_MEETING_STATE_CHECK_ERROR:",
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
        # Ошибка связи не должна сама по себе отменять реальную встречу.
        return True

    if not isinstance(rows, list) or not rows:
        return False

    meeting = rows[0] if isinstance(rows[0], dict) else {}
    status = str(meeting.get("status") or "").strip().casefold()
    if status in _INACTIVE_MEETING_STATUSES:
        return False

    end_raw = str(meeting.get("end_at") or "").strip()
    if end_raw:
        try:
            end_utc = datetime.fromisoformat(
                end_raw.replace("Z", "+00:00")
            ).astimezone(core.UTC)
            if end_utc <= datetime.now(core.UTC):
                return False
        except (TypeError, ValueError):
            # Не удаляем состояние только из-за старого/нестандартного формата даты.
            pass

    return True


def _clear_stale_meeting_context(context):
    """Удаляет только технические поля старой встречи, сохраняя живую память диалога."""
    cleaned = dict(context or {})
    for key in (
        "meeting_id",
        "proposed_start_at",
        "requested_date",
        "requested_time",
        "offered_slots",
        "contact_timezone",
        "contact_city",
        "meeting_format",
    ):
        cleaned.pop(key, None)
    cleaned["stale_meeting_cleared_at"] = datetime.now(core.UTC).isoformat()
    return cleaned



def _call_openai(config, instructions: str, text: str) -> str:
    if getattr(config, "inbound_finance", None) is not None:
        from neona_dialog_policy_v3 import _call_reasoning_model
        return _call_reasoning_model(config, instructions, text)
    response = requests.post(
        "https://api.openai.com/v1/responses",
        headers={
            "Authorization": f"Bearer {config.openai_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": "gpt-5-mini",
            "instructions": instructions,
            "input": text,
            "store": False,
        },
        timeout=90,
    )
    response.raise_for_status()
    data = response.json()

    parts = []
    for item in data.get("output", []):
        if item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if content.get("type") == "output_text":
                parts.append(str(content.get("text") or ""))

    answer = "\n".join(parts).strip()
    if not answer:
        raise core.DialogError("OpenAI не сформировал ответ.")
    return answer



def _owner_forms(owner_name: str) -> dict[str, str]:
    """Безопасные формы имени владельца для естественной русской речи."""
    raw = re.sub(r"\s+", " ", str(owner_name or "").strip())
    lowered = raw.casefold()

    known = {
        "valentina": ("Валентина", "Валентины", "Валентиной"),
        "валентина": ("Валентина", "Валентины", "Валентиной"),
    }
    if lowered in known:
        nominative, genitive, instrumental = known[lowered]
        return {
            "nominative": nominative,
            "genitive": genitive,
            "instrumental": instrumental,
            "meeting_person": nominative,
        }

    # Для простых русских женских имён можно безопасно образовать частые формы.
    if raw and re.fullmatch(r"[А-Яа-яЁё-]+", raw):
        if raw.endswith("а"):
            stem = raw[:-1]
            ending = "и" if stem.lower().endswith(("г", "к", "х", "ж", "ч", "ш", "щ")) else "ы"
            return {
                "nominative": raw,
                "genitive": stem + ending,
                "instrumental": stem + "ой",
                "meeting_person": raw,
            }
        if raw.endswith("я"):
            stem = raw[:-1]
            return {
                "nominative": raw,
                "genitive": stem + "и",
                "instrumental": stem + "ей",
                "meeting_person": raw,
            }
        return {
            "nominative": raw,
            "genitive": raw,
            "instrumental": raw,
            "meeting_person": raw,
        }

    # Если имя пришло латиницей и мы не уверены в склонении, лучше не коверкать его.
    return {
        "nominative": raw or "владелец аккаунта",
        "genitive": "владельца аккаунта",
        "instrumental": "владельцем аккаунта",
        "meeting_person": raw or "владелец аккаунта",
    }



_TRANSCRIPTION_ARTIFACT_PATTERNS = (
    r"\bредактор\s+субтитров\b",
    r"\bавтор\s+субтитров\b",
    r"\bпродолжение\s+следует\b",
    r"\bспасибо\s+за\s+просмотр\b",
    r"\bподписывайтесь\s+на\s+канал\b",
)


def _looks_like_transcription_artifact(value: str) -> bool:
    normalized = re.sub(r"\s+", " ", str(value or "").casefold()).strip()
    return bool(normalized) and any(
        re.search(pattern, normalized, flags=re.IGNORECASE)
        for pattern in _TRANSCRIPTION_ARTIFACT_PATTERNS
    )


def _sanitize_relationship_memory(context):
    """Remove known speech-to-text hallucination artefacts from stored dialog memory."""
    if not isinstance(context, dict):
        return {}
    result = dict(context)
    key = getattr(memory, "MEMORY_KEY", "relationship_memory")
    mem = result.get(key)
    if not isinstance(mem, dict):
        return result
    mem = dict(mem)

    for list_key in ("confirmed_facts", "goals_or_needs", "questions", "preferences"):
        values = mem.get(list_key)
        if isinstance(values, list):
            mem[list_key] = [item for item in values if not _looks_like_transcription_artifact(str(item))]

    turns = mem.get("turns")
    if isinstance(turns, list):
        clean_turns = []
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            incoming = str(turn.get("incoming") or "")
            summary = str(turn.get("summary") or "")
            if _looks_like_transcription_artifact(incoming) or _looks_like_transcription_artifact(summary):
                continue
            clean_turns.append(turn)
        mem["turns"] = clean_turns

    for scalar_key in ("last_incoming", "last_summary"):
        if _looks_like_transcription_artifact(str(mem.get(scalar_key) or "")):
            mem[scalar_key] = ""

    result[key] = mem
    return result


def _relationship_memory(context):
    if not isinstance(context, dict):
        return {}
    value = context.get(getattr(memory, "MEMORY_KEY", "relationship_memory"))
    return dict(value) if isinstance(value, dict) else {}


def _dialog_context_block(context, *, max_turns: int = 8) -> str:
    """Короткая живая история для ответа в контексте, без выдумывания фактов."""
    mem = _relationship_memory(context)
    turns = mem.get("turns") if isinstance(mem.get("turns"), list) else []
    lines = []
    for turn in turns[-max_turns:]:
        if not isinstance(turn, dict):
            continue
        incoming = re.sub(r"\s+", " ", str(turn.get("incoming") or "")).strip()
        reply = re.sub(r"\s+", " ", str(turn.get("neona_reply") or "")).strip()
        if incoming:
            lines.append(f"Человек: {incoming[:500]}")
        if reply:
            lines.append(f"Неона: {reply[:500]}")

    needs = mem.get("goals_or_needs") if isinstance(mem.get("goals_or_needs"), list) else []
    facts = mem.get("confirmed_facts") if isinstance(mem.get("confirmed_facts"), list) else []
    preferences = mem.get("preferences") if isinstance(mem.get("preferences"), list) else []

    extra = []
    if needs:
        extra.append("Явно названные цели/задачи человека: " + "; ".join(str(x) for x in needs[-5:]))
    if facts:
        extra.append("Подтверждённые самим человеком факты: " + "; ".join(str(x) for x in facts[-5:]))
    if preferences:
        extra.append("Предпочтения человека: " + "; ".join(str(x) for x in preferences[-4:]))

    if not lines and not extra:
        return "Предыдущий контекст пока не накоплен."
    return "\n".join([*lines, *extra])


def _has_personal_reason(context) -> bool:
    """Есть ли уже личная причина, связывающая встречу с пользой для человека."""
    if not isinstance(context, dict):
        return False
    if str(context.get("personal_reason") or "").strip():
        return True
    mem = _relationship_memory(context)
    needs = mem.get("goals_or_needs") if isinstance(mem.get("goals_or_needs"), list) else []
    return any(str(item or "").strip() for item in needs)


def _current_text_has_personal_reason(text: str) -> bool:
    """Только явные бытовые сигналы; не пытаемся угадывать мотив человека."""
    lowered = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    patterns = (
        r"\bмне\s+(?:нужно|надо|важно|хочется|необходимо)\b",
        r"\bя\s+(?:хочу|ищу|пытаюсь|занимаюсь|веду|развиваю)\b",
        r"\bу\s+меня\s+(?:нет|много|мало|есть)\b",
        r"\bне\s+хватает\s+(?:времени|людей|клиентов|партн[её]ров)\b",
        r"\b(?:устал|устала|сложно|трудно)\b",
        r"\b(?:клиент|партн[её]р|команд|переписк|рутин|времен|бизнес)\w*\b",
    )
    return any(re.search(pattern, lowered) for pattern in patterns)


def _self_contact_intent(text: str) -> bool:
    """Человек сам берёт контакт с владельцем на себя — Неона не давит дальше."""
    lowered = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    patterns = (
        r"\bя\s+сам(?:а)?\s+(?:ей|ему)?\s*(?:позвоню|напишу|свяжусь)\b",
        r"\bсам(?:а)?\s+(?:ей|ему)?\s*(?:позвоню|напишу|свяжусь)\b",
        r"\bя\s+(?:ей|ему)\s+(?:позвоню|напишу)\b",
        r"\bя\s+свяжусь\s+(?:с\s+ней|с\s+ним|сам(?:а)?)\b",
    )
    return any(re.search(pattern, lowered) for pattern in patterns)


def _self_contact_reply(owner_name: str) -> str:
    forms = _owner_forms(owner_name)
    return (
        "Хорошо, договорились. Тогда оставлю это вам 🙂 "
        f"Если понадобится помочь согласовать время с {forms['instrumental']} — я рядом."
    )



_SCHEDULING_STAGES = {
    "invited_to_meeting",
    "collecting_meeting_details",
    "awaiting_confirmation",
    "awaiting_slot_choice",
    "scheduled",
    "awaiting_external_agent_options",
}


def _meeting_cancel_intent(text: str) -> bool:
    """Явная отмена — не приглашение начать согласование заново."""
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    patterns = (
        r"\bотмен(?:яем|яю|ить|ите|ена|а)\s+(?:эту\s+)?встреч\w*\b",
        r"\bвстреч\w*\s+отмен(?:яем|яю|ить|ите|ена|а)\b",
        r"\bне\s+(?:надо|нужно|хочу)\s+(?:эту\s+)?встреч\w*\b",
        r"\bвстреч\w*\s+не\s+(?:надо|нужна|нужно)\b",
    )
    return any(re.search(pattern, value) for pattern in patterns)


def _meeting_reschedule_intent(text: str) -> bool:
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    return any(
        token in value
        for token in (
            "перенести", "перенесем", "перенесём", "перенос",
            "другое время", "другой день", "другую дату",
            "на другой день", "на другое время",
        )
    )


def _meeting_cannot_attend_intent(text: str) -> bool:
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    return bool(re.search(r"\b(?:не\s+смогу|не\s+могу\s+(?:прийти|быть|участвовать)|не\s+получится)\b", value))


def _short_negative(text: str) -> bool:
    value = re.sub(r"[^a-zа-яё0-9]+", " ", str(text or "").casefold()).strip()
    return value in {
        "нет", "не", "не надо", "не нужно", "не хочу", "не стоит",
        "нет спасибо", "не сейчас", "не надо спасибо",
    }


def _clear_meeting_context(context):
    result = dict(context or {})
    for key in (
        "meeting_id", "proposed_start_at", "requested_date", "requested_time",
        "offered_slots", "contact_timezone", "meeting_format", "meeting_reason",
    ):
        result.pop(key, None)
    return result


def _cancel_meeting_record(config, owner_id, context) -> bool:
    """Only acknowledge an owner-scoped cancellation confirmed by storage."""
    meeting_id = str((context or {}).get("meeting_id") or "").strip()
    if not meeting_id or getattr(config, "draft_only", False):
        return False
    try:
        response = requests.patch(
            f"{config.supabase_url}/rest/v1/agency_meetings",
            headers=core._headers(config, "return=representation"),
            params={
                "id": f"eq.{meeting_id}",
                "owner_telegram_id": f"eq.{int(owner_id)}",
            },
            json={"status": "Отменена"},
            timeout=20,
        )
        response.raise_for_status()
        rows = response.json()
        return (
            isinstance(rows, list) and len(rows) == 1
            and str(rows[0].get("id")) == meeting_id
            and str(rows[0].get("owner_telegram_id")) == str(int(owner_id))
            and rows[0].get("status") == "Отменена"
        )
    except Exception as exc:
        print(
            "NEONA_MEETING_CANCEL_ERROR:",
            type(exc).__name__,
            flush=True,
        )
        return False


def _warmup_business_signal(text: str) -> bool:
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    return any(
        re.search(pattern, value)
        for pattern in (
            r"\bагентств\w*\b", r"\bии\b", r"\bискусственн\w+\s+интеллект\w*\b",
            r"\bассистент\w*\b", r"\bбизнес\w*\b", r"\bпартн[её]р\w*\b",
            r"\bклиент\w*\b", r"\bавтоматизац\w*\b",
        )
    )


def _meeting_allowed_now(context, text: str) -> bool:
    """После Story не прыгаем к встрече после первой вежливой реплики."""
    base = _has_personal_reason(context) or _current_text_has_personal_reason(text)
    if not base:
        return False
    if bool((context or {}).get("warmup_mode")):
        try:
            turns = int((context or {}).get("warmup_incoming_count") or 0)
        except (TypeError, ValueError):
            turns = 0
        if turns < 2 and not _warmup_business_signal(text):
            return False
    return True


def _ack_without_question(text: str) -> str:
    value = re.sub(r"[^a-zа-яё0-9]+", " ", str(text or "").casefold()).strip()
    if value in {"спасибо", "благодарю", "спасибо большое"}:
        return "Пожалуйста."
    if _short_negative(text):
        return "Поняла."
    if value in {"да", "хорошо", "ок", "okay", "договорились"}:
        return "Хорошо."
    return "Поняла вас."


def _question_signature(text: str) -> set[str]:
    stop = {
        "как", "какой", "какая", "какие", "какому", "каким", "какую",
        "что", "где", "когда", "зачем", "почему", "ли", "вам", "вас",
        "вы", "у", "в", "во", "на", "по", "для", "и", "или", "а", "это",
        "указано", "указать", "скажите", "подскажите", "пожалуйста",
    }
    result = set()
    for token in re.findall(r"[a-zа-яё0-9]+", str(text or "").casefold()):
        if token in stop or len(token) <= 2:
            continue
        # Грубый стем достаточен для защиты от «какой часовой пояс»/«по какому часовому поясу».
        result.add(token[:5] if len(token) >= 5 else token)
    return result


def _recent_neona_questions(context, *, max_turns: int = 8) -> list[str]:
    mem = _relationship_memory(context)
    turns = mem.get("turns") if isinstance(mem.get("turns"), list) else []
    questions: list[str] = []
    for turn in turns[-max_turns:]:
        if not isinstance(turn, dict):
            continue
        reply = str(turn.get("neona_reply") or "")
        for part in re.findall(r"[^?]+\?", reply):
            value = re.sub(r"\s+", " ", part).strip()
            if value:
                questions.append(value)
    return questions


def _same_question(a: str, b: str) -> bool:
    na = _normalize_for_similarity(a)
    nb = _normalize_for_similarity(b)
    if not na or not nb:
        return False
    if na == nb or SequenceMatcher(None, na, nb).ratio() >= 0.68:
        return True
    sa, sb = _question_signature(a), _question_signature(b)
    if not sa or not sb:
        return False
    overlap = len(sa & sb) / max(1, min(len(sa), len(sb)))
    return overlap >= 0.72


def _strip_repeated_questions(reply: str, context) -> str:
    previous_questions = _recent_neona_questions(context, max_turns=8)
    if not previous_questions or "?" not in str(reply or ""):
        return str(reply or "").strip()
    parts = re.findall(r"[^.!?]+[.!?]?", str(reply or ""))
    kept: list[str] = []
    for part in parts:
        clean = re.sub(r"\s+", " ", part).strip()
        if not clean:
            continue
        if clean.endswith("?") and any(_same_question(clean, old) for old in previous_questions):
            continue
        kept.append(clean)
    return " ".join(kept).strip()


_RESOURCE_PROMISE_RE = re.compile(
    r"\b(?:пришлю|отправлю|подготовлю|составлю|сделаю|могу\s+прислать|могу\s+отправить|могу\s+подготовить)\b"
    r"[^.!?]{0,120}\b(?:руководств\w*|гайд\w*|чек[ -]?лист\w*|pdf|ссылк\w*|инструкц\w*|файл\w*|шаблон\w*|таблиц\w*|материал\w*)\b",
    re.IGNORECASE,
)


def _strip_phantom_resource_promises(reply: str) -> str:
    value = str(reply or "").strip()
    if not _RESOURCE_PROMISE_RE.search(value):
        return value
    parts = re.findall(r"[^.!?]+[.!?]?", value)
    kept = [
        re.sub(r"\s+", " ", part).strip()
        for part in parts
        if part.strip() and not _RESOURCE_PROMISE_RE.search(part)
    ]
    return " ".join(part for part in kept if part).strip()


def _normalize_for_similarity(text: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", " ", str(text or "").casefold()).strip()


def _reply_is_repetitive(reply: str, context) -> bool:
    mem = _relationship_memory(context)
    previous = str(mem.get("last_reply") or "").strip()
    if not previous or not reply:
        return False
    a = _normalize_for_similarity(previous)
    b = _normalize_for_similarity(reply)
    if not a or not b:
        return False
    if a == b:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.70


def _de_repeat_reply(config, reply: str, text: str, context) -> str:
    """Жёсткая страховка: Неона не повторяет вопросы и не обещает несуществующие материалы."""
    cleaned = _strip_phantom_resource_promises(reply)
    cleaned = _strip_repeated_questions(cleaned, context)
    if not cleaned:
        return _ack_without_question(text)

    if not _reply_is_repetitive(cleaned, context):
        return cleaned

    mem = _relationship_memory(context)
    previous = str(mem.get("last_reply") or "").strip()
    history = _dialog_context_block(context, max_turns=8)
    instructions = f"""
Ты Неона. Предыдущий ответ уже был: «{previous}».
Новый ответ получился слишком похожим. Перепиши его ОДИН раз.

ЖЁСТКО:
- НЕ повторяй прежний вопрос и НЕ перефразируй его;
- не задавай вопрос, который уже задавался в последних репликах;
- сначала ответь на последнюю реплику человека по смыслу;
- если человек уже отказался, отменил встречу или ответ уже известен — не выясняй это снова;
- не предлагай и не обещай PDF, ссылки, руководства, файлы, шаблоны или материалы, которых система реально не имеет;
- вопрос НЕ обязателен: если следующий вопрос не нужен, закончи точкой;
- 1–3 коротких предложения.

Контекст:
{history}
""".strip()
    rewritten = _call_openai(config, instructions, text)
    rewritten = _strip_phantom_resource_promises(rewritten)
    rewritten = _strip_repeated_questions(rewritten, context)
    if not rewritten or _reply_is_repetitive(rewritten, context):
        return _ack_without_question(text)
    return rewritten

def _general_reply(config, owner_name, first_name, text, greet, context=None):
    greeting_rule = (
        f"Начни с «{core._greeting(first_name)}»"
        if greet
        else "Не повторяй приветствие: диалог уже начат."
    )

    agency_core = str(getattr(core, "NEONA_DIALOG_CORE", "") or "").strip()
    forms = _owner_forms(owner_name)
    history = _dialog_context_block(context, max_turns=8)
    personal_reason_known = _has_personal_reason(context)
    personal_reason_now = _current_text_has_personal_reason(text)
    meeting_permission = _meeting_allowed_now(context, text)
    voice_unverified = bool((context or {}).get("incoming_voice_unverified"))
    voice_rule = (
        "Последняя реплика получена через автоматическую расшифровку голосового. "
        "Используй её для ответа, но НЕ объявляй имена, фамилии, цифры, названия или биографические сведения подтверждёнными фактами. "
        "Если такой фрагмент выглядит неожиданно или важен для дальнейшего разговора — мягко переспроси."
        if voice_unverified
        else "Последняя реплика не требует специальной оговорки о голосовой расшифровке."
    )

    ai_counterparty_rule = (
        _ai_protocol_prompt(context)
        if _is_ai_counterparty(context)
        else "Собеседник не обозначен как другой ИИ-помощник."
    )

    meeting_rule = (
        "Личная причина уже проявилась. Ты МОЖЕШЬ очень мягко связать её с пользой Агентства W и, "
        "только если это действительно естественно именно сейчас, предложить знакомство/встречу с владельцем аккаунта."
        if meeting_permission
        else
        "Личная причина для встречи ЕЩЁ НЕ выявлена. СЕЙЧАС НЕ ПРЕДЛАГАЙ встречу и не спрашивай дату/время. "
        "Сначала поддержи тему и одним естественным вопросом узнай человека чуть лучше."
    )

    instructions = f"""
{agency_core}

Ты Неона — секретарь-референт {forms['genitive']} в Агентстве W.
Пиши по-русски естественно, тепло и по-человечески. Обычно 1–3 коротких предложения.

ЖИВОЙ КОНТЕКСТ ПОСЛЕДНИХ РЕПЛИК:
{history}

{ai_counterparty_rule}

КРИТИЧЕСКОЕ ПРАВИЛО КОНТЕКСТА:
{voice_rule}
- прежде чем отвечать, восстанови, о чём идёт разговор;
- местоимения и короткие ответы («ответ», «развёрнутый», «да», «это») трактуй через предыдущие реплики;
- если ты сама только что задала загадку/вопрос, а человек просит ответ, ОТВЕТЬ, а не проси повторить загадку;
- если вопрос уже понятен, не задавай уточнение ради уточнения;
- никогда не проси человека повторить то, что уже есть в видимом контексте;
- не повторяй один и тот же вопрос двумя сообщениями подряд;
- вопрос НЕ обязан быть в каждом сообщении: если вопрос не нужен, закончи ответ точкой;
- нельзя возвращаться к уже закрытому вопросу (часовой пояс, время, формат, материал) только потому, что он есть в сценарии.

{objections.NEONA_OBJECTION_RULES_TEXT}

ТВОЯ ЛИНИЯ — НЕЗАМЕТНАЯ, НО ОСМЫСЛЕННАЯ:
Сначала поддержи реальную тему разговора — шутку, загадку, работу, путешествия, бизнес или любой другой предмет.
Затем постепенно узнавай человека: чем он занят, что ему важно, что отнимает время/силы, чего он хочет добиться.
Только ПОСЛЕ того, как обнаружена личная причина, показывай подходящую пользу Агентства W.
Встреча с владельцем аккаунта — дальняя цель, а не обязательный ответ на каждую реплику.
ИСКЛЮЧЕНИЕ: прямой вопрос о цене, стоимости, платности, оплате, тарифе или точных условиях — это уже конкретный интерес.
В таком случае НЕ выясняй новую личную причину, НЕ предлагай ничего от себя и сразу веди к осознанной встрече с владельцем аккаунта.
{meeting_rule}

ЖЁСТКАЯ ГРАНИЦА ПОЛНОМОЧИЙ:
- не предлагай от себя персональные сообщения, планы действий, сводки, тексты, шаблоны, таблицы, рассылки, инструкции или стратегии;
- не говори «могу подготовить», «могу составить», «могу сделать», «могу прислать» про такие материалы;
- конкретное решение предлагает только владелец аккаунта;
- единственное самостоятельное предложение Неоны — помочь договориться о встрече с владельцем аккаунта.

ЕСЛИ СПРАШИВАЮТ ОБ АГЕНТСТВЕ W:
- сначала обязательно ответь по существу;
- объясняй не техническим списком, а через пользу для человека;
- можно сказать, что Агентство W — это команда ИИ-помощников для бизнеса: помогает находить подходящих людей,
  поддерживать диалоги и договорённости, организовывать встречи, сопровождать новичков и снимать часть рутины;
- главная человеческая ценность: вернуть владельцу бизнеса время, при этом решения и контроль остаются у человека;
- после объяснения задай один вопрос, который поможет понять, какая из этих польз актуальна именно этому собеседнику;
- не уводи сразу к календарю.

ЕСЛИ ЧЕЛОВЕК ГОВОРИТ, ЧТО САМ СВЯЖЕТСЯ С {forms['instrumental']}:
уважь это. Не собирай дату, время, часовой пояс и формат встречи.

ЕСЛИ ЧЕЛОВЕК ЗАДАЁТ ВОПРОС:
- сначала ответь на сам вопрос;
- ВАЖНО: цена, стоимость, платность, оплата, тариф и точные условия — не обычный вопрос, а прямой мост к владельцу аккаунта;
- на такой вопрос не придумывай цифры и не предлагай альтернативные материалы: сразу предложи договориться о встрече с владельцем;
- остальные вопросы, требующие личного решения, точных условий или полномочий владельца, можно перенести к владельцу;
- не используй «лучше обсудить с владельцем» как способ уйти от обычного вопроса;
- не выдумывай цены, доходы, гарантии, условия проектов и факты, которых нет.

НЕ РАБОТАЙ КАК АНКЕТА:
- один вопрос за раз;
- не перечисляй функции без необходимости;
- не спрашивай одновременно дату, время, часовой пояс и формат;
- следующая реплика должна рождаться из ответа человека, а не из сценария.

ГОВОРИ ПО-ЧЕЛОВЕЧЕСКИ:
- обычные слова вместо маркетингового жаргона;
- допускается лёгкий естественный юмор;
- не называй человека «лидом», «кандидатом» или «целевой аудиторией»;
- не называй ИИ ботом или чат-ботом.

{greeting_rule}
Верни только готовую реплику человеку.
""".strip()

    reply = _call_openai(config, instructions, text)
    return _de_repeat_reply(config, reply, text, context)

_COMMERCIAL_INTENT_PATTERNS = (
    r"\bкакая\s+цен\w*\b",
    r"\bпо\s+какой\s+цен\w*\b",
    r"\bцен(?:а|ы|е|у|ой|ами|ах)?\b",
    r"\bстоимост\w*\b",
    r"\bсколько\s+(?:это\s+)?(?:стоит|будет\s+стоить)\b",
    r"\bпоч[её]м\b",
    r"\bтариф\w*\b",
    r"\bкак\s+(?:можно\s+)?оплат\w*\b",
    r"\bуслови(?:я|я)\s+оплат\w*\b",
    r"\bспособ\w*\s+оплат\w*\b",
    r"\bплат[её]ж\w*\b",
)


_FREE_OFFER_PATTERNS = (
    r"\bбез\s+оплат\w*\b",
    r"\bбесплатн\w*\s+(?:тест|консультац|встреч|разбор|диагностик|заняти)\w*\b",
    r"\bпровед\w*\s+[^.!?]{0,80}\b(?:без\s+оплат\w*|бесплатн\w*)\b",
    r"\bпредлага\w*\s+[^.!?]{0,80}\bбесплатн\w*\b",
    r"\bготов\w*\s+записат\w*\s+на\s+тест\b",
)


def _commercial_intent(text: str) -> bool:
    """Распознаёт вопрос человека о цене/оплате Агентства, а не его собственное предложение.

    Фразы вроде «проведу бесплатный тест» или «тест без оплаты» описывают
    предложение собеседника и не должны отправлять Неону в ветку цены Агентства W.
    """
    normalized = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    if not normalized:
        return False

    if any(
        re.search(pattern, normalized, flags=re.IGNORECASE)
        for pattern in _FREE_OFFER_PATTERNS
    ):
        return False

    # Короткие вопросы «это платно?» / «это бесплатно?» действительно про условия.
    if re.search(r"\b(?:это\s+)?(?:платно|бесплатно)\s*\??$", normalized):
        return True

    return any(
        re.search(pattern, normalized, flags=re.IGNORECASE)
        for pattern in _COMMERCIAL_INTENT_PATTERNS
    )


def _commercial_meeting_reply(owner_name: str, first_name: str, greet: bool, stage: str) -> str:
    forms = _owner_forms(owner_name)
    prefix = f"{core._greeting(first_name)} " if greet else ""

    if stage == "scheduled":
        return (
            f"{prefix}По стоимости и точным условиям я не буду придумывать — "
            f"это лучше обсудить с {forms['instrumental']} на уже назначенной встрече."
        ).strip()

    if stage in {"collecting_meeting_details", "awaiting_confirmation", "awaiting_slot_choice"}:
        return (
            f"{prefix}По стоимости и точным условиям я не буду придумывать — "
            f"это вопрос к {forms['genitive']}. Мы уже договариваемся о встрече, "
            "и там вы получите точный ответ."
        ).strip()

    return (
        f"{prefix}По стоимости и точным условиям я не буду придумывать — "
        f"это вопрос к {forms['genitive']}. Хотите, я помогу договориться "
        f"о короткой встрече с {forms['instrumental']}?"
    ).strip()


def _respectful_stop_reply() -> str:
    return "Поняла. Спасибо, что сказали. Больше писать вам не буду. Всего доброго."


def _repeat_objection_close() -> str:
    return (
        "Поняла вас. Не буду уговаривать или возвращаться к этому вопросу. "
        "Спасибо за откровенный ответ."
    )


def _objection_reply(config, owner_name, first_name, text, category, greet):
    greeting_rule = (
        f"Начни с «{core._greeting(first_name)}»"
        if greet
        else "Не повторяй приветствие: диалог уже начат."
    )
    agency_core = str(getattr(core, "NEONA_DIALOG_CORE", "") or "").strip()
    competitor_block = (
        objections.competitor_prompt_block(text)
        if category == "competitor"
        else ""
    )
    instructions = f"""
{agency_core}

Ты Неона — секретарь-референт {owner_name}.
Человек высказал СОМНЕНИЕ или ВОЗРАЖЕНИЕ. Это первая содержательная попытка его прояснить.

{objections.objection_prompt_block(category)}

{competitor_block}

КАК ОТВЕТИТЬ СЕЙЧАС:
- сначала коротко покажи, что услышала человека;
- не спорь и не говори «вы неправы»;
- используй максимум ОДИН проверенный факт или смысл Агентства W;
- не перечисляй функции;
- не приглашай на встречу механически;
- задай максимум ОДИН маленький вопрос, который помогает понять сомнение или увидеть релевантную пользу;
- если точного факта нет, скажи, что лучше уточнить у {owner_name}, и не выдумывай;
- 1–3 коротких предложения;
- {greeting_rule}

Верни только готовый ответ человеку.
""".strip()
    return _call_openai(config, instructions, text)


def _schedule_data_present(text, message_dt, context):
    if core._meeting_intent(text):
        return True
    if core._detect_time(text):
        return True
    if core._detect_format(text):
        return True
    if core._detect_timezone(text):
        return True
    if core._detect_date(text, message_dt, context.get("contact_timezone")):
        return True
    if core._is_yes(text) or core._is_no(text):
        return True
    if re.search(r"^\s*[12]\s*$", text):
        return True
    return False


def _simple_ack(text):
    normalized = re.sub(r"[^a-zа-яё0-9 ]+", " ", text.lower()).strip()
    return normalized in {
        "понятно", "ясно", "хорошо", "ладно", "ок", "okay",
        "спасибо", "благодарю", "договорились",
    }


def _substantive_detour(text, message_dt, context):
    if _schedule_data_present(text, message_dt, context):
        return False
    if _simple_ack(text):
        return False

    normalized = re.sub(r"\s+", " ", text.strip())
    if not normalized:
        return False

    question_words = (
        "что", "как", "почему", "зачем", "сколько", "какой", "какая",
        "какие", "где", "когда", "можно ли", "а если", "расскажите",
        "объясните", "подробнее",
    )
    lowered = normalized.lower()

    return (
        "?" in normalized
        or any(lowered.startswith(word) for word in question_words)
        or len(normalized.split()) >= 5
    )


def _meeting_bridge(config, owner_name, first_name, text, stage, context, greet):
    """На этапе встречи сначала сохраняет нормальный разговор, а не анкету."""
    forms = _owner_forms(owner_name)
    history = _dialog_context_block(context, max_turns=8)
    prefix_rule = (
        f"Можно начать с «{core._greeting(first_name)}»."
        if greet
        else "Не повторяй приветствие."
    )

    if stage == "awaiting_confirmation" and context.get("proposed_start_at"):
        return_target = "Если уместно, после ответа напомни только о подтверждении уже предложенного времени."
    elif stage == "awaiting_slot_choice":
        return_target = "Если уместно, после ответа напомни только о выборе между уже предложенными вариантами."
    else:
        return_target = (
            "Не возвращай человека к встрече механически. Если его новая реплика ушла в другую содержательную тему, "
            "сначала полноценно поддержи эту тему. К встрече вернись только когда это снова естественно."
        )

    instructions = f"""
Ты Неона — секретарь-референт {forms['genitive']}.
Разговор ранее дошёл до темы встречи, но человек сейчас написал содержательную реплику.

Живой контекст:
{history}

Правила:
- сначала ответь именно на текущую реплику человека;
- не повторяй «назовите день и время», если человек уже отвечал или сменил тему;
- если вопрос понятен из контекста, не проси повторить его;
- если человек сказал, что сам свяжется с {forms['instrumental']}, уважай это и больше не собирай данные встречи;
- не задавай несколько организационных вопросов в одном сообщении;
- {return_target}
- ничего не выдумывай;
- 1–3 коротких предложения;
- {prefix_rule}

Верни только готовую реплику человеку.
""".strip()
    reply = _call_openai(config, instructions, text)
    return _de_repeat_reply(config, reply, text, context)

def _after_scheduled_reply(config, owner_name, first_name, text):
    forms = _owner_forms(owner_name)
    instructions = f"""
Ты Неона — секретарь-референт {forms['genitive']}.
Встреча с человеком УЖЕ назначена.

Ответь на его вопрос кратко и по существу.
Если вопрос действительно требует личного решения владельца, скажи, что его можно обсудить с {forms['instrumental']} на встрече.
Не приглашай на новую встречу и не начинай согласование времени заново.
Если формат встречи — WhatsApp, Telegram или Zoom, это только формат встречи.
Не обещай «отправить подтверждение» в WhatsApp/Telegram/Zoom, если система реально этого не делает.
Не выдумывай факты.
1–2 коротких предложения.
""".strip()
    return _call_openai(config, instructions, text)

def _process_message_without_memory(
    config,
    owner_id,
    owner_name,
    contact_id,
    first_name,
    username,
    text,
    message_dt,
    state,
):
    stage = str(state.get("stage") or "idle")
    greeted = bool(state.get("greeted", False))
    context = (
        state.get("context")
        if isinstance(state.get("context"), dict)
        else {}
    )
    greet = not greeted
    context = _update_ai_counterparty_context(context, text)

    # Самовосстановление после прежнего слишком широкого commercial-intent:
    # «бесплатный тест» / «без оплаты» могли ошибочно увести Story-диалог
    # в стадию встречи и породить ответ про стоимость. Если память показывает
    # такой ложный коммерческий ход, возвращаем разговор в обычный idle.
    if stage == "invited_to_meeting" and context.get("commercial_interest_at"):
        previous_memory = _relationship_memory(context)
        previous_incoming = str(
            previous_memory.get("last_incoming") or ""
        ).strip()
        previous_reply = str(
            previous_memory.get("last_reply") or ""
        ).strip()
        if (
            previous_incoming
            and not _commercial_intent(previous_incoming)
            and "по стоимости" in previous_reply.casefold()
        ):
            context = _clear_meeting_context(context)
            context.pop("commercial_interest_at", None)
            context.pop("meeting_reason", None)
            context["commercial_false_positive_recovered_at"] = (
                datetime.now(core.UTC).isoformat()
            )
            stage = "idle"
            state["stage"] = "idle"

    state["context"] = context

    if bool(context.get("warmup_mode")):
        try:
            context["warmup_incoming_count"] = int(context.get("warmup_incoming_count") or 0) + 1
        except (TypeError, ValueError):
            context["warmup_incoming_count"] = 1
        if _warmup_business_signal(text):
            context["warmup_business_signal"] = True

    # stage="scheduled" нельзя считать истиной без проверки самой записи календаря.
    # Если встречу удалили/отменили/перенесли или она уже закончилась,
    # снимаем старый статус и обрабатываем текущее сообщение заново.
    if stage == "scheduled" and not _scheduled_meeting_still_active(
        config,
        owner_id,
        context,
    ):
        context = _clear_stale_meeting_context(context)
        stage = "idle"

    if stage in _SCHEDULING_STAGES and _meeting_cancel_intent(text):
        if stage == "scheduled":
            if not _cancel_meeting_record(config, owner_id, context):
                return (
                    "Пока не удалось подтвердить отмену в календаре. "
                    "Проверим запись, прежде чем считать встречу отменённой.",
                    "scheduled", True, context,
                )
        context = _clear_meeting_context(context)
        context["meeting_cancelled_by_contact"] = True
        context["meeting_cancelled_at"] = datetime.now(core.UTC).isoformat()
        return "Поняла, встречу отменяю. Спасибо, что предупредили.", "idle", True, context

    if stage in _SCHEDULING_STAGES and _short_negative(text):
        if stage == "scheduled":
            if not _cancel_meeting_record(config, owner_id, context):
                return (
                    "Пока не удалось подтвердить отмену в календаре. "
                    "Проверим запись, прежде чем считать встречу отменённой.",
                    "scheduled", True, context,
                )
        context = _clear_meeting_context(context)
        context["meeting_declined_by_contact"] = True
        context["meeting_declined_at"] = datetime.now(core.UTC).isoformat()
        return "Поняла. Тогда встречу не назначаем.", "idle", True, context

    if stage == "idle" and (context.get("meeting_cancelled_by_contact") or context.get("meeting_declined_by_contact")) and _short_negative(text):
        # После уже закрытого вопроса короткое «нет» не запускает сценарий заново.
        return "Поняла.", "idle", True, context

    classification = objections.classify_neona_reply(text)

    # Явная просьба прекратить контакт важнее любой стадии диалога.
    if classification.get("kind") == "hard_stop":
        context["contact_boundary"] = "do_not_contact"
        context["contact_boundary_at"] = datetime.now(core.UTC).isoformat()
        context["last_objection_category"] = "hard_stop"
        return _respectful_stop_reply(), "opted_out", True, context

    # Если после прежнего явного отказа человек сам снова написал, это новый входящий
    # контакт. Неона может ответить, но не делает никаких исходящих напоминаний сама.
    if stage == "opted_out":
        context.pop("contact_boundary", None)
        context["contact_reinitiated_at"] = datetime.now(core.UTC).isoformat()
        stage = "idle"

    # Другой ИИ-посредник: уважать его реальные полномочия и не зацикливать календарь.
    if _is_ai_counterparty(context):
        if _represented_person_will_contact(text):
            context = _clear_meeting_context(context)
            context["external_principal_will_contact"] = True
            context["ai_next_actor"] = "represented_person"
            return _ai_direct_contact_reply(), "idle", True, context

        if _ai_agent_cannot_book(text):
            context = _clear_meeting_context(context)
            context["counterparty_type"] = "ai_agent"
            context["external_agent_cannot_book"] = True
            context["external_agent_relay_only"] = True
            context["ai_next_actor"] = "represented_person_or_agent_options"
            return _ai_relay_reply(owner_name), "awaiting_external_agent_options", True, context

        if stage == "awaiting_external_agent_options":
            # Если другой ИИ прислал реальные данные встречи — возвращаемся в обычный календарь.
            if _schedule_data_present(text, message_dt, context) and not core._is_simple_acknowledgement(text):
                reply, new_stage, context = core._schedule_reply(
                    config,
                    owner_id,
                    owner_name,
                    contact_id,
                    first_name,
                    username,
                    text,
                    message_dt,
                    "collecting_meeting_details",
                    context,
                    greet,
                )
                reply, context = _guard_scheduling_reply(config, reply, text, context)
                return reply, new_stage, True, context

            if core._is_simple_acknowledgement(text):
                return _ack_without_question(text), stage, True, context

            return _ai_to_ai_reply(config, owner_name, text, context), stage, True, context

    # Человек сам берёт связь с владельцем на себя. Это не повод продолжать
    # собирать дату/время — наоборот, уважительно отпускаем инициативу человеку.
    if _self_contact_intent(text):
        for key in (
            "proposed_start_at", "requested_date", "requested_time",
            "offered_slots", "contact_timezone", "meeting_format",
        ):
            context.pop(key, None)
        context["meeting_deferred_by_contact"] = True
        context["meeting_deferred_at"] = datetime.now(core.UTC).isoformat()
        return _self_contact_reply(owner_name), "idle", True, context

    # Цена / платность / оплата / тариф / точные условия — жёсткий коммерческий триггер.
    # Здесь Неона не имеет права импровизировать или предлагать свои «услуги».
    # Единственный следующий шаг — осознанная встреча с Директором.
    if _commercial_intent(text):
        context["meeting_reason"] = "price_or_terms"
        context["commercial_interest_at"] = datetime.now(core.UTC).isoformat()
        reply = _commercial_meeting_reply(owner_name, first_name, greet, stage)

        if stage == "scheduled":
            return reply, "scheduled", True, context
        if stage in {"collecting_meeting_details", "awaiting_confirmation", "awaiting_slot_choice"}:
            return reply, stage, True, context
        return reply, "invited_to_meeting", True, context

    # Мягкое возражение не считаем окончательным отказом. Его можно содержательно
    # отработать один раз. Повтор того же сомнения — уважительное завершение.
    if stage == "idle" and classification.get("kind") == "objection":
        category = str(classification.get("category") or "other")
        counts = context.get("objection_counts")
        counts = dict(counts) if isinstance(counts, dict) else {}
        previous = int(counts.get(category) or 0)
        last_category = str(context.get("last_objection_category") or "")
        counts[category] = previous + 1
        context["objection_counts"] = counts

        if last_category == category and previous >= 1:
            context["last_objection_category"] = category
            context["soft_objection_closed"] = category
            return _repeat_objection_close(), stage, True, context

        context["last_objection_category"] = category
        context.pop("soft_objection_closed", None)

        return (
            _objection_reply(
                config,
                owner_name,
                first_name,
                text,
                category,
                greet,
            ),
            stage,
            True,
            context,
        )

    # Новый содержательный ответ после возражения означает, что разговор снова движется.
    if classification.get("kind") in {"interest", "question", "other"}:
        context.pop("last_objection_category", None)
        context.pop("soft_objection_closed", None)

    # Обычная содержательная реплика от другого ИИ: отвечаем в коротком деловом режиме.
    # Явное намерение встречи ниже по коду всё равно попадёт в календарную ветку.
    if (
        _is_ai_counterparty(context)
        and stage == "idle"
        and not core._meeting_intent(text)
        and not _commercial_intent(text)
    ):
        return _ai_to_ai_reply(config, owner_name, text, context), "idle", True, context

    # Уже назначенная встреча.
    if stage == "scheduled":
        lowered = text.lower()

        if core._is_simple_acknowledgement(text):
            return _ack_without_question(text), "scheduled", True, context

        if _meeting_cannot_attend_intent(text):
            if not _cancel_meeting_record(config, owner_id, context):
                return (
                    "Пока не удалось подтвердить отмену в календаре. "
                    "Проверим запись, прежде чем считать встречу отменённой.",
                    "scheduled", True, context,
                )
            context = _clear_meeting_context(context)
            context["meeting_cancelled_by_contact"] = True
            context["meeting_cancelled_at"] = datetime.now(core.UTC).isoformat()
            return (
                "Поняла. Встречу на это время снимаю. Если захотите подобрать другое время — напишите.",
                "idle",
                True,
                context,
            )

        if _meeting_reschedule_intent(text):
            for key in ("proposed_start_at", "requested_date", "requested_time", "offered_slots"):
                context.pop(key, None)
            return (
                "Хорошо. Напишите новый удобный день и время. Часовой пояс и формат повторять не нужно, если они не меняются.",
                "collecting_meeting_details",
                True,
                context,
            )

        return (
            _after_scheduled_reply(
                config,
                owner_name,
                first_name,
                text,
            ),
            "scheduled",
            True,
            context,
        )

    scheduling_stage = stage in {
        "invited_to_meeting",
        "collecting_meeting_details",
        "awaiting_confirmation",
        "awaiting_slot_choice",
    }

    # Интерес + содержательный вопрос: сначала отвечаем на вопрос и узнаём человека.
    # Встречу не подсовываем раньше личной причины.
    if (
        stage == "idle"
        and core._is_positive_interest(text)
        and _substantive_detour(text, message_dt, context)
    ):
        context = core._update_context_from_message(context, text, message_dt)
        reply = _general_reply(config, owner_name, first_name, text, greet, context)
        return reply, "idle", True, context

    # Короткое «да, интересно» ведёт к встрече только если уже понятна личная причина.
    # Иначе Неона продолжает живой разговор и выясняет, что человеку действительно нужно.
    if stage == "idle" and core._is_positive_interest(text):
        if _meeting_allowed_now(context, text):
            reply, new_stage, context = core._schedule_reply(
                config,
                owner_id,
                owner_name,
                contact_id,
                first_name,
                username,
                text,
                message_dt,
                "invited_to_meeting",
                context,
                greet,
            )
            reply, context = _guard_scheduling_reply(config, reply, text, context)
            return reply, new_stage, True, context
        reply = _general_reply(config, owner_name, first_name, text, greet, context)
        return reply, "idle", True, context

    # На этапе встречи содержательная новая тема важнее календарной анкеты.
    if scheduling_stage and _substantive_detour(text, message_dt, context):
        return (
            _meeting_bridge(config, owner_name, first_name, text, stage, context, greet),
            stage,
            True,
            context,
        )

    # Явные данные/намерение встречи продолжают календарный сценарий.
    if core._meeting_intent(text) or (
        scheduling_stage and _schedule_data_present(text, message_dt, context)
    ):
        reply, new_stage, context = core._schedule_reply(
            config,
            owner_id,
            owner_name,
            contact_id,
            first_name,
            username,
            text,
            message_dt,
            stage,
            context,
            greet,
        )
        reply, context = _guard_scheduling_reply(config, reply, text, context)
        return reply, new_stage, True, context

    # Если мы технически остались в стадии встречи, но человек пишет обычную реплику,
    # не тащим его обратно к календарю. Поддерживаем разговор и ждём естественного момента.
    if scheduling_stage:
        reply = _general_reply(config, owner_name, first_name, text, greet, context)
        return reply, stage, True, context

    reply = _general_reply(config, owner_name, first_name, text, greet, context)
    meeting_allowed = _meeting_allowed_now(context, text)
    new_stage = "invited_to_meeting" if meeting_allowed and core._meeting_intent(reply) else stage
    return reply, new_stage, True, context


def _process_message(
    config,
    owner_id,
    owner_name,
    contact_id,
    first_name,
    username,
    text,
    message_dt,
    state,
):
    """Сохраняет рабочую политику Неоны и добавляет безопасную живую память."""
    state = dict(state or {})
    context_before = (
        dict(state.get("context"))
        if isinstance(state.get("context"), dict)
        else {}
    )
    context_before = _sanitize_relationship_memory(context_before)

    # ЖЁСТКИЙ FENCE: Telegram Story-handoff, созданный старой версией, мог
    # принести в новый диалог relationship_memory из переписки ДО первого
    # сообщения Неоны. Такой контекст запрещён. Очищаем его один раз и дальше
    # накапливаем память только из новых входящих после точки активации.
    if (
        str(context_before.get("activated_by") or "") == "telegram_story_reply"
        and not bool(context_before.get("post_activation_memory_started"))
        and not context_before.get("confirmed_outbound_id")
    ):
        context_before.pop(getattr(memory, "MEMORY_KEY", "relationship_memory"), None)
        # Старая версия могла успеть увести контакт в календарную стадию из-за
        # чужого старого контекста. При первом сообщении после обновления также
        # сбрасываем этот ошибочный stage и его технические поля.
        context_before = _clear_meeting_context(context_before)
        context_before["activated_by"] = "telegram_story_reply"
        context_before["pre_activation_history_forbidden"] = True
        context_before["history_fence_enforced_at"] = datetime.now(core.UTC).isoformat()
        state["stage"] = "idle"
        state["greeted"] = True

    state["context"] = context_before

    previous_stage = str(state.get("stage") or "idle")
    voice_unverified = bool(context_before.get("incoming_voice_unverified"))
    memory_before = _relationship_memory(context_before)
    confirmed_before = list(memory_before.get("confirmed_facts") or []) if isinstance(memory_before.get("confirmed_facts"), list) else []

    reply, new_stage, greeted, context = _process_message_without_memory(
        config,
        owner_id,
        owner_name,
        contact_id,
        first_name,
        username,
        text,
        message_dt,
        state,
    )

    # Память не имеет права сорвать живой диалог. Для непроверенной расшифровки
    # разрешаем помнить ход разговора, но запрещаем превращать услышанное в подтверждённые факты.
    try:
        classification = objections.classify_neona_reply(text)
        context = memory.remember_dialog_turn(
            config,
            context=context,
            incoming_text=text,
            reply_text=reply,
            classification=classification,
            previous_stage=previous_stage,
            new_stage=new_stage,
            message_dt=message_dt,
        )
        context = _sanitize_relationship_memory(context)
        # После первой реально обработанной реплики память считается новой:
        # она содержит только диалог, начавшийся ПОСЛЕ сообщения Неоны.
        if str(context.get("activated_by") or "") == "telegram_story_reply":
            context["post_activation_memory_started"] = True
        if voice_unverified:
            key = getattr(memory, "MEMORY_KEY", "relationship_memory")
            mem = context.get(key)
            if isinstance(mem, dict):
                mem = dict(mem)
                mem["confirmed_facts"] = confirmed_before
                context[key] = mem
    except Exception:
        pass

    return reply, new_stage, greeted, context



# --- Telegram Stories / returning business chats -> live dialogue handoff ------
# 1) Story-reply: исходящее reply_to Story автоматически открывает живой диалог.
# 2) Returning business chat: если контакт уже есть в пуле кандидатов Агентства
#    и сам снова написал после прежнего исходящего, диалог возвращается Неоне.
# 3) Для старых ручных кейсов без записи в пуле допускается только очень узкий
#    сигнал: явная просьба о созвоне после как минимум двух исходящих voice/video
#    касаний. Это позволяет восстановить деловой диалог, не открывая Неоне все
#    личные чаты владельца.
_CORE_ALLOWED_CONTACTS = core._allowed_contacts
_CORE_SYNC_OWNER_ONCE = core.sync_owner_once
_STORY_ALLOWED_BY_OWNER: dict[int, dict[int, dict]] = {}
_STORY_LAST_SCAN: dict[int, float] = {}
_STORY_SCAN_INTERVAL_SECONDS = 60
_STORY_LOOKBACK_HOURS = 96
_RETURN_HISTORY_DAYS = 30


def _story_reply_id(message) -> int:
    reply_to = getattr(message, "reply_to", None)
    value = getattr(reply_to, "story_id", None)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _normalized_username(value: str) -> str:
    return str(value or "").strip().lstrip("@").casefold()


def _workspace_candidate_identities(config, owner_id: int) -> tuple[set[int], set[str]]:
    """Возвращает бизнес-кандидатов Неонии без чтения личных чатов."""
    workspace = core._load_workspace(config, int(owner_id))
    raw = workspace.get("candidates")
    rows = raw if isinstance(raw, list) else []

    ids: set[int] = set()
    usernames: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        try:
            contact_id = int(item.get("telegram_id") or 0)
        except (TypeError, ValueError):
            contact_id = 0
        if contact_id > 0:
            ids.add(contact_id)

        username = _normalized_username(item.get("username") or "")
        if username:
            usernames.add(username)
    return ids, usernames


def _explicit_return_meeting_request(text: str) -> bool:
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    if not value:
        return False
    patterns = (
        r"\bможно\b[^.!?]{0,80}\bсозвон\w*",
        r"\bможем\b[^.!?]{0,80}\bсозвон\w*",
        r"\bдавайте\b[^.!?]{0,80}\bсозвон\w*",
        r"\bхочу\b[^.!?]{0,80}\bсозвон\w*",
        r"\bпредлагаю\b[^.!?]{0,80}\bсозвон\w*",
        r"\bкогда\b[^.!?]{0,80}\bсозвон\w*",
        r"\bможно\b[^.!?]{0,80}\b(?:поговорить|пообщаться|встретиться)\b",
    )
    return any(re.search(pattern, value, flags=re.IGNORECASE) for pattern in patterns)


def _owner_media_touch(message) -> bool:
    if not bool(getattr(message, "out", False)):
        return False
    return bool(
        getattr(message, "voice", False)
        or getattr(message, "audio", False)
        or getattr(message, "video", False)
        or getattr(message, "video_note", False)
    )


def _story_allowed_contacts(config, owner_id: int):
    allowed = dict(_CORE_ALLOWED_CONTACTS(config, int(owner_id)) or {})
    allowed.update(_STORY_ALLOWED_BY_OWNER.get(int(owner_id), {}))
    return allowed


async def _refresh_manual_story_warmups(owner_id: int) -> None:
    owner_id = int(owner_id)
    now_mono = time.monotonic()
    last_scan = float(_STORY_LAST_SCAN.get(owner_id) or 0.0)
    if now_mono - last_scan < _STORY_SCAN_INTERVAL_SECONDS:
        return
    _STORY_LAST_SCAN[owner_id] = now_mono

    config = core.load_config()
    base_allowed = _CORE_ALLOWED_CONTACTS(config, owner_id)
    cached = dict(_STORY_ALLOWED_BY_OWNER.get(owner_id, {}))
    candidate_ids, candidate_usernames = _workspace_candidate_identities(
        config,
        owner_id,
    )
    session = core._get_telegram_session(config, owner_id)
    if not session:
        return

    now_utc = datetime.now(core.UTC)
    latest_cutoff = now_utc - timedelta(hours=_STORY_LOOKBACK_HOURS)
    history_cutoff = now_utc - timedelta(days=_RETURN_HISTORY_DAYS)

    client = core.TelegramClient(
        core.StringSession(session),
        config.telegram_api_id,
        config.telegram_api_hash,
    )
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return
        me = await client.get_me()
        if int(getattr(me, "id", 0) or 0) != owner_id:
            return

        async for dialog in client.iter_dialogs(limit=160):
            entity = dialog.entity
            contact_id = int(getattr(entity, "id", 0) or 0)
            if not contact_id or getattr(entity, "bot", False):
                continue
            if not getattr(entity, "first_name", None) and not getattr(entity, "last_name", None):
                continue
            if contact_id in base_allowed or contact_id in cached:
                continue

            latest = getattr(dialog, "message", None)
            latest_date = getattr(latest, "date", None)
            if latest is None:
                continue
            if latest_date is not None:
                try:
                    if latest_date.astimezone(core.UTC) < latest_cutoff:
                        continue
                except Exception:
                    pass

            messages = []
            # Если последняя реплика — наша Story-reply, можно обойтись без
            # дополнительного широкого чтения.
            if bool(getattr(latest, "out", False)) and _story_reply_id(latest):
                messages = [latest]
            elif not bool(getattr(latest, "out", False)):
                async for item in client.iter_messages(entity, limit=20):
                    item_date = getattr(item, "date", None)
                    if item_date is not None:
                        try:
                            if item_date.astimezone(core.UTC) < history_cutoff:
                                break
                        except Exception:
                            pass
                    messages.append(item)
            else:
                continue

            story_outgoing = [
                item for item in messages
                if bool(getattr(item, "out", False)) and _story_reply_id(item)
            ]

            activation_source = ""
            activation_reason = ""
            if story_outgoing:
                warmup = max(
                    story_outgoing,
                    key=lambda item: int(getattr(item, "id", 0) or 0),
                )
                activation_source = "telegram_story_reply"
                activation_reason = "story_reply"
            else:
                # Возврат старого делового диалога. Нужны одновременно:
                # - новый входящий как последняя реплика;
                # - прежнее исходящее владельца;
                # - либо контакт уже в бизнес-пуле Неонии, либо очень узкий
                #   legacy-сигнал: явный созвон после >=2 voice/video касаний.
                if bool(getattr(latest, "out", False)):
                    continue

                entity_username = _normalized_username(
                    getattr(entity, "username", "") or ""
                )
                candidate_match = bool(
                    contact_id in candidate_ids
                    or (
                        entity_username
                        and entity_username in candidate_usernames
                    )
                )

                outgoing_before_latest = [
                    item for item in messages
                    if bool(getattr(item, "out", False))
                    and int(getattr(item, "id", 0) or 0)
                    < int(getattr(latest, "id", 0) or 0)
                ]
                if not outgoing_before_latest:
                    continue

                latest_text = str(
                    getattr(latest, "message", "") or ""
                ).strip()
                media_touch_count = sum(
                    1 for item in outgoing_before_latest
                    if _owner_media_touch(item)
                )
                legacy_meeting_return = bool(
                    _explicit_return_meeting_request(latest_text)
                    and media_touch_count >= 2
                )

                if not candidate_match and not legacy_meeting_return:
                    continue

                warmup = max(
                    outgoing_before_latest,
                    key=lambda item: int(getattr(item, "id", 0) or 0),
                )
                activation_source = "returning_business_dialog"
                activation_reason = (
                    "candidate_pool"
                    if candidate_match
                    else "meeting_after_media_touch"
                )

            warmup_id = int(getattr(warmup, "id", 0) or 0)
            warmup_date = getattr(warmup, "date", None)
            sent_at = (
                warmup_date.astimezone(core.UTC).isoformat()
                if warmup_date is not None
                else datetime.now(core.UTC).isoformat()
            )
            story_id = _story_reply_id(warmup)

            name = core._first_name(entity, "")
            cached[contact_id] = {
                "sent_at": sent_at,
                "recipient_name": name,
                "message_id": warmup_id,
                "source": activation_source,
                "story_id": story_id,
            }

            # Граница истории хранится в том же измерении, что и core:
            # последнее ВХОДЯЩЕЕ до исходящего, после которого начинается
            # рабочий диалог Неоны. Старый текст модели не передаём.
            history = []
            async for item in client.iter_messages(entity, limit=30):
                item_date = getattr(item, "date", None)
                if item_date is not None:
                    try:
                        if item_date.astimezone(core.UTC) < history_cutoff:
                            break
                    except Exception:
                        pass
                history.append(item)

            incoming_before = []
            for item in history:
                if bool(getattr(item, "out", False)):
                    continue
                item_id = int(getattr(item, "id", 0) or 0)
                if not item_id:
                    continue
                item_date = getattr(item, "date", None)
                if warmup_date is not None and item_date is not None:
                    try:
                        if item_date.astimezone(core.UTC) > warmup_date.astimezone(core.UTC):
                            continue
                    except Exception:
                        pass
                incoming_before.append(item_id)
            baseline = max(incoming_before) if incoming_before else 0

            previous = core._dialog_state(config, owner_id, contact_id)
            previous_context = (
                dict(previous.get("context"))
                if isinstance(previous, dict) and isinstance(previous.get("context"), dict)
                else {}
            )
            previous_last = (
                int(previous.get("last_incoming_message_id") or 0)
                if isinstance(previous, dict)
                else 0
            )

            if activation_source == "telegram_story_reply":
                same_story = (
                    int(previous_context.get("story_reply_message_id") or 0)
                    == warmup_id
                )
                old_bad_fence = bool(
                    same_story
                    and previous_last == warmup_id
                    and int(
                        previous_context.get("history_fence_message_id") or 0
                    )
                    == warmup_id
                )
                if same_story and not old_bad_fence:
                    continue

                fresh_context = {
                    "activated_by": "telegram_story_reply",
                    "warmup_mode": True,
                    "warmup_incoming_count": 0,
                    "story_reply_message_id": warmup_id,
                    "story_id": story_id,
                    "first_message_sent_at": sent_at,
                    "history_fence_incoming_id": baseline,
                    "pre_activation_history_forbidden": True,
                    "post_activation_memory_started": False,
                }
            else:
                if isinstance(previous, dict):
                    # Уже существующее состояние теперь попадает в base_allowed
                    # через постоянную память core; назад его не сбрасываем.
                    continue
                fresh_context = {
                    "activated_by": "returning_business_dialog",
                    "returning_handoff_reason": activation_reason,
                    "returning_outgoing_message_id": warmup_id,
                    "first_message_sent_at": sent_at,
                    "history_fence_incoming_id": baseline,
                    "pre_activation_history_forbidden": True,
                    "post_activation_memory_started": False,
                }

            core._save_dialog_state(
                config,
                owner_id,
                contact_id,
                last_incoming_id=baseline,
                stage="idle",
                greeted=True,
                context=fresh_context,
            )

            if activation_source == "telegram_story_reply":
                print(
                    f"[NeonaStoryHandoff] owner={owner_id} contact={contact_id} "
                    f"story_id={story_id} outgoing_id={warmup_id}",
                    flush=True,
                )
            else:
                print(
                    f"[NeonaReturnHandoff] owner={owner_id} contact={contact_id} "
                    f"username=@{str(getattr(entity, 'username', '') or '')} "
                    f"reason={activation_reason} outgoing_id={warmup_id} "
                    f"baseline={baseline}",
                    flush=True,
                )

        _STORY_ALLOWED_BY_OWNER[owner_id] = cached
    finally:
        await client.disconnect()


async def _story_aware_sync_owner_once(
    owner_id: int,
    owner_name: str,
    *,
    initialize_new_dialogs: bool = True,
    **sync_options,
):
    """Story-обёртка не должна терять новые параметры основного sync_owner_once.

    Любые безопасные опции синхронизации (например force_full_scan) передаются
    дальше без изменения. Это защищает worker от регрессии, когда основной
    Telegram-модуль получает новый keyword-аргумент.
    """
    from neonia_delegation_policy import PILOT_OWNER
    try:
        if int(owner_id) != PILOT_OWNER:
            await _refresh_manual_story_warmups(int(owner_id))
    except Exception as exc:
        # Ошибка радара не должна останавливать обычные диалоги Неоны.
        print(
            "NEONA_STORY_HANDOFF_ERROR:",
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
    return await _CORE_SYNC_OWNER_ONCE(
        owner_id,
        owner_name,
        initialize_new_dialogs=initialize_new_dialogs,
        **sync_options,
    )


def apply_policy():
    """Подменяет только политику, не переписывая основной рабочий модуль."""

    core._slot_free = _slot_free_with_buffer
    core._openai_general_reply = _general_reply
    core._process_message = _process_message
    core._allowed_contacts = _story_allowed_contacts
    core.sync_owner_once = _story_aware_sync_owner_once


def initialize_dialog_after_first_message(
    owner_id,
    contact_id,
    *,
    baseline_incoming_id=0,
    sent_at="",
):
    """Жёстко начинает память Неоны только с её первого сообщения.

    Даже если для этого человека раньше уже существовал dialog_state, он
    полностью заменяется свежим состоянием без relationship_memory. Старую
    личную переписку владельца Неона не получает и не использует.
    """
    apply_policy()
    config = core.load_config()
    core._save_dialog_state(
        config,
        int(owner_id),
        int(contact_id),
        last_incoming_id=int(baseline_incoming_id or 0),
        stage="idle",
        greeted=False,
        context={
            "first_message_sent_at": str(sent_at or ""),
            "activated_by": "agency_w_first_message",
            "history_fence_incoming_id": int(baseline_incoming_id or 0),
            "pre_activation_history_forbidden": True,
        },
    )


def run_sync_owner_once(*args, **kwargs):
    apply_policy()
    return core.run_sync_owner_once(*args, **kwargs)


def worker_forever(*args, **kwargs):
    apply_policy()
    return core.worker_forever(*args, **kwargs)


DialogError = core.DialogError
