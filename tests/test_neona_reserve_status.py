"""Offline regression checks for Telegram finance failures after a claim."""
import copy
import importlib.util
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReserveStatusTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        names = ("requests", "neona_story_finance", "neona_telegram_dialogs",
                 "neona_conversation", "neona_representative", "neona_scan_health",
                 "telethon.tl.functions.messages", "telethon.tl.types")
        modules = {name: Mock() for name in names}
        self.enterContext(patch.dict(sys.modules, modules))
        self.ledger = modules["neona_story_finance"]
        self.finance = load_module("neona_inbound_finance")
        sys.modules["neona_inbound_finance"] = self.finance
        self.turn = load_module("neona_inbound_draft")

    def test_denial_never_calls_provider(self):
        for result in ("limit_reached", "already_reserved", "no_budget", "unexpected"):
            self.ledger.reserve_neona.return_value = result
            with self.assertRaises(self.finance.InboundFinanceError) as failed:
                self.finance.InboundFinance(1, 2, 3)._request(
                    "slot", "dialogue", 1, "text", None, "unused")
            expected = "finance_error" if result == "unexpected" else result
            self.assertEqual(failed.exception.reason, expected)
        self.ledger.StoryUsage.assert_not_called()

    async def check_claim(self, media):
        turn = self.turn
        row = dict(owner_telegram_id=1, last_incoming_message_id=3,
                   context=dict(confirmed_outbound_id=2, telegram_followup_mode="allowed",
                                channel="telegram", inbound_draft_attempts={"3": {"status": "sent"}}))
        msg = NS(id=5, date=2, out=False, is_private=True, sender_id=4)
        args = (Mock(), Mock(), NS(id=4), row, msg, "")
        turn.inspect_telegram_boundaries = AsyncMock(return_value=row)
        turn.followup_allowed = Mock(return_value=True)
        turn.core.telegram_automatic_cutover.return_value = 1
        turn._latest_is = AsyncMock(return_value=True)
        turn._recent_context = AsyncMock(return_value="")
        turn.dedicated_config = Mock()
        turn.replace = Mock()
        turn.stop_requested = turn._declines_meeting = Mock(return_value=False)
        error = self.finance.InboundFinanceError("private", reason="limit_reached")
        turn.core._incoming_message_text = AsyncMock(side_effect=error if media else None,
                                                     return_value="sample")
        turn.core._process_message.side_effect = error
        writes = []

        def save(config, state, context, **progress):
            self.assertFalse(progress)
            row["context"] = copy.deepcopy(context)
            writes.append(row["context"])
            return row

        turn._save_attempt = save
        with redirect_stdout(StringIO()) as log:
            with self.assertRaises(self.finance.InboundFinanceError):
                await turn.process_telegram_turn(*args)
            self.assertFalse(await turn.process_telegram_turn(*args))
        self.assertNotIn("private", log.getvalue())
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[0]["inbound_draft_attempts"]["5"]["status"], "attempted")
        self.assertEqual(writes[1]["inbound_draft_attempts"],
                         {"3": {"status": "sent"},
                          "5": {"status": "generation_failed", "reason": "limit_reached"}})
        self.assertEqual(row["last_incoming_message_id"], 3)
        turn.core._incoming_message_text.assert_awaited_once()
        self.assertEqual(turn.core._process_message.call_count, int(not media))
        args[1].assert_not_called()

    async def test_generation_denied(self):
        await self.check_claim(False)

    async def test_media_denied(self):
        await self.check_claim(True)
