"""Automatic worker regression checks. Mock storage, provider and Telegram."""
import copy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from telethon.tl.types import UpdateShortSentMessage
import neona_inbound_draft as inbound
from neona_inbound_finance import BudgetLimitReached
from neonia_delegation_policy import PILOT_OWNER


class Recovery(IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100000
        self.dt = datetime.now(timezone.utc)
        self.msg = SimpleNamespace(id=22, sender_id=123, is_private=True, date=self.dt,
                                   message="Спасибо!", out=False, edit_date=None)
        self.entity = SimpleNamespace(id=123, first_name="Test", last_name="", username="")
        self.row = dict(owner_telegram_id=PILOT_OWNER, contact_telegram_id=123,
                        last_incoming_message_id=20, updated_at="1", stage="idle",
                        context=dict(channel="telegram", telegram_followup_mode="allowed",
                                     confirmed_outbound_id=20, telegram_boundary_checked_id=22))
        self.config = inbound.core.Config("url", "secret", "fernet", 1, "hash", "shared")
        self.client = AsyncMock()
        self.client.get_me.return_value = SimpleNamespace(id=PILOT_OWNER)
        self.client.send_message.return_value = SimpleNamespace(id=55)
        self.client.get_messages.return_value = [self.msg]
        self.client.return_value = UpdateShortSentMessage(id=23, pts=1, pts_count=1, date=self.dt, out=True)
        self.history = [self.msg]

        async def history(entity, min_id):
            for m in self.history:
                if m.id > min_id:
                    yield m

        def save(config, row, ctx, **progress):
            self.assertEqual(row["updated_at"], self.row["updated_at"])
            self.row.update(**progress, context=copy.deepcopy(ctx), updated_at=str(int(row["updated_at"])+1))
            return copy.deepcopy(self.row)

        self.client.iter_messages = history
        self.enterContext(patch.dict("os.environ", NEONA_OPENAI_API_KEY="test"))
        self.enterContext(patch.object(inbound, "_now", side_effect=lambda: self.now))
        self.enterContext(patch.object(inbound, "_save_attempt", side_effect=save))
        self.enterContext(patch.object(inbound, "_recent_context", return_value=""))
        self.enterContext(patch.object(inbound.core, "_incoming_message_text", return_value="Спасибо!"))
        self.enterContext(patch.object(inbound.core, "_dialog_state", side_effect=lambda *a: copy.deepcopy(self.row)))
        self.enterContext(patch.object(inbound.core, "telegram_automatic_cutover", return_value=self.dt))
        self.verify = self.enterContext(patch.object(inbound.core, "_verified_sent_message", return_value=True))
        self.generate = self.enterContext(patch.object(inbound.core, "_process_message", side_effect=BudgetLimitReached()))

    async def turn(self):
        return await inbound.process_telegram_turn(self.config, self.client, self.entity,
                                                   copy.deepcopy(self.row), self.msg, "Test")

    def attempt(self):
        return self.row["context"]["inbound_draft_attempts"]["22"]

    async def blocked(self):
        with self.assertRaises(BudgetLimitReached):
            await self.turn()
        self.client.assert_not_awaited()

    def allow(self):
        self.generate.side_effect = None
        self.generate.return_value = ("От души!", "idle", True, {})

    async def test_resumes_once_after_explicit_refusal(self):
        await self.blocked()
        self.assertEqual(self.attempt()["status"], "waiting_budget")
        self.assertEqual(self.client.send_message.await_args.args[0], "me")
        self.allow()
        self.assertFalse(await self.turn())
        self.now += 300
        self.assertTrue(await self.turn())
        self.assertFalse(await self.turn())
        self.client.assert_awaited_once()
        self.assertEqual(self.attempt(), {"status":"sent", "reply_id":23})

    async def test_no_retry_after_provider_started(self):
        def paid(config, *args):
            config.inbound_finance.provider_started = True
            raise BudgetLimitReached()
        self.generate.side_effect = paid
        await self.blocked()
        self.now += 300
        self.assertFalse(await self.turn())
        self.generate.assert_called_once()

    async def test_no_repeat_on_unknown_delivery(self):
        self.allow()
        self.verify.return_value = False
        with self.assertRaises(inbound.core.DialogError):
            await self.turn()
        self.assertEqual(self.attempt()["status"], "delivery_unknown")
        self.now += 1200
        self.assertFalse(await self.turn())
        self.client.assert_awaited_once()
        self.client.send_message.assert_awaited_once()

    async def test_manual_reply_wins(self):
        await self.blocked()
        self.history.append(SimpleNamespace(id=23, is_private=True, out=True))
        self.now += 300
        self.assertFalse(await self.turn())
        self.assertTrue(self.row["context"]["telegram_owner_paused"])
        self.generate.assert_called_once()

    async def test_stop_wins(self):
        await self.blocked()
        self.history.append(SimpleNamespace(id=23, is_private=True, out=False, sender_id=123, message="Стоп!"))
        self.now += 300
        self.assertFalse(await self.turn())
        self.assertEqual(self.row["stage"], "contact_closed")

    async def test_edit_voids_retry(self):
        await self.blocked()
        self.msg.edit_date = self.dt
        self.now += 300
        self.assertFalse(await self.turn())
        self.generate.assert_called_once()

    async def test_expiry(self):
        await self.blocked()
        self.now += 7300
        self.assertFalse(await self.turn())
        self.assertEqual(self.attempt()["reason"], "stale")
        self.generate.assert_called_once()

    async def test_repeated_denial_bounded(self):
        await self.blocked()
        for delay in inbound._BUDGET_DELAYS:
            self.now += delay
            await self.blocked()
        self.assertEqual(self.client.send_message.await_count, 2)
        self.assertFalse(await self.turn())
        self.assertEqual(self.attempt()["status"], "generation_failed")

    async def test_unknown_provider_result_warns_only(self):
        self.generate.side_effect = TimeoutError()
        with self.assertRaises(inbound.core.DialogError):
            await self.turn()
        self.now += 300
        self.assertFalse(await self.turn())
        self.client.assert_not_awaited()
        self.client.send_message.assert_awaited_once()

    async def test_stalled_claim_alerts_once(self):
        self.row["context"]["inbound_draft_attempts"] = {"22":{"status":"attempted","started":self.now-610}}
        self.assertFalse(await self.turn())
        self.assertFalse(await self.turn())
        self.client.send_message.assert_awaited_once()
        self.generate.assert_not_called()
