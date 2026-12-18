"""Compose evidence from the author's own statements, role and business action."""
import re
from datetime import datetime, timezone
from business_tg import draft
from neonia_delegation_policy import risk_signal


def has(pattern, text):
    return re.search(r"\b(?:" + pattern + r")", text, re.I)


def hiring(text):
    return has(r"ваканси|заработная плата|резюме|зарплат|в штат|график работы|поиск сотрудник|"
               r"(?:ищу|ищем|нужен|требуется|набираю|приглашаю).{0,55}(?:smm|смм|менеджер|специалист|сотрудник|ассистент|помощни|администратор|работник|дизайнер|копирайтер|продавц|редактор)",text)


def reject(text):
    if has(r"автоматизи(?:рую|руем)|внедрени\w* (?:ии|бот|crm)|автоматизаци\w* (?:при[её]ма|продаж|маркетинга|процессов)|"
           r"(?:помогаю|предлагаю|оказываю|создаю|настраиваю|обучаю|внедряю|занимаюсь).{0,180}(?:автоматиз|нейросет|чат.?бот|ии.агент|ботов|разработк\w* сайт)",text):
        return "automation_provider"
    if hiring(text):
        return "hiring"
    if (risk_signal(text) or has(r"разработчик\w* (?:по\b|программ|прилож|игр|бот|сайт|ии\b)|"
            r"программист|разработчик(?:\s*$|[.,!])|разработка (?:сайт|по\b|прилож|бот)|автоматизатор|эксперт (?:в области )?искусственного интеллекта|пассивный доход|без опыта|легкий заработок|массовая рассылка|деньги за|заработок от|доход от \d|быстрый заработок|ежедневные выплаты|нейроспециалист|нейросетолог|нейроэксперт|(?:ии|ai)[ -](?:эксперт|инженер|агент|разработчик|специалист)|"
            r"(?:эксперт|специалист|обучаю|наставник|консультирую) (?:по |в )?(?:ии\b|нейросет|chatgpt|автоматизац)|"
            r"(?:создаю|разрабатыва|внедря|продаю|обучаю|предлагаю|делаю).{0,55}(?:чат.?бот|нейросет|искусственн\w* интеллект|ии\b|автоматизац|приложени|программное обеспечение)|"
            r"автоматизирую|автоматизация бизнеса|software (?:developer|engineer)|заработок без|быстрый доход|крипт|казино|ставки на спорт|"
            r"рассылк\w* по чат|оплат\w* за лайк|легкие деньги|без вложений|гаранти\w* результат",text)
            or any(len(re.findall(r"https?://",line)) > 3 for line in text.splitlines())):
        return "risk_or_provider"


def saved_rejection(item):
    if item.get("intent")=="study" and not infer(item.get("observation",""),""):
        return "not_teacher"
    return reject("\n".join([item.get("observation",""),
            *(x.get("text","") for x in item.get("professional_messages",[]))]).lower())


def clauses(text):
    if has(r"репост|чужой пост|пишет подруга|от имени|делюсь объявлением|передаю объявление|подруга приглаша|партнерская ссылка|переслан|цитат|по просьбе|чужая реклама|передаю слова|пример сообщения|меня попросили|публикую за|подруга пишет",text):
        return
    for part in re.split(r"[\n.!;]+",text):
        part = part.strip(" \t•—-")
        if (len(part)<9 or "?" in part or re.search('[«»“”"<>]',part)
                or has(r"(?:я |мы )?(?:не |бы |планирую |хочу |раньше |если |мечтаю |больше не )(?!успева|публиковал)|"
                       r"он[аи]? |моя подруга|друзья приглашают|ищу работу|отменяю|закрываю запись|для примера",part)):
            continue
        yield part


