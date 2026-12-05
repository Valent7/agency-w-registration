"""Owner-approved professional evidence rules for the Issue 126 pilot."""
from datetime import datetime, timedelta, timezone
import re

PILOT_OWNER = 235805138
PILOT_CORE_VERSION = 85
POLICY_MARKER = "Политика Неонии: делегирование (#126)"
POLICY_VERSION = "delegation-126-v1"

_DATE_WINDOW = timedelta(days=30)
_PUBLIC_EVIDENCE = re.compile(
    r"https://(?:vk\.com/wall(?:-\d+_\d+(?:\?reply=\d+)?|[1-9]\d*_\d+)"
    r"|t\.me/[A-Za-z0-9_]+/(?:s/)?[1-9]\d*"
    r"|(?:www\.)?instagram\.com/(?:p|reel|tv)/[A-Za-z0-9_-]+/?)"
)
_OPERATOR = re.compile(
    r"\b(?:я\s+(?:предприниматель|основател\w*|руководител\w*|наставник\w*|"
    r"директор\w*|владел\w*)|(?:мой|моя|мои|наш|наша|наши)\s+"
    r"(?:бизнес\w*|компан\w*|команд\w*|(?:крипто)?проект\w*|агентств\w*|школ\w*|"
    r"практик\w*|магазин\w*)|руковожу|управляю|основал\w*)\b", re.I
)
_PROCESS = re.compile(
    r"\b(?:ищу|ищем|набираю|набираем|привлекаю|привлекаем|приглашаю|приглашаем|"
    r"подбираю|подбираем|обучаю|обучаем|сопровождаю|сопровождаем|"
    r"адаптирую|адаптируем|наставляю|наставляем|развиваю|развиваем|работаю|работаем|веду|ведём|ведем|запускаю|запускаем)\b[^.!?;]{0,60}"
    r"\b(?:партн[её]р\w*|клиент\w*|представител\w*|команд\w*|"
    r"сотрудник\w*|дистрибьютор\w*|новичк\w*)\b", re.I
)
_PROCESS_NOUN = re.compile(
    r"\b(?:открыт\w*\s+набор|ид[её]т\s+набор|объявля\w+\s+набор)\b"
    r"[^.!?;]{0,60}\b(?:сотрудник\w*|представител\w*|партн[её]р\w*|"
    r"новичк\w*|команд\w*)\b", re.I
)
_RISK = re.compile(
    r"финансов\w+\s+пирамид\w*|\b(?:скам|scam|ponzi)\b|"
    r"гарантированн\w+\s+(?:доход\w*|прибыл\w*|доходност\w*)|"
    r"гарантиру\w+\s+(?:доход\w*|прибыл\w*|доходност\w*)|доход\s+без\s+риска",
    re.I,
)
_NEGATED = re.compile(
    r"\b(?:не\s+(?:ищу|ищем|набираю|набираем|приглашаю|приглашаем|"
    r"обучаю|обучаем|сопровождаю|сопровождаем)|раньше|бывш\w*)\b", re.I
)


def approved_for_owner(owner_id, target):
    if str(owner_id) != str(PILOT_OWNER) or not isinstance(target, dict):
        return False
    summary = target.get("approved_marketing_core")
    version = target.get("marketing_passport_version")
    return (
        type(version) is int and version > 83 and isinstance(summary, str)
        and POLICY_MARKER in summary.splitlines()
    )


def approved_core_target(core_project, version, summary):
    return {
        "marketing_project_id": core_project,
        "marketing_passport_version": version,
        "approved_marketing_core": summary,
        "segments": [
            {"role": "client", "title": "Клиент по утверждённому ядру",
             "required_public_evidence": ["Публичное подтверждение профессиональной деятельности, соответствующей портрету клиента в утверждённом ядре"],
             "exclusions": []},
            {"role": "partner", "title": "Потенциальный партнёр по утверждённому ядру",
             "required_public_evidence": ["Публичное подтверждение деловой деятельности, соответствующей портрету партнёра в утверждённом ядре"],
             "exclusions": []},
        ],
        "instructions": "Применяй весь утверждённый текст, включая критерии и исключения. Не предполагай готовность купить или стать партнёром. Приоритет сетевикам. Незнание ИИ не исключает человека.",
    }


