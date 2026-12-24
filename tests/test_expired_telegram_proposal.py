"""Offline regression tests for Telegram proposals predating the current touch."""
import copy
import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


class ExpiredProposalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        names = ("requests", "neona_telegram_dialogs", "neona_conversation",
                 "neona_representative", "neona_scan_health", "neona_media",
                 "neona_inbound_finance", "telethon.tl.functions.messages", "telethon.tl.types")
        modules = {name: MagicMock() for name in names}
        modules["neona_telegram_dialogs"].UTC = timezone.utc
        modules["neona_representative"].request_signal.return_value = False
        modules["neona_media"].MediaError = ValueError
        modules["neona_inbound_finance"].BudgetLimitReached = ArithmeticError
        self.enterContext(patch.dict(sys.modules, modules))
        self.enterContext(patch.dict(os.environ, {"NEONA_TELEGRAM_EXCLUDED_CONTACT_IDS": ""}))
        path = Path(__file__).resolve().parents[1] / "neona_inbound_draft.py"
        spec = importlib.util.spec_from_file_location("offline_inbound", path)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.state = {
            "stage": "awaiting_confirmation", "owner_telegram_id": 1,
            "contact_telegram_id": 2, "last_incoming_message_id": 4,
            "context": {"channel": "telegram", "telegram_followup_mode": "allowed",
                        "confirmed_outbound_id": 10, "confirmed_outbound_at": "2021-01-03T00:00:00Z",
                        "proposed_start_at": "2021-01-02T00:00:00+01:00",
                        "owner_manual_schedule_selected_at": "2021-01-01T10:00:00Z",
                        "owner_manual_schedule_pending_confirmation": True,
                        "requested_time": "00:00", "meeting_format": "video",
                        "auto_resend_suppressed": True, "telegram_meeting_offered": True,
                        "inbound_draft_attempts": {"4": {"status": "sent", "reply_id": 5}}}}
        self.ctx = self.state["context"]

    def test_isolate_without_mutating_previous_state(self):
        before = copy.deepcopy(self.state)
        new = self.mod._separate_expired_proposal(self.state)
        self.assertEqual(self.state, before)
        self.assertEqual(new["stage"], "idle")
        ctx = new["context"]
        for key in ("owner_manual_schedule_pending_confirmation", "proposed_start_at",
                    "requested_time", "meeting_format"):
            self.assertNotIn(key, ctx)
            self.assertEqual(ctx["expired_telegram_proposals"]["10"][key], self.ctx[key])
        for key in ("auto_resend_suppressed", "confirmed_outbound_id", "inbound_draft_attempts",
                    "telegram_meeting_offered", "telegram_followup_mode"):
            self.assertEqual(ctx[key], self.ctx[key])
        self.assertIs(self.mod._separate_expired_proposal(new), new)

    def test_preserve_other_states(self):
        for stage in ("contact_closed", "scheduled", "idle", "awaiting_slot_choice"):
            row = dict(self.state, stage=stage)
            self.assertIs(self.mod._separate_expired_proposal(row), row)
        for key, value in (("telegram_owner_paused", True), ("contact_boundary", "owner_only"),
                           ("contact_boundary", "do_not_contact"), ("meeting_id", 9),
                           ("telegram_followup_mode", "incident_hold"), ("candidate_dialog_closed", True),
                           ("channel", "vk"), ("confirmed_outbound_id", 0), ("telegram_meeting_declined", True),
                           ("owner_manual_schedule_selected_at", "2021-01-03T12:00:00Z"),
                           ("proposed_start_at", "2021-01-03T02:00:00+01:00"),
                           ("confirmed_outbound_at", None), ("proposed_start_at", "invalid"),
                           ("proposed_start_at", "2021-01-02T00:00:00")):
            row = dict(self.state, context={**self.ctx, key: value})
            self.assertIs(self.mod._separate_expired_proposal(row), row)

    async def turn(self, body, mid=11):
        mod = self.mod
        mod.inspect_telegram_boundaries = AsyncMock(return_value=self.state)
        mod.core.telegram_automatic_cutover.return_value = datetime(2021, 1, 1, tzinfo=timezone.utc)
        mod.core._incoming_message_text = AsyncMock(return_value=body)
        mod.core._normalize_intent_text.side_effect = lambda t: str(t or "").lower()
        mod.core._process_message.side_effect = lambda *a: ("", a[-1]["stage"], True, a[-1]["context"])
        mod.core._sanitize_outbound_reply.side_effect = lambda t: t
        mod._recent_context = AsyncMock(return_value="")
        mod._latest_is = AsyncMock(return_value=True)
        mod.dedicated_config = MagicMock()
        mod.replace = MagicMock()
        mod._save_attempt = MagicMock(side_effect=lambda cfg, row, ctx, **kw: dict(row, context=ctx, **kw))
        mod.save_stop = MagicMock()
        client = AsyncMock()
        msg = SimpleNamespace(id=mid, sender_id=2, is_private=True, out=False,
                              date=datetime(2021, 1, 4, tzinfo=timezone.utc))
        result = await mod.process_telegram_turn(None, client, SimpleNamespace(id=2), self.state, msg, "")
        self.assertFalse(result)
        client.assert_not_called()
        return mod

    async def test_reaction_does_not_invoke_calendar_or_model(self):
        mod = await self.turn("👍")
        mod.core._process_message.assert_not_called()
        self.assertEqual(mod._save_attempt.call_args.kwargs["stage"], "idle")
        self.assertEqual(mod._save_attempt.call_args.args[2]["inbound_draft_attempts"]["11"]["status"], "no_reply")

    async def test_short_yes_does_not_confirm_expired_slot(self):
        mod = await self.turn("да")
        row = mod.core._process_message.call_args.args[-1]
        self.assertEqual(row["stage"], "idle")
        self.assertNotIn("proposed_start_at", row["context"])

    async def test_question_reaches_policy(self):
        mod = await self.turn("?")
        mod.core._process_message.assert_called_once()

    async def test_stop_first(self):
        mod = await self.turn("стоп")
        mod.save_stop.assert_called_once()
        mod.core._process_message.assert_not_called()

    async def test_no_replay(self):
        mod = await self.turn("да", 10)
        mod._save_attempt.assert_not_called()
        mod.core._process_message.assert_not_called()