# Intent is the intersection of an owned action and its object, not a job list.
def infer(part, role):
    p = part.lower().replace("ё","е")
    def match(a,b):
        return has("(?:"+a+r")\b",p) and has(b,p)
    if has(r"записал(?:ась|ся|ись)|прош(?:ла|ел|ли) курс|прохожу обучение|купил[аи]? курс|учусь на|посетил[аи]? |мне предложили|участвую в|приглашают|проводят|предлагают|обучают|помогают",p):
        return None
    if not has(r"игр|футбол|спорт|ваканси|резюме|для подруги|для друга|по просьбе", p) and has(
            r"(?:развиваю|строю|расширяю|формирую|набираю) (?:свою |нашу )?(?:команду в (?:млм|mlm|сетевом бизнесе|сетевом маркетинге)|сетевую команду)|"
            r"(?:ищу|приглашаю|набираю) (?:новых )?партнеров для (?:развития|расширения) (?:моей|своей|нашей) (?:сетевой )?команды|"
            r"(?:обучаю|сопровождаю) (?:новичков|партнеров) в (?:моей|своей|нашей) сетевой команде", p):
        return "team","Развитие команды и поиск партнёров"
    if match(r"набираю|ищу|ищем|приглашаю|расширяю|строю|развиваю|открываю|формирую",r"партнер\w* в|в (?:свою |нашу )команд|сетев\w* (?:бизнес|маркетинг)|команду партн"):
        if not has(r"в команд\w* (?:игр|для игр|по футбол)|ваканси|резюме",p):
            return "team","Развитие команды и поиск партнёров"
    if match(r"запускаю|стартую|открываю|набираю|приглашаю|провожу|обучаю|веду|начинаю|организую|объявляю",r"курс|вебинар|интенсив|мастер.?класс|ученик|поток|обучен|тренинг|заняти|семинар|воркшоп|группу\b"):
        if not has(r"группу (?:друзей|для общения|в телеграм|в чат|в поход)|бесплатный розыгрыш",p):
            return "study","Набор группы" if "группу" in p else "Обучение и занятия"
    if match(r"открываю|открыла|открыл|веду|начинаю|принимаю|приглашаю|записываю|ко мне|у меня",r"запис|прием|процедур|сеанс|съемк|консультаци|окошк|свободн\w* (?:мест|врем)"):
        return "booking","Приём клиентов по записи"
    if match(r"принимаю|собираю|изготавливаю|продаю|доставляю|предлагаю|в нашем|в моем",r"заказ|доставк|магазин|издели|товар|коллекци|оптом"):
        return "shop","Продажи и работа с заказами"
    if match(r"создаю|изготавливаю|делаю|шьем|шью|готовлю|разрабатываю|оформляю|рисую|снимаю|проектирую|выполняю|ремонтирую|строим|производим|продаем",r"на заказ|интерьер|портрет|торт|праздник|украшени|мебель|фото|видео|дом\b|помещени|ремонт|издели|одежд|букет|для бизнеса|для клиент"):
        return "service","Производство и услуги на заказ"
    if match(r"я владелец|я владелица|я основатель|я основательница|руковожу|у меня свой|у меня своя|я управляю|мой бизнес",r"школ|клуб|ателье|салон|студи|фабрик|производств|агентств|клиник|мастерск|бюро|пекарн|компани|магазин|предприяти"):
        return "service","Управление собственным делом"
    if role and match(r"не успеваю|завалена|завален|не хватает времени",r"ответ|отвеч|сообщени|заявк|переписк"):
        return "reply",role
    if role and match(r"давно|некогда|не успеваю|нет времени",r"публиков|вести канал|контент|посты"):
        return "content",role
    if match(r"я провожу|приглашаю на|открыта запись|можно записаться ко мне|у меня есть|мои услуги|я предлагаю|ко мне за",r"консультаци|диагностик|встречу|разбор|практику|семинар|сеанс|услуг|прием|процедур|фотосесси"):
        return "service","Индивидуальные услуги"
    if match(r"консультирую|беру|провожу|веду|сопровождаю|организую|оказываю|подбираю|приглашаю|помогаю|предлагаю|обучаю|создаю|делаю|работаю",r"клиент|услуг|консультаци|практик|сесси|мероприяти|тур\b|туры|экскурси|путешестви|квартир|недвижим|фотосесси|дизайн|свадьб|страхован|макияж|маникюр|массаж|бизнес|предпринимател|сопровожден|урок|проект|под заказ"):
        return "service","Оказание услуг"
    if match(r"помогаю|работаю с|провожу|веду|сопровождаю|обучаю|специализируюсь|приглашаю на",r"мышлени|самооценк|стратеги|питани|психолог|коуч|тревог|родител|специалист|команд|отношени|женщин|эксперт|наставнич|индивидуальн|обучени|разбор|практикум|бизнес|продвижени|личн\w* бренд|подростк|финанс|трансформац|собственник|владельц"):
        return "service","Профессиональное сопровождение"
    if role and has(r"я (?:сертифицированн\w+ |практикующ\w+ |дипломированн\w+ )?"+re.escape(role)+r"\b",p) and has(r"опыт|стаж|практик|работаю|прием|лет\b|специализац|индивидуальн|обращайтесь|запис|консультац|помогаю|сопровождаю",p):
        return "service",role
    if role and has(r"(?:консультирую|провожу|обучаю|работаю с|помогаю|принимаю|мои услуги|предлагаю|приглашаю на|запишитесь|ко мне на|мои клиенты|беру в работу)\b",p):
        return "service",role


# Only exact, non-commercial acknowledgements can be common across
# unrelated speakers. Never exempt a link, invitation or repeated ad.
_SOCIAL = frozenset({"спасибо", "спасибо большое", "большое спасибо", "добрый день",
                     "здравствуйте", "доброе утро", "добрый вечер", "всем привет",
                     "привет", "благодарю", "да", "нет", "ок", "хорошо"})


