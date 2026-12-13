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
