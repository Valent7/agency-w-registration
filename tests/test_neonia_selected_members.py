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


def test_saved_cursor_reads_older_and_newer_without_restarting_member_page():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock

    author = User(id=19, first_name="Марина", username="another_public_owner")
    new_message = SimpleNamespace(id=220, sender=author, fwd_from=None, via_bot_id=None)
    older_message = SimpleNamespace(id=100, sender=None)
    client = AsyncMock()
    client.get_entity.return_value = SimpleNamespace(id=123, username="selected_group")
    client.return_value = SimpleNamespace(full_user=SimpleNamespace(about="Основатель студии дизайна."))
    calls = []

    async def messages(_entity, **kwargs):
        calls.append(kwargs)
        yield new_message if kwargs.get("min_id") else older_message

    client.iter_messages = messages
    checkpoint = {"member_offset": 22, "members_exhausted": True, "newest": 200, "oldest": 120}
    with patch.object(selected, "TelegramClient", Mock(return_value=client)):
        members, bios, result, after, _ = asyncio.run(
            selected._read("", 1, "test", {"chat_id": 123, "username": "selected_group"},
                           checkpoint, set(), set())
        )
    assert members == []
    assert [item.id for item in result] == [220, 100]
    assert calls == [{"limit": 30, "min_id": 200, "reverse": True},
                     {"limit": 59, "offset_id": 120}]
    assert bios[19] == "Основатель студии дизайна."
    assert after["member_offset"] == 22
    assert (after["newest"], after["oldest"]) == (220, 100)


def test_same_display_name_with_different_public_identity_is_not_a_repeat():
    member = User(id=17, first_name="Марина", username="distinct_owner")
    chat = {"chat_id": 123, "type": "Супергруппа", "title": "Golden Connect", "username": "selected_group"}
    state = {"daily_source_mode": "chats", "selected_source_chat": 123, "chats": [chat],
             "candidates": [{"telegram_id": 18, "name": "Марина", "username": "previous_owner"}]}
    probe = AsyncMock(return_value=(
        [member], {17: "Основатель студии дизайна."}, [], {}, "",
    ))
    with patch.object(selected, "_read", probe), patch.object(selected, "_find_telegram_wait"), patch.object(
        selected.storage, "_telegram_api_credentials", return_value=(1, "test")
    ):
        cards, _, report = selected.find_candidates(
            1, state, {"summary": "Владельцы бизнеса"}, "offline", 5, {18},
        )
    assert [card["telegram_id"] for card in cards] == [17]
    assert report["search_diagnostic"]["duplicates"] == 0


def test_named_self_introduction_with_optional_pronoun_matches_approved_role():
    audience = selected._approved_activities({"summary": "Обучение партнёров, лидер команды"})
    for intro in ("Я Елена Сыслова", "Елена Сыслова"):
        assert selected._attributed_activity(
            audience, f"{intro}, куратор по формированию цепочки Солидар.",
            name="Елена Сыслова",
        )


def test_public_self_introduction_can_relate_role_without_matching_display_alias():
    audience = selected._approved_activities({"summary": "Обучение партнёров, лидер команды"})
    assert selected._attributed_activity(
        audience, "Я Елена Сыслова, куратор по формированию цепочки Солидар.",
        name="Elena Syslova",
    )
    assert selected._attributed_activity(
        audience, "В гостях Елена Сыслова, куратор по формированию цепочки Солидар.",
        name="Elena Syslova",
    ) is None


def test_membership_and_original_publication_allow_introductions_without_profession():
    from types import SimpleNamespace
    from datetime import datetime, timezone

    def person(i, **flags):
        return User(id=i, first_name=f"Участник {i}", username=f"golden_{i}", **flags)

    member, former, bot, suspect, blocked, author, forwarder = (
        person(1), person(2), person(3, bot=True), person(4, scam=True),
        person(5), person(6), person(7),
    )
    now = datetime.now(timezone.utc)
    messages = [
        SimpleNamespace(id=9, sender=author, fwd_from=None, via_bot_id=None, message="Спасибо!", date=now),
        SimpleNamespace(id=10, sender=forwarder, fwd_from=True, via_bot_id=None, message="Пересылка", date=now),
    ]
    chat = {"chat_id": 123, "type": "Супергруппа", "title": "Golden Connect", "username": "selected_group"}
    state = {"daily_source_mode": "chats", "selected_source_chat": 123, "chats": [chat]}
    probe = AsyncMock(return_value=([member, former, bot, suspect, blocked], {}, messages, {}, ""))
    with patch.object(selected, "_read", probe), patch.object(selected, "_find_telegram_wait"), patch.object(
        selected.storage, "_telegram_api_credentials", return_value=(1, "test")
    ):
        cards, _, report = selected.find_candidates(
            1, state, {"summary": "Утверждённое описание аудитории"}, "offline", 5, {2, 5},
        )
    assert [card["telegram_id"] for card in cards] == [1, 6]
    assert all("Профессиональная деятельность не подтверждена" in card["public_info"] for card in cards)
    assert all("audience_segment" not in card and "possible_product_benefit" not in card for card in cards)
    assert report["search_diagnostic"]["qualified"] == 0
    assert report["search_diagnostic"]["suggested"] == 2
