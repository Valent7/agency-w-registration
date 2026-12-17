from datetime import datetime, timezone
from unittest.mock import patch
import pytest
import business_tg as policy
from neonia_intent import analyze

LABELS = {
    "booking": ["Открываю запись на январь", "Веду запись на приём", "У меня свободное окошко на процедуру", "Принимаю запись на съёмку", "Я косметолог. Записываю на сеанс"],
    "study": ["Набираю новую группу", "Запускаю новый курс", "Открываю поток для мастеров", "Провожу мастер-класс по керамике", "Приглашаю на вебинар о путешествиях"],
    "team": ["Приглашаю в свою команду","Развиваю сетевой бизнес","Ищу партнеров в проект"],
    "shop": ["В моём магазине новая коллекция","Принимаю заказы на пошив","Изготавливаю изделия из гипса"],
    "reply":["Я юрист. Не успеваю отвечать всем","Я бухгалтер. Завалена заявками"],
    "content":["Я психолог. Давно ничего не публиковала","Я гид. Нет времени вести канал"],
    "service":["Помогаю подобрать квартиру","Консультирую по страхованию","Я флорист. Работаю с отелями","Организую экскурсии в Берлине","Вчера попробовал ChatGPT. Провожу консультации по питанию"],
    None:["Не успеваю отвечать всем","Давно ничего не публиковала","Спасибо за интересную беседу","Я хочу открыть курс","Ищу работу консультантом","Я не провожу занятия","Вы набираете группу?","Моя подруга открывает запись","Репост. Набираю новую группу","Пример сообщения. Запускаю новый курс","По просьбе коллеги приглашаю в свою команду","Я разработчик ПО. Набираю группу","Я программист. Запускаю новый курс","Создаю ИИ-агентов. Веду запись на январь","Я эксперт по автоматизации. Провожу занятия","Обучаю ChatGPT. Приглашаю на вебинар","Приглашаю в команду. Гарантирую доход","Продаю крипту. Набираю группу","Предлагаю услуги рассылки по чатам","Я фотограф","Подскажите хорошего психолога","Ищу клиентов для подруги","Если я набираю группу, то весной","Набираю группу друзей","Запускаю новый курс?"],
}


def check(text, age=0):
    author=dict(name="Анна",username="test_user",telegram_id=2,source_chat_id=3,
                professional_messages=[dict(text=text,url="https://t.me/group/99",
                    timestamp=datetime.now(timezone.utc).timestamp()-age)])
    return analyze(author,dict(chat_id=3,public_username="group",title="Test"),policy.instructions())[0]


@pytest.mark.parametrize("text,label",[(t,k) for k,v in LABELS.items() for t in v])
def test_label(text,label):
    card=check(text)
    assert (card and card["intent"])==label
    if card:
        assert card["observation"] in text
        expected = {"Помогаю подобрать квартиру":"недвижимости",
                    "Организую экскурсии в Берлине":"маршрут"}.get(text,card["observation"])
        assert expected in card["neona_draft"]


def test_stale():
    assert not check("Открываю запись на январь",172801)
    assert not check("Открываю запись на январь",-60)
    with patch.object(policy,"DIGEST","bad"),pytest.raises(RuntimeError):
        check("Открываю запись на январь")


def test_vacancy_and_specialist():
    assert not check("Ищем SMM-специалиста в команду женского блога")
    assert not check("Ищу в команду менеджера")
    card=check("Я практик, работаю с мышлением и личной стратегией")
    assert card["intent"]=="service" and "мышлением" in card["neona_draft"]


def test_no_provider_or_replayed_vacancy():
    from neonia_intent import saved_rejection
    assert saved_rejection(dict(observation="Ищем SMM-специалиста в команду проекта"))=="hiring"
    assert saved_rejection(dict(observation="Помогаю специалистам автоматизировать приём заявок"))=="automation_provider"
    assert not saved_rejection(dict(observation="Упомянула ChatGPT. Провожу консультации по питанию"))


def test_teacher_not_student():
    from neonia_intent import saved_rejection
    text="Мы с коллегами записались на обучающий курс массажа"
    assert not check(text)
    assert saved_rejection(dict(intent="study",observation=text))
    assert not check("Они запускают новый курс в январе")
    assert check("Я владелица цветочной мастерской")["intent"]=="service"
    assert check("Шью одежду на заказ")["intent"]=="service"
