from unittest.mock import AsyncMock, patch

from telethon.tl.types import User

import neonia_selected_source as selected
from neonia_daily_source import matches_daily_batch


def test_participant_with_only_public_profile_can_enter_canonical_daily_batch():
    member = User(id=17, first_name="Марина", username="public_business_owner")
    repeat = User(id=18, first_name="Олег", username="previous_owner")
    chat = {"chat_id": 1866473691, "type": "Супергруппа", "title": "Golden Connect",
            "username": "GoldenConnect_Chat"}
    state = {"daily_source_mode": "chats", "selected_source_chat": chat["chat_id"], "chats": [chat]}
    progress = {"member_offset": 12}
    probe = AsyncMock(return_value=(
        [member, repeat], {17: "Основатель интернет-магазина", 18: "Владелец бизнеса"},
        [], progress, "",
    ))
    with patch.object(selected, "_read", probe), patch.object(selected, "_find_telegram_wait"), patch.object(
        selected.storage, "_telegram_api_credentials", return_value=(1, "test")
    ):
        cards, saved, report = selected.find_candidates(
            1, state, {"summary": "Владельцы бизнеса, онлайн-магазины"}, "offline", 5, {18},
        )
    assert [card["telegram_id"] for card in cards] == [17]
    assert cards[0]["business_evidence"] == ["https://t.me/public_business_owner"]
    assert report["search_diagnostic"]["members"] == 2
    assert report["search_diagnostic"]["publications"] == 0
    assert report["search_diagnostic"]["duplicates"] == 1
    assert saved[str(chat["chat_id"])]["member_offset"] == 12
    assert matches_daily_batch(report, "chats", chat["chat_id"])
    assert not matches_daily_batch(report, "chats", chat["chat_id"] + 1)


def test_open_invitation_is_not_a_personal_role_without_attribution():
    audience = selected._approved_activities({"summary": "Обучение партнёров, лидер команды"})
    assert selected._attributed_activity(audience, "Набор в команду, обучение новичков.") is None
    assert selected._attributed_activity(audience, "Светлана Орлова — наставник команды.", name="Светлана Орлова")


def test_role_needs_context_and_announcement_about_third_parties_is_not_attributed():
    audience = selected._approved_activities({"summary": "Владельцы бизнеса"})
    assert selected._attributed_activity(audience, "Founder.", profile=True) is None
    assert selected._attributed_activity(audience, "Церемония награждения основателей") is None
    assert selected._attributed_activity(audience, "Founder of Solidar Club.", profile=True)
