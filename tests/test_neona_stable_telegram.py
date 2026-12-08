import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from telethon.tl.types import UpdateShortSentMessage

import neona_inbound_draft as inbound
import neona_telegram_dialogs as core
from neonia_delegation_policy import PILOT_OWNER


NOW = datetime(2026, 12, 6, 10, tzinfo=timezone.utc)
CONTACT = 123456


def event(message="да", identifier=22, *, out=False):
    return SimpleNamespace(id=identifier, date=NOW, message=message, out=out,
                           is_private=True, sender_id=CONTACT)


def add_history(client, messages):
    async def iter_messages(entity, *, min_id):
        for message in reversed(messages):
            if message.id > min_id:
                yield message

    client.iter_messages = iter_messages


def state():
    return {"owner_telegram_id": PILOT_OWNER, "contact_telegram_id": CONTACT,
            "updated_at": "base", "last_incoming_message_id": 20, "stage": "idle",
            "context": {"channel": "telegram", "telegram_followup_mode": "allowed",
                        "confirmed_outbound_id": 20, "relationship_memory": {"facts": ["kept"]}}}


def test_cutover_requires_explicit_owner_date_and_cleared_audit(monkeypatch):
    monkeypatch.setenv("NEONA_TELEGRAM_AUTO_OWNER_ID", str(PILOT_OWNER))
    monkeypatch.setenv("NEONA_TELEGRAM_AUTO_AFTER", NOW.isoformat())
    monkeypatch.setenv("NEONA_TELEGRAM_ACCEPTANCE_OWNER_ID", str(PILOT_OWNER))
    assert core.telegram_automatic_cutover(PILOT_OWNER) is None
    monkeypatch.delenv("NEONA_TELEGRAM_ACCEPTANCE_OWNER_ID")
    assert core.telegram_automatic_cutover(PILOT_OWNER) == NOW
    assert core.telegram_automatic_cutover(42) is None


def test_audit_admits_only_explicit_draft_mode(monkeypatch):
    monkeypatch.setenv("NEONA_TELEGRAM_AUTO_OWNER_ID", str(PILOT_OWNER))
    monkeypatch.setenv("NEONA_TELEGRAM_AUTO_AFTER", NOW.isoformat())
    monkeypatch.setenv("NEONA_TELEGRAM_ACCEPTANCE_OWNER_ID", str(PILOT_OWNER))
    monkeypatch.setenv("NEONA_TELEGRAM_DRAFT_AFTER", NOW.isoformat())
    assert core.telegram_draft_cutover(PILOT_OWNER) == NOW
    assert core.telegram_automatic_cutover(PILOT_OWNER) is None
    assert core.telegram_draft_cutover(42) is None


def test_closed_dialogs_including_director_exclusion_cannot_run(monkeypatch):
    monkeypatch.setenv("NEONA_TELEGRAM_EXCLUDED_CONTACT_IDS", "123456")
    assert not inbound.followup_allowed(state(), CONTACT)
    monkeypatch.delenv("NEONA_TELEGRAM_EXCLUDED_CONTACT_IDS")
    row = state()
    row["context"]["last_reply_text"] = "Больше не буду продолжать беседу."
    assert not inbound.followup_allowed(row, CONTACT)
    row = state()
    row["context"]["contact_boundary"] = "do_not_contact"
    assert not inbound.followup_allowed(row, CONTACT)


