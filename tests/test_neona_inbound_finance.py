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
    @patch("neona_inbound_finance.reserve_neona", return_value="already_reserved")
    @patch("neona_story_finance.requests.post")
    def test_existing_reservation_never_calls_provider(self, post, reserve):
        with self.assertRaises(InboundFinanceError):
            self.finance.request_text(self.config, "test-model", "rules", "hello")
        post.assert_not_called()
        reserve.assert_called_once()

    @patch.dict(os.environ, TARIFF)
    @patch("neona_inbound_finance.reserve_neona", return_value="reserved")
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
    @patch("neona_inbound_finance.reserve_neona", return_value="reserved")
    @patch("neona_story_finance._rpc", return_value=True)
    @patch("neona_story_finance.requests.post", side_effect=TimeoutError)
    def test_unknown_provider_outcome_retains_reserve(self, post, rpc, reserve):
        with self.assertRaises(TimeoutError):
            self.finance.request_text(self.config, "test-model", "rules", "hello")
        self.assertTrue(rpc.call_args.kwargs["p_unknown"])
        self.assertEqual(post.call_count, 1)

    @patch("neona_inbound_finance.reserve_neona", return_value="reserved")
    @patch("neona_story_finance._rpc", return_value=True)
    @patch("neona_story_finance.requests.post")
    def test_audio_uses_dedicated_key_and_transcription_category(self, post, rpc, reserve):
        from io import BytesIO

        response = Mock(headers={}, status_code=200)
        response.json.return_value = {
            "text": "Расшифровка",
            "usage": {"type": "tokens", "input_tokens": 10, "output_tokens": 2,
                      "input_token_details": {"audio_tokens": 10, "text_tokens": 0}},
        }
        post.return_value = response
        self.config.transcription_api_key = "audio-key"
        self.finance.request_audio_file(self.config, "voice.wav", BytesIO(b"audio"),
                                        "gpt-4o-mini-transcribe", "audio/wav")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer audio-key")
        self.assertEqual(reserve.call_args.args[2], "transcription")
        self.assertEqual(rpc.call_args.kwargs["p_actual_nusd"], 22500)

    @patch("neona_inbound_finance.reserve_neona", return_value="reserved")
    @patch("neona_story_finance._rpc", return_value=True)
    @patch("neona_story_finance.requests.post")
    def test_video_uses_text_key_with_image_budget(self, post, rpc, reserve):
        response = Mock(headers={}, status_code=200)
        response.json.return_value = {
            "model": "gpt-5-mini-2025-08-07",
            "usage": {"input_tokens": 100, "output_tokens": 10,
                      "input_tokens_details": {"cached_tokens": 0}},
        }
        post.return_value = response
        media = [{"role": "user", "content": [{"type": "input_text", "text": "context"},
                                              {"type": "input_image", "image_url": "test"}]}]
        self.finance.request_text(self.config, "gpt-5-mini", "rules", media, purpose="video", image_count=1)
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer dedicated-key")
        self.assertEqual(reserve.call_args.args[2], "dialogue")
        self.assertEqual(rpc.call_args.kwargs["p_actual_nusd"], 45000)
