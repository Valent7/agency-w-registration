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

    def test_api_reason_uses_only_known_codes(self):
        from neona_story_drafts import _provider_reason
        for code, reason in [("project_spend_limit_exceeded","лимит расходов"),("rate_limit_exceeded","частоты"),("insufficient_quota","квота"),("secret","без распознанной")]:
            response = Mock(status_code=429)
            response.json.return_value = {"error":{"code":code,"message":"secret"}}
            text = _provider_reason(requests.HTTPError(response=response))
            self.assertIn(reason,text)
            self.assertNotIn("secret",text)

    def test_only_one_explicit_rate_retry(self):
        for code, expected in [("rate_limit_exceeded",2),("project_spend_limit_exceeded",1)]:
            response=Mock(status_code=429,headers={"Retry-After":"1"})
            response.json.return_value={"error":{"code":code}}
            response.raise_for_status.side_effect=requests.HTTPError(response=response)
            with patch.object(finance.requests,"post",return_value=response) as post, patch("time.sleep"):
                with self.assertRaises(requests.HTTPError):
                    finance.StoryUsage().request("text","unused")
                self.assertEqual(post.call_count,expected)

    def test_project_pause_still_scans_without_paid_preparation(self):
        import neona_story_drafts as d
        with patch.object(d,"_project_paused",return_value=True), patch.object(d,"load_story_reply_topics",return_value={}), \
             patch.object(d,"working_story_replies",return_value=[]), patch.object(d,"_scan_next_stories",return_value={"recommendations":[{}]}) as scan, \
             patch.object(d,"_story_set",return_value=([{}],{})), patch.object(d,"prepare_selected_replies") as prepare:
            assert "без новых платных" in d._search_and_prepare_replies(1)
            assert scan.call_count==1 and prepare.call_count==0

    def test_expired_pause_reopens_without_changing_budgets(self):
        import neona_story_drafts as d
        from datetime import datetime, timedelta, timezone
        for days in [-1,1]:
            until=(datetime.now(timezone.utc)+timedelta(days=days)).isoformat()
            rows=[{"result":{"until":until,"code":"project_spend_limit_exceeded"}}]
            with patch.object(d.storage,"_sb_get",return_value=rows):
                assert d._project_paused(1) == (days>0)