@pytest.mark.parametrize("kind", ["text", "voice", "video"])
def test_worker_uses_dedicated_finance_persists_context_and_never_retries(kind, monkeypatch):
    row = state()
    incoming = event()
    outgoing = event("Приглашаю на эфир", 20, out=True)
    entity = SimpleNamespace(id=CONTACT, first_name="Татьяна", username="")
    client = AsyncMock()
    add_history(client, [outgoing, incoming])

    async def get_messages(peer, **kwargs):
        return [outgoing, incoming] if "min_id" in kwargs else [incoming]
    client.get_messages.side_effect = get_messages
    client.return_value = UpdateShortSentMessage(id=23, pts=1, pts_count=1, date=NOW, out=True)

    def save(config, previous, context, **progress):
        row.update(progress, context=context, updated_at=str(save_mock.call_count))
        return dict(row)

    async def read(config, message):
        assert config.openai_api_key == "text-key"
        assert config.transcription_api_key == "audio-key"
        assert config.inbound_finance is not None
        return f"normalized {kind}"

    def process(config, owner, owner_name, contact, name, username, text, date, before):
        assert text == f"normalized {kind}"
        assert "Приглашаю на эфир" in before["context"]["recent_dialog_text"]
        return "Спасибо, Татьяна!", "idle", True, before["context"]

    monkeypatch.setenv("NEONA_OPENAI_API_KEY", "text-key")
    monkeypatch.setenv("NEONA_TRANSCRIPTION_OPENAI_API_KEY", "audio-key")
    config = core.Config("url", "secret", "fernet", 1, "hash", "shared-key")
    save_mock = Mock(side_effect=save)
    with patch.object(core, "telegram_automatic_cutover", return_value=NOW), \
         patch.object(core, "_incoming_message_text", side_effect=read), \
         patch.object(core, "_process_message", side_effect=process), \
         patch.object(core, "_dialog_state", side_effect=lambda *a: dict(row)), \
         patch.object(core, "_verified_sent_message", return_value=True), \
         patch.object(inbound, "_save_attempt", save_mock):
        assert asyncio.run(inbound.process_telegram_turn(config, client, entity, dict(row), incoming, "Валентина"))
        assert not asyncio.run(inbound.process_telegram_turn(config, client, entity, dict(row), incoming, "Валентина"))
    assert client.await_count == 1
    assert row["last_incoming_message_id"] == 22
    assert row["context"]["last_reply_id"] == 23
    assert row["context"]["relationship_memory"]["facts"] == ["kept"]


def test_owner_reply_suppresses_generation():
    incoming = event()
    client = AsyncMock()
    add_history(client, [])
    client.get_messages.return_value = [event("Ответ владельца", 23, out=True)]
    with patch.object(core, "telegram_automatic_cutover", return_value=NOW), \
         patch.object(core, "_incoming_message_text") as read, \
         patch.object(inbound, "_save_attempt") as save:
        assert not asyncio.run(inbound.process_telegram_turn(
            None, client, SimpleNamespace(id=CONTACT), state(), incoming, "Валентина",
        ))
    read.assert_not_called()
    save.assert_not_called()


@pytest.mark.parametrize("text", [
    "Стоп!", "Stop.", "Please, stop", "Стоп, пожалуйста.", "Перестаньте мне писать",
    "Прошу не связываться со мной.", "Don't text me again", "Please stop contacting me.",
    "Не мешай разговаривать!", "Пожалуйста, не мешайте нам общаться.",
    "Не вмешивайся в наш разговор.",
])
def test_stop_survives_later_messages_and_owner_takeover(text):
    row = state()
    client = AsyncMock()
    add_history(client, [
        event(text, 21), event("Ответ владельца", 22, out=True),
        event("Более позднее сообщение", 23),
    ])

    def save(config, previous, context, **progress):
        return {**previous, **progress, "context": context}

    with patch.object(inbound, "_save_attempt", side_effect=save):
        result = asyncio.run(inbound.inspect_telegram_boundaries(None, client, CONTACT, row))
    assert result["stage"] == "contact_closed"
    assert result["context"]["contact_stop_message_id"] == 21
    assert inbound.contact_excluded(result, CONTACT)
    client.assert_not_awaited()


@pytest.mark.parametrize("text", ["Stop by tomorrow", "На этом стоп-кадре", "Не могу встретиться завтра"])
def test_other_topics_are_not_contact_opt_out(text):
    assert not inbound.stop_requested(text)


def test_owner_pause_survives_later_inbound_and_resume_requires_owner():
    row = state()
    client = AsyncMock()
    add_history(client, [event("Ручной ответ", 21, out=True), event("Спасибо", 22)])
    client.get_me.return_value = SimpleNamespace(id=PILOT_OWNER)
    row["context"]["inbound_draft_attempts"] = {"20": {"reply_id": 21}}
    with patch.object(inbound, "_save_attempt", side_effect=lambda c, s, ctx, **p: {
        **s, **p, "context": ctx,
    }):
        known = asyncio.run(inbound.inspect_telegram_boundaries(None, client, CONTACT, row))
    assert inbound.followup_allowed(known, CONTACT)
    del row["context"]["inbound_draft_attempts"]
    with patch.object(inbound, "_save_attempt", side_effect=lambda c, s, ctx, **p: {
        **s, **p, "context": ctx,
    }) as save:
        paused = asyncio.run(inbound.inspect_telegram_boundaries(None, client, CONTACT, row))
        assert not inbound.followup_allowed(paused, CONTACT)
        with patch.object(core, "_dialog_state", return_value=paused):
            asyncio.run(inbound.resume_telegram_dialog(None, client, PILOT_OWNER, CONTACT))
            assert save.call_args.kwargs["last_incoming_message_id"] == 22
            assert not save.call_args.args[2]["telegram_owner_paused"]
            add_history(client, [event("Stop", 24)])
            with pytest.raises(core.DialogError):
                asyncio.run(inbound.resume_telegram_dialog(None, client, PILOT_OWNER, CONTACT))