def review_author(author, group, rules, frequencies, normalize):
    messages = author.get("professional_messages") or []
    for m in messages:
        key = normalize(m["text"])
        if frequencies[key] > 3 and key and key not in _SOCIAL:
            return None, "duplicate_spam"
    # Retain all risk, hiring, identity, authorship, freshness and link
    # checks before selecting evidence, even outside the saved snippets.
    card, reason = analyze(author, group, rules)
    if card:
        chosen = card["business_evidence"][0]
        saved = sorted(messages, key=lambda m: m.get("url") != chosen)[:4]
        card["professional_messages"] = saved
        card["group_messages"] = [m["text"] for m in saved]
    return card, reason


def analyze(author, group, rules):
    name = re.findall(r"[А-Яа-яЁёA-Za-z][А-Яа-яЁёA-Za-z’-]{1,23}",author.get("first_name") or author.get("name") or "")
    if not name or name[0].lower() in {*rules["roles"],"без","бизнес","работа","ольгабот","чат","школа","студия","агентство","магазин","канал","услуги","онлайн","центр"} or not re.fullmatch(r"[А-Яа-яЁёA-Za-z][А-Яа-яЁёA-Za-z’-]{1,23}",name[0]):
        return None,"unusable_name"
    records = author.get("professional_messages") or []
    bio = author.get("author_bio","")
    raw = "\n".join([bio,author.get("name",""),*(m["text"] for m in records)])
    reason = reject(raw.lower().replace("ё","е"))
    if reason:
        return None,reason
    valid = []
    prefix = "https://t.me/"+group["public_username"].lstrip("@")+"/"
    for m in records:
        if (author["source_chat_id"] == group["chat_id"] and isinstance(m.get("timestamp"),(int,float))
                and 0 <= datetime.now(timezone.utc).timestamp()-m["timestamp"] <= 172800
                and re.fullmatch(re.escape(prefix)+r"[1-9]\d*",m.get("url",""),re.I)):
            valid.append(m)
    if not valid:
        return None,"missing_recent_link"
    role = ""
    for field in [bio,author.get("name",""),*(m["text"] for m in valid)]:
        for part in re.split(r"[\n.!|,;]+",field.lower()):
            words = re.findall("[а-яё]+",part)
            if words and words[0] in ("я","работаю"):
                words = words[1:]
            if words and words[0] in ("сертифицированный","практикующий","дипломированный"):
                words = words[1:]
            if words and words[0] in rules["roles"]:
                role = words[0]
                break
        if role:
            break
    for m in valid:
        for part in clauses(m["text"]):
            result = infer(part,role)
            if not result:
                continue
            # Keep the business action rather than copying the entire introduction.
            short = re.split(r"[,;] *(?=(?:я )?(?:работаю с|помогаю|провожу|открываю|приглашаю|набираю|веду |консультирую))",part,flags=re.I)[-1]
            if infer(short,role)==result:
                part = short
            excerpt = re.split(r"https?://|@\w+|\+?\d[\d ()-]{7,}|t\.me/",part)[0].strip(" ,:—")
            if len(excerpt)<9 or infer(excerpt,role)!=result:
                continue
            if len(excerpt)>110:
                excerpt = excerpt[:109].rsplit(" ",1)[0]+"…"
                if infer(excerpt,role)!=result:
                    continue
            intent,activity = result
            need,product,idea,question = rules["routes"][intent]
            day = datetime.fromtimestamp(m["timestamp"],timezone.utc).date().isoformat()
            card = {**author,"additional_source":True,"commercial_version":rules["version"],
                    "kb":rules["kb"],"publication_timestamp":m["timestamp"],"publication_author":author["telegram_id"],
                    "profile_url":"https://t.me/"+author["username"],"business_evidence":[m["url"]],
                    "address":name[0],"intent":intent,"observation":excerpt,"need":need,"product":product,
                    "category":"Потенциальный партнёр" if intent=="team" else "Потенциальный клиент",
                    "audience_segment":role.capitalize() if role else activity,
                    "public_info":f"Авторская публикация {day} UTC · «{excerpt}»",
                    "telegram_activity_label":f"Публикация {day} · {group['title']}",
                    "recommendation":f"{activity} · «{excerpt}»",
                    "possible_product_benefit":f"{need} · {product} — {idea}",
                    "conversation_starter":question,"status":"Выдан Неонией","work_state":"available"}
            card["classifier"] = "context-2"
            card.pop("author_bio",None)
            card["neona_draft"] = draft(card)
            return card,intent
    return None,"no_owned_action"
