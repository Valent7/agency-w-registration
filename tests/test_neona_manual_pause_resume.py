"""Isolated regression coverage for automatic resume after a manual outgoing."""
from types import SimpleNamespace
from unittest.mock import patch
import pytest
import neona_inbound_draft as inbound

def state(**context):
    return {"stage": "idle", "last_incoming_message_id": 10, "context": {
        "telegram_owner_paused": True, "channel": "telegram",
        "telegram_followup_mode": "allowed", "telegram_owner_pause_reason": "manual_outgoing",
        "owner_outgoing_fence_id": 12, **context}}

def message(id=13, out=False, private=True, sender=4, text="Можно подробнее?"):
    return SimpleNamespace(id=id, out=out, is_private=private, sender_id=sender, message=text)

@pytest.mark.parametrize("legacy", [False, True])
def test_new_private_incoming_resumes_to_fence(legacy):
    row = state(telegram_followup_mode=None) if legacy else state()
    with patch.object(inbound, "contact_excluded", return_value=False), patch.object(inbound, "_save_attempt") as save:
        def update(config, original, context, **progress):
            return {**original, "context": context, **progress}
        save.side_effect = update
        result = inbound.resume_after_manual_outgoing(None, row, message(), 4, legacy=legacy)
        assert result["last_incoming_message_id"] == 12
        assert result["context"]["telegram_owner_resume_id"] == 12
        assert not result["context"]["telegram_owner_paused"]
        inbound.resume_after_manual_outgoing(None, result, message(), 4, legacy=legacy)
        save.assert_called_once()

@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("row,msg", [
    (state(), message(id=12)), (state(), message(text="СТОП")),
    ({**state(), "stage": "contact_closed"}, message()),
    (state(contact_boundary="do_not_contact"), message()),
    (state(contact_boundary="owner_only"), message()),
    ({**state(), "stage":"collecting_meeting_details"},message()),
    (state(owner_manual_schedule_pending_confirmation=True), message()),
    (state(telegram_owner_pause_reason=None), message()),
    (state(), message(sender=6)), (state(), message(out=True)),
    (state(), message(private=False)), (state(channel="vk"), message()),
    (state(inbound_draft_attempts={"13": {"status":"sent"}}), message()),
    (state(message_processing_attempts={"13": {"status":"sent"}}), message()),
    (state(telegram_followup_mode="blocked"), message()),
])
def test_blocked_resume_keeps_state(row,msg,legacy):
    with patch.object(inbound,"_save_attempt") as save:
        assert inbound.resume_after_manual_outgoing(None,row,msg,4,legacy=legacy) is row
        save.assert_not_called()
