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
    client.get_messages.return_value = [event("Ответ владельца", 23, out=True)]
    with patch.object(core, "telegram_automatic_cutover", return_value=NOW), \
         patch.object(core, "_incoming_message_text") as read, \
         patch.object(inbound, "_save_attempt") as save:
        assert not asyncio.run(inbound.process_telegram_turn(
            None, client, SimpleNamespace(id=CONTACT), state(), incoming, "Валентина",
        ))
    read.assert_not_called()
    save.assert_not_called()
