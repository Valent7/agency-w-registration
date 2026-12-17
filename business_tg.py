"""Director's Telegram BUSINESS policy. Local inference only. No sending."""
import hashlib
import json
from pathlib import Path
import re
from datetime import datetime, timezone

VERSION = "business-tg-20261217-1"
DIGEST = "c2ec3a539266b04bdb9749e4fd44061dbcf04b7876aebfb485f8f1b987146db6"


def instructions():
    path = Path(__file__)
    raw = path.with_name("business_tg.json").read_bytes()
    kb = path.with_name("NEONA_KNOWLEDGE_BASE.txt").read_text(encoding="utf-8")
    rules = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != DIGEST or rules["version"] != VERSION
            or "Мы возвращаем человеку время" not in kb
            or "ТЫ — НЕОНА" not in rules["neona"] or "ТЫ — НЕОНИЯ" not in rules["neonia"]
            or any(route[1] not in kb or route[1] not in rules["neonia"]
                   for route in rules["routes"].values())):
        raise RuntimeError("Инструкции BUSINESS не подтверждены")
    rules["kb"] = hashlib.sha256(kb.encode()).hexdigest()[:12]
    return rules


def draft(card):
    rules = instructions()
    if (card["commercial_version"] != rules["version"] or card["kb"] != rules["kb"]
            or not 0 <= datetime.now(timezone.utc).timestamp()-card["publication_timestamp"] <= 172800
            or card["publication_author"] != card["telegram_id"]):
        raise ValueError("Требуется повторная проверка карточки")
    need, product, idea, question = rules["routes"][card["intent"]]
    if product != card["product"] or need != card["need"]:
        raise ValueError("Карточка устарела")
    return (f"{card['address']}, здравствуйте! Я Неона из Агентства W. "
            f"Увидела у вас «{card['observation']}». Есть идея — {idea}. {question}")
