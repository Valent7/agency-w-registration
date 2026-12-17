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


def validate_card(card, rules):
    if (card["commercial_version"] != rules["version"] or card["kb"] != rules["kb"]
            or not 0 <= datetime.now(timezone.utc).timestamp()-card["publication_timestamp"] <= 172800
            or card["publication_author"] != card["telegram_id"]):
        raise ValueError("Требуется повторная проверка карточки")
    need, product, idea, question = rules["routes"][card["intent"]]
    if product != card["product"] or need != card["need"]:
        raise ValueError("Карточка устарела")
    return idea, question


def draft(card):
    rules = instructions()
    idea, question = validate_card(card, rules)
    observation = card["observation"]
    intro = f"{card['address']}, здравствуйте! Я Неона из Агентства W."
    if card["intent"] == "service":
        angles = (
            (r"видеомонтаж|монтаж\w* (?:видео|ролик)", "Про ваш видеомонтаж подумала вот что. Пока вы собираете ролик, можно уточнить у следующего клиента формат, сроки и какие исходники уже есть. Что ещё вы обычно спрашиваете до начала работы?"),
            (r"фотосесси|фотосъем|фотосъём|я фотограф", "Увидела ваш пост о съёмках. А если к первой беседе уже знать, какой кадр человек хочет получить и где будет его использовать? С чего вы обычно начинаете обсуждение съёмки?"),
            (r"квартир|недвижим|ри[еэ]лтор", "Прочитала ваш пост о недвижимости. А если к разговору уже знать, чем покупатель готов поступиться, а чем точно нет? Какой вопрос вы бы задали ему первым?"),
            (r"преподаю|репетитор|уроки|обучаю ", "Вы пишете о занятиях. До первой встречи можно выяснить, зачем человек пришёл учиться и где ему труднее всего. Какой ответ помог бы вам подготовить первый урок?"),
            (r"бухгалтер|отчетност|отчётност", "Вижу, вы работаете с бухгалтерскими задачами. Как вам идея заранее собирать в переписке короткое описание задачи без передачи документов? Что стоит уточнить первым делом?"),
            (r"дизайн\w* интерьер|интерьер", "Вы упомянули интерьеры. Представила, как заказчик ещё до встречи описывает привычки, которые важно учесть в проекте. О чём из повседневной жизни вы спрашиваете вначале?"),
            (r"экскурси|путешестви|организую тур", "Прочитала о вашей работе с путешествиями. А если ещё до разговора узнать, ради каких впечатлений человек собирается в поездку? Что вы спрашиваете, чтобы подобрать маршрут?"),
        )
        for pattern, angle in angles:
            if re.search(pattern, observation, re.I):
                return f"{intro} {angle}"
    if re.search(r"через блогер|реклам\w* у блогер|инфлюенсер",observation,re.I):
        return (f"{intro} Вы пишете о работе с блогерами. Представила короткий бриф прямо в переписке — "
                "к началу разговора уже известны аудитория и задача кампании. "
                "Какой вопрос вы бы поставили первым?")
    if re.search(r"e-?commerce|интернет.магазин|онлайн.магазин",observation,re.I):
        return (f"{intro} Увидела вашу публикацию об электронной торговле. "
                "Как вам идея дать покупателю возможность разобраться с выбором в коротком диалоге ещё до заказа? "
                "С какого вопроса стоит начать?")
    if re.search(r"мышлени", observation, re.I):
        return (f"{intro} Вы пишете о работе с мышлением. А если до первой встречи "
                "человек сможет спокойно сформулировать, что хочет изменить, и принести вам уже ясный запрос? "
                "Показать, как мог бы начаться такой разговор?")
    if card["intent"] == "study":
        if re.search(r"ЕГЭ|ОГЭ",observation,re.I):
            exam = re.search(r"ЕГЭ|ОГЭ",observation,re.I).group().upper()
            topic = " по английскому" if "английск" in observation.lower() else ""
            return (f"{intro} Увидела ваш набор на подготовку к {exam}{topic}. "
                    "Как насчёт страницы, где ученик сразу увидит, с каким уровнем стоит начинать "
                    "и как устроены занятия? Показать набросок для вашего набора?")
        if re.search(r"онлайн|дистанционн",observation,re.I) and re.search(r"английск",observation,re.I):
            return (f"{intro} Вы набираете учеников на английский онлайн. "
                    "А если знакомство начать с вопроса «Где вы хотите заговорить по-английски?» "
                    "Из ответа можно собрать короткое приглашение на первый урок. Хотите посмотреть пример?")

        return (f"{intro} Вижу у вас «{observation}». Представьте, что ещё до переписки "
                "будущий участник может понять, подходит ли ему формат. "
                "Показать, как это объяснить на одной странице?")
    if card["intent"] == "team":
        return (f"{intro} Прочитала «{observation}». Как вам идея начинать разговор с будущим "
                "партнёром с темы, о которой он сам недавно написал? Могу показать пример?")
    if card["intent"] == "booking":
        return (f"{intro} Увидела «{observation}». Пока вы на встрече, следующий клиент "
                "мог бы получить ответы о записи. Какой вопрос вам задают чаще всего?")
    return f"{intro} В вашем сообщении заметила «{observation}». Подумала, что {idea}. {question}"
