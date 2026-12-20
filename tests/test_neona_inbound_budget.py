"""Offline regression tests for Telegram reservations and identity remarks."""
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
import neona_inbound_draft as inbound
import neona_dialog_policy_v3 as policy
from neona_inbound_finance import InboundFinance, BudgetLimitReached, InboundFinanceError
import neona_memory as memory


class InboundBudget(unittest.IsolatedAsyncioTestCase):
    def test_remark_without_question_mark(self):
        for text in ("Кажется, со мной бот общается :)","Со мной говорит робот"):
            self.assertTrue(policy._identity_question_v3(text))
            self.assertFalse(inbound.stop_requested(text))
        self.assertTrue(inbound.stop_requested("Со мной бот общается, больше не пишите"))
        self.assertFalse(policy.rep.identity_remark("Со мной работает человек"))

    def test_no_provider_request_when_limit_hit(self):
        cfg = SimpleNamespace(openai_api_key="test")
        f = InboundFinance(1, 2, 3)
        with patch("neona_inbound_finance.reserve_neona", return_value="limit_reached"), \
                patch("neona_story_finance.requests.post") as post:
            with self.assertRaises(BudgetLimitReached):
                f.request_text(cfg, "gpt-6-astra", "role", "text")
            post.assert_not_called()
        with patch("neona_inbound_finance.reserve_neona", return_value="already_reserved"):
            with self.assertRaises(InboundFinanceError) as err:
                f.request_text(cfg, "gpt-6-astra", "role", "text")
            self.assertNotIsInstance(err.exception, BudgetLimitReached)

    async def test_persist_failure_before_notification(self):
        row = dict(context=dict(owner_notice_sent=17))
        client = AsyncMock()
        with patch.object(inbound, "_save_attempt") as save, patch.object(inbound.rep, "saved_notice") as notice:
            await inbound._budget_stop(None, row, row["context"], {}, 31, client, 1, None)
            saved = save.call_args.args[2]
            self.assertEqual(saved["inbound_draft_attempts"]["31"],dict(status="generation_failed", reason="budget_limit"))
            self.assertEqual(saved["neona_budget_notice_id"],31)
            notice.assert_awaited_once()
            client.assert_not_awaited()

    def test_memory_routing(self):
        for source, expected in [("telegram-inbound","gpt-5.4-mini"), ("instagram","gpt-5-mini")]:
            f = InboundFinance(1, 2, 3, source=source)
            with patch.object(f,"request_text",return_value={"output_text":"{}"}) as request:
                memory._semantic_extract(SimpleNamespace(openai_api_key="test",inbound_finance=f),"тест")
                self.assertEqual(request.call_args.args[1],expected)
