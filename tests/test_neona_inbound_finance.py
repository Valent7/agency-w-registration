import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from neona_inbound_finance import InboundFinance, InboundFinanceError


TARIFF = {
    "NEONA_INBOUND_TARIFF_MODEL": "test-model",
    "NEONA_INBOUND_INPUT_NUSD": "20",
    "NEONA_INBOUND_CACHED_NUSD": "5",
    "NEONA_INBOUND_OUTPUT_NUSD": "100",
}


class InboundFinanceTests(unittest.TestCase):
    def setUp(self):
        self.finance = InboundFinance(1, 2, 3)
        self.config = SimpleNamespace(openai_api_key="dedicated-key")

    @patch.dict(os.environ, TARIFF)
    @patch("neona_inbound_finance.reserve_story", return_value="already_reserved")
    @patch("neona_story_finance.requests.post")
    def test_existing_reservation_never_calls_provider(self, post, reserve):
        with self.assertRaises(InboundFinanceError):
            self.finance.request_text(self.config, "test-model", "rules", "hello")
        post.assert_not_called()
        reserve.assert_called_once()

    @patch.dict(os.environ, TARIFF)
    @patch("neona_inbound_finance.reserve_story", return_value="reserved")
    @patch("neona_story_finance._rpc", return_value=True)
    @patch("neona_story_finance.requests.post")
    def test_provider_usage_is_settled_at_exact_tariff(self, post, rpc, reserve):
        response = Mock(headers={}, status_code=200)
        response.json.return_value = {
            "model": "test-model",
            "usage": {"input_tokens": 10, "output_tokens": 3,
                      "input_tokens_details": {"cached_tokens": 4}},
        }
        post.return_value = response
        self.finance.request_text(self.config, "test-model", "rules", "hello")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer dedicated-key")
        self.assertEqual(rpc.call_args.kwargs["p_actual_nusd"], 440)
        self.assertFalse(rpc.call_args.kwargs["p_unknown"])
        self.assertEqual(rpc.call_args.args[2], reserve.call_args.args[1])

    @patch.dict(os.environ, TARIFF)
    @patch("neona_inbound_finance.reserve_story", return_value="reserved")
    @patch("neona_story_finance._rpc", return_value=True)
    @patch("neona_story_finance.requests.post", side_effect=TimeoutError)
    def test_unknown_provider_outcome_retains_reserve(self, post, rpc, reserve):
        with self.assertRaises(TimeoutError):
            self.finance.request_text(self.config, "test-model", "rules", "hello")
        self.assertTrue(rpc.call_args.kwargs["p_unknown"])
        self.assertEqual(post.call_count, 1)
