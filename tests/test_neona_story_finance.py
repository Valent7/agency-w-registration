from unittest import TestCase
from unittest.mock import Mock, patch

import requests

import neona_story_finance as finance


class StoryFinanceTests(TestCase):
    def test_fractional_cost_uses_reported_cached_and_output_tokens(self):
        cost = finance.usage_cost_nusd("text", {
            "model": "gpt-5.4-mini-2026-03-17", "service_tier": "default",
            "usage": {"input_tokens": 1800, "input_tokens_details": {"cached_tokens": 800},
                      "output_tokens": 80},
        })
        self.assertEqual(cost, 1_170_000)

    def test_confirmed_no_provider_call_releases_full_reservation(self):
        with patch.object(finance, "_rpc", return_value=True) as rpc:
            with finance.account_story(1, "draft"):
                pass
        rpc.assert_called_once_with("marketing_settle_story", 1, "draft",
                                    p_actual_nusd=0, p_unknown=False, p_requests=[])

    def test_timeout_keeps_reserve_and_preserves_known_cost(self):
        successful_audio = Mock(headers={"x-request-id":"audio-id"}, status_code=200)
        successful_audio.json.return_value = {"usage": {
            "type":"tokens", "input_tokens":10, "output_tokens":4,
            "input_token_details":{"text_tokens":0,"audio_tokens":10},
        }}
        with patch.object(finance, "_rpc", return_value=True) as rpc, patch.object(
            finance.requests, "post", side_effect=[successful_audio, requests.Timeout()]
        ):
            with self.assertRaises(requests.Timeout):
                with finance.account_story(1, "draft") as usage:
                    usage.request("audio", "unused")
                    usage.request("text", "unused")
        values = rpc.call_args.kwargs
        self.assertTrue(values["p_unknown"])
        self.assertEqual(values["p_actual_nusd"], 32500)
        self.assertEqual(values["p_requests"][0]["request_id"], "audio-id")
        self.assertIsNone(values["p_requests"][1]["actual_nusd"])
