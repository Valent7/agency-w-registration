from datetime import datetime, timezone
from business_tg import instructions, draft


def test_questions_match_the_work():
    rules=instructions()
    texts=set()
    for excerpt, clue in [("Занимаюсь видеомонтажом","исходники"),("Провожу фотосессии","кадр"),
                          ("Работаю с мышлением","запрос"),("Привлекаю клиентов через блогеров","бриф")]:
        card=dict(commercial_version=rules["version"],kb=rules["kb"],publication_author=12,telegram_id=12,
                  publication_timestamp=datetime.now(timezone.utc).timestamp(),intent="service",address="Анна",
                  observation=excerpt,need=rules["routes"]["service"][0],product="Неона")
        text=draft(card)
        assert clue in text and text.endswith("?") and len(text)<350
        texts.add(text.split(". ",1)[-1])
    assert len(texts)==4