def require_pilot_core(owner_id):
    """Read the same published document as the marketing cabinet."""
    from marketing_audience_chat import knowledge_for_owner, marketing_project_id

    if int(owner_id) != PILOT_OWNER:
        raise ValueError("Пилот Неонии недоступен для этого кабинета.")
    approved = knowledge_for_owner(owner_id, "neonia")
    if not isinstance(approved, dict) or approved.get("version") != PILOT_CORE_VERSION:
        raise ValueError("Утверждённое маркетинговое ядро v85 недоступно.")
    target = approved_core_target(marketing_project_id(owner_id), approved["version"], approved.get("summary"))
    if not approved_for_owner(owner_id, target):
        raise ValueError("В ядре v85 не найдена утверждённая политика №126.")
    target["instructions"] = (
        "Проверяй публичную роль автора и конкретный рабочий процесс по утверждённому ядру v85. "
        "Отрасль сама по себе не служит допуском или отказом."
    )
    return target


def read_owner_policy(owner_id):
    if str(owner_id) != str(PILOT_OWNER):
        return None
    try:
        return require_pilot_core(owner_id)
    except Exception:
        return None


def risk_signal(text):
    return bool(_RISK.search(str(text or "")))


def delegation_hint(text):
    value = str(text or "")
    return bool(_PROCESS.search(value) or _PROCESS_NOUN.search(value))



def _current_evidence(records, now, max_age):
    available = []
    for record in records or []:
        if not isinstance(record, dict) or not _PUBLIC_EVIDENCE.fullmatch(str(record.get("url") or "")):
            continue
        try:
            timestamp = int(record["timestamp"])
            age = now - datetime.fromtimestamp(timestamp, timezone.utc)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
        if timedelta(0) <= age <= max_age:
            available.append(record)
    return available


def manual_review_link(records, *, now=None, max_age=_DATE_WINDOW):
    """Flag incomplete professional evidence without treating it as approval."""
    available = _current_evidence(records, now or datetime.now(timezone.utc), max_age)
    if any(risk_signal(record.get("text")) for record in available):
        return None
    for record in sorted(available, key=lambda item: int(item["timestamp"]), reverse=True):
        text = str(record.get("text") or "")
        if not _NEGATED.search(text) and (_OPERATOR.search(text) or delegation_hint(text)):
            return record["url"]
    return None


def delegation_proof(records, *, now=None, max_age=_DATE_WINDOW):
    """Require an attributable current role and an explicit operating process."""
    available = _current_evidence(records, now or datetime.now(timezone.utc), max_age)
    if any(risk_signal(record.get("text")) for record in available):
        return None
    ordered = sorted(available, key=lambda item: int(item["timestamp"]), reverse=True)
    role = next((record for record in ordered
                 if _OPERATOR.search(str(record.get("text") or ""))
                 and not _NEGATED.search(str(record.get("text") or ""))), None)
    if role is None:
        return None
    for record in ordered:
        text = str(record.get("text") or "")
        if delegation_hint(text) and not _NEGATED.search(text):
            if _OPERATOR.search(text):
                return record
            return {**record, "role_evidence_url": role["url"]}
    return None


def vk_delegation_proof(candidate):
    raw = candidate.get("raw_profile")
    if not isinstance(raw, dict) or risk_signal(candidate.get("status_text")):
        return None
    uid = str(candidate.get("vk_user_id") or "")
    posts = [
        post for post in (raw.get("public_professional_posts") or [])
        if isinstance(post, dict) and uid.isdecimal()
        and re.fullmatch(rf"https://vk\.com/wall{uid}_[1-9]\d*", str(post.get("url") or ""))
    ]
    return delegation_proof([*(raw.get("public_professional_comments") or []), *posts])


def stage_delegation_draft(chat, supplement):
    """Extend v83 without replacing a separately edited draft or publishing it."""
    approved = chat.get("approved") or {}
    base = approved.get("summary")
    if approved.get("version") != 83 or not isinstance(base, str) or not base.strip():
        raise ValueError("Ожидалась действующая версия ядра v83.")
    merged = base.rstrip() + "\n\n" + supplement.strip()
    if POLICY_MARKER not in supplement.splitlines() or len(merged) > 30000:
        raise ValueError("Проект новой редакции неполный или превышает лимит кабинета.")
    if chat.get("summary") not in (None, "", base, merged):
        raise ValueError("В кабинете уже есть отдельный черновик.")
    return {**chat, "summary": merged, "draft_needs_regeneration": False}