def test_opt_out_after_preparation_blocks_transport(monkeypatch):
    row = state()
    incoming = event("Расскажите подробнее")
    client = AsyncMock()
    add_history(client, [incoming])
    client.get_messages.return_value = [incoming]

    def save(config, previous, context, **progress):
        row.update(progress, context=context, updated_at=str(save_mock.call_count))
        return dict(row)

    async def resolve(entity):
        row["context"] = {**row["context"], "contact_boundary": "do_not_contact"}
        row["updated_at"] = "opt-out"
        return entity

    client.get_input_entity.side_effect = resolve
    save_mock = Mock(side_effect=save)
    monkeypatch.setenv("NEONA_OPENAI_API_KEY", "isolated-key")
    config = core.Config("url", "secret", "fernet", 1, "hash", "shared-key")
    with patch.object(core, "telegram_automatic_cutover", return_value=NOW), \
         patch.object(core, "_incoming_message_text", return_value=incoming.message), \
         patch.object(core, "_process_message", return_value=("Конечно.", "idle", True, {})), \
         patch.object(core, "_dialog_state", side_effect=lambda *a: dict(row)), \
         patch.object(inbound, "_save_attempt", save_mock):
        assert not asyncio.run(inbound.process_telegram_turn(
            config, client, SimpleNamespace(id=CONTACT), dict(row), incoming, "Owner",
        ))
    client.assert_not_awaited()


def test_repeat_invitation_and_reply_loop_are_suppressed():
    first = "Хотите встретиться с директором?"
    second = "Давайте согласуем встречу с директором?"
    assert inbound._communication_reply(first, "Мне интересно", {}, "awaiting_meeting_consent") == first
    assert inbound._communication_reply(first, "Спасибо", {}, "awaiting_meeting_consent") == ""
    assert inbound._communication_reply(second, "Мне интересно", {
        "inbound_draft_attempts": {"21": {"text": first, "status": "sent"}},
    }, "awaiting_meeting_consent") == ""
    assert inbound._communication_reply("Спасибо.", "Понятно", {
        "last_reply_text": "Спасибо.",
    }, "idle") == ""
    assert inbound._declines_meeting("Нет, спасибо.")
    assert inbound._communication_reply("Вам удобно в 11:00?", "Да", {
        "telegram_meeting_offered": True,
    }, "awaiting_slot_choice") == "Вам удобно в 11:00?"


def test_recommendations_exclude_persisted_stops_by_id():
    rows = [
        {"contact_telegram_id": CONTACT, "stage": "contact_closed",
         "context": {"contact_boundary": "do_not_contact"}},
        {"contact_telegram_id": CONTACT + 1, "stage": "idle", "context": {}},
    ]
    assert inbound.excluded_telegram_contacts(PILOT_OWNER, Mock(return_value=rows)) == {CONTACT}


def test_legacy_transport_stops_when_owner_writes_during_preparation():
    client = AsyncMock()
    client.get_messages.return_value = [event("Я сама отвечу", 23, out=True)]
    with patch.object(core, "_dialog_state", return_value=state()):
        assert not asyncio.run(core._telegram_send_uninterrupted(
            None, client, CONTACT, PILOT_OWNER, CONTACT, 22,
        ))


def test_legacy_transport_rechecks_boundary_after_telegram_read():
    client = AsyncMock()
    client.get_messages.return_value = [event(identifier=22)]
    paused = state()
    paused["context"]["telegram_owner_paused"] = True
    with patch.object(core, "_dialog_state", side_effect=[state(), paused]):
        assert not asyncio.run(core._telegram_send_uninterrupted(
            None, client, CONTACT, PILOT_OWNER, CONTACT, 22,
        ))
