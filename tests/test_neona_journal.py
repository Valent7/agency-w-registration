from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import neona_dialog_policy_v3 as policy
from neona_inbound_draft import _communication_reply


def turn(text, stage="idle", owner=policy.PILOT_OWNER):
    return policy._process_v3(
        SimpleNamespace(), owner, "Валентина", 111111, "", "", text,
        datetime.now(timezone.utc), {"stage": stage, "greeted": True,
                                     "context": {"keep": "slot"}},
    )


@pytest.mark.parametrize("text", [
    "А у агентства есть сайт?", "Есть ли у вас сайт?", "Ваш сайт?",
    "Где почитать об агентстве?", "Пришлите ссылку на журнал",
])
@pytest.mark.parametrize("stage", ["idle", "awaiting_confirmation"])
def test_direct_journal(text, stage):
    with patch.object(policy, "_call_reasoning_model", side_effect=AssertionError):
        reply, new_stage, _, context = turn(text, stage)
    assert reply.count(policy._JOURNAL) == 1
    assert "Время жить" in reply and "ИИ-агенты" in reply
    assert new_stage == stage and context["keep"] == "slot"
    assert _communication_reply(reply, text, context, stage) == reply


@pytest.mark.parametrize("text", [
    "У меня есть сайт", "Не присылайте ссылку на сайт", "Понятно",
    "Как ИИ поможет сделать сайт?", "Сайт не интересует",
])
def test_no_automatic_link(text):
    with patch.object(policy, "_call_reasoning_model", return_value='{"reply":"Хорошо."}'):
        assert "https://" not in turn(text)[0]


def test_partner_and_multiple_questions():
    with patch.object(policy, "verified_material_url", return_value=None):
        assert "https://" not in turn("Ваш сайт?", owner=222222)[0]
    with patch.object(policy, "verified_material_url", return_value=policy._JOURNAL+"?ref=W222222"), patch.object(
        policy, "_call_reasoning_model",
        return_value='{"reply":"В журнале [JOURNAL] есть пример. Вы контролируете ответы."}',
    ) as model:
        reply = turn("Где сайт и кто контролирует ответы?", owner=222222)[0]
    assert "[JOURNAL]" in model.call_args.args[1]
    assert "?ref=W222222" in reply and "контролируете" in reply


def test_real_policy_followup_to_consent():
    import json
    from neona_inbound_draft import _declines_meeting
    state = {"stage": "idle", "greeted": True, "context": {}}

    def run(message, reply="", action="continue"):
        with patch.object(policy, "_call_reasoning_model", return_value=json.dumps({
            "intent": "interest", "reply": reply, "action": action,
        })) as model:
            answer, stage, _, context = policy._process_v3(
                SimpleNamespace(), policy.PILOT_OWNER, "Валентина", 111111, "", "",
                message, datetime.now(timezone.utc), state,
            )
        answer = _communication_reply(answer, message, state["context"], stage)
        state.update(stage=stage, context={**context, "last_reply_text": answer})
        return answer, model

    with patch.object(policy.v2, "_offer_slots", return_value=("Варианты", "awaiting_slot_choice", {})) as slots:
        _, model = run("Что делает Агентство?", "ИИ помогает с рутиной.")
        prompt = model.call_args.args[1]
        assert "секретарь-референт Валентины" in prompt
        assert "СТАГИРИТ" in prompt and "НЕОНИЯ" in prompt
        assert "вообще не поднимай тему ИИ" not in prompt
        assert "Не проводи самостоятельные презентации" not in prompt
        answer, _ = run("Мне интересно, много переписки.",
                        "Можно разобрать частые вопросы. Хотите встретиться с Валентиной?",
                        "ask_meeting_consent")
        assert "Хотите" in answer and state["stage"] == "awaiting_meeting_consent"
        answer, _ = run("Зачем мне встреча?", "На встрече обсудим, какие ответы вы хотите проверять сами. Хотите встретиться?", "schedule_now")
        assert "проверять" in answer and "Хотите" not in answer
        assert state["stage"] == "idle"
        run("Да", "Хорошо.", "schedule_now")
        assert not _declines_meeting("Не хочу встречу, сколько стоит помощь?")
        answer, _ = run("Не хочу встречу, сколько стоит помощь?",
                        "Цена пока не подтверждена. Хотите встретиться?", "ask_meeting_consent")
        assert "Цена" in answer and "Хотите" not in answer
        assert state["context"]["telegram_meeting_declined"]
        slots.assert_not_called()
        answer, model = run("Хочу встречу")
        model.assert_not_called()
        slots.assert_called_once()
        assert answer == "Варианты"


@pytest.mark.parametrize("message", [
    "Интересно", "Не уверена", "Да, но сколько стоит?", "Да?", "Я сама могу ей позвонить",
    "А зачем мне встречаться?", "Мне надо подумать", "Что она мне расскажет?",
])
def test_interest_does_not_authorize_calendar(message):
    with patch.object(policy.v2, "_schedule_reply_v2", side_effect=AssertionError), patch.object(
            policy, "_call_reasoning_model", return_value='{"reply":"Объясню.", "action":"schedule_now"}'):
        assert turn(message, "awaiting_meeting_consent")[1] == "idle"


@pytest.mark.parametrize("message", ["Да, давайте", "Да", "Согласна на встречу", "Когда можно встретиться?"])
def test_accept_after_invite(message):
    with patch.object(policy.v2, "_offer_slots", return_value=("Выбор", "awaiting_slot_choice", {})):
        assert turn(message, "awaiting_meeting_consent")[1] == "awaiting_slot_choice"


def test_mid_booking_question_preserves_choice_without_confirmation():
    with patch.object(policy.v2, "_create_meeting", side_effect=AssertionError), patch.object(
            policy, "_call_reasoning_model", return_value='{"reply":"На встрече обсудим задачи."}'):
        reply, stage, _, ctx = turn("Зачем нужна встреча?", "awaiting_confirmation")
        assert stage == "collecting_meeting_details" and "обсудим" in reply
        assert ctx["keep"] == "slot"
