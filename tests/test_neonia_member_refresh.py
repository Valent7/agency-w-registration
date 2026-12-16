import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import neonia_selected_source as source


def read(checkpoint):
    client = AsyncMock()
    client.get_entity.return_value = SimpleNamespace(id=12, username="group")
    client.return_value = SimpleNamespace(participants=[SimpleNamespace(user_id=99)],
                                          users=[source.User(id=99, first_name="Test", username="test99")])
    async def empty(*args, **kwargs):
        if False:
            yield None
    client.iter_messages = empty
    with patch.object(source, "TelegramClient", return_value=client), patch.object(source, "StringSession"):
        members, bios, _, progress, _ = asyncio.run(source._read(
            "", 1, "", {"username": "group", "chat_id": 12}, checkpoint, {99}, set()))
    assert not bios
    return client, members, progress


def test_reopen_only_once_per_day_preserves_publication_history():
    old = dict(member_offset=22, members_exhausted=True, newest=16617, oldest=1,
               older_exhausted=True, qualified_pending=[{"telegram_id": 42}])
    client, members, current = read(old)
    assert client.await_count == 1 and client.await_args.args[0].offset == 0
    assert members[0].id == 99 and current["member_offset"] == 1
    assert old["member_offset"] == 22
    for key in ("newest", "oldest", "older_exhausted", "qualified_pending"):
        assert current[key] == old[key]
    assert read(current)[0].await_count == 0
    current["members_checked_day"] = "2001-01-01"
    assert read(current)[0].await_count == 1


def test_do_not_retry_restricted_lists_or_rewind_active_pagination():
    assert read(dict(members_exhausted=True, older_exhausted=True, member_stop="Telegram ограничил доступ к списку участников."))[0].await_count == 0
    assert read(dict(member_offset=12))[0].await_args.args[0].offset == 12


def test_new_member_reaches_card_and_previous_member_is_excluded():
    chat = dict(chat_id=12, title="Test", username="group", type="Группа")
    state = dict(daily_source_mode="chats", selected_source_chat=12, chats=[chat],
                 source_progress={"public_message_checkpoints": {"12": {
                     "members_exhausted": True, "member_offset": 22, "newest": 7, "older_exhausted": True}}})
    client = AsyncMock()
    client.get_entity.return_value = SimpleNamespace(id=12, username="group")
    page = SimpleNamespace(participants=[SimpleNamespace(user_id=i) for i in (99, 100)],
                           users=[source.User(id=i, first_name="Test", username=f"test{i}") for i in (99, 100)])
    client.side_effect = [page, SimpleNamespace(full_user=SimpleNamespace(about="Лидер команды сетевого бизнеса"))]
    async def empty(*args, **kwargs):
        if False:
            yield None
    client.iter_messages = empty
    with patch.object(source, "TelegramClient", return_value=client), patch.object(source, "StringSession"), \
         patch.object(source.storage, "_telegram_api_credentials", return_value=(1, "test")), \
         patch.object(source, "_find_telegram_wait"):
        cards, progress, report = source.find_candidates(
            1, state, {"summary": "Сетевой бизнес"}, "", 5, {99})
    assert report["candidate_ids"] == [100]
    assert cards[0]["business_evidence"] and cards[0]["source_chat_id"] == 12
    assert progress["12"]["newest"] == 7
    assert client.await_count == 2
