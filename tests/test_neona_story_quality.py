from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import neona_story_drafts as drafts
from neona_story_quality import is_ad_only_caption


ADVERTISEMENT = "Можно пройти тест драйв, записывайтесь в личку!!"


class StoryQualityTests(unittest.TestCase):
    def test_only_standalone_ads_are_rejected(self):
        self.assertTrue(is_ad_only_caption(ADVERTISEMENT))
        self.assertTrue(is_ad_only_caption("Записывайтесь в личку! https://t.me/example"))
        self.assertFalse(is_ad_only_caption("Сегодня впервые испытала прибор. Записывайтесь в личку!"))
        self.assertFalse(is_ad_only_caption("В декабре закрыла ранг за неделю."))
        self.assertFalse(is_ad_only_caption(""))

    def test_known_ad_is_skipped_before_reserving(self):
        for stub in (patch.object(drafts.storage, "_workspace_state", return_value=({}, None)),
                     patch.object(drafts.storage, "_sb_get", return_value=[]),
                     patch("stagirite_center.get_all_shown_candidate_ids_for_stagirite", return_value=[])):
            stub.start()
            self.addCleanup(stub.stop)
        item = {
            "telegram_id": 88, "story_id": 9, "username": "story_author",
            "caption": ADVERTISEMENT,
            "expire_date": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        with patch.dict(drafts.os.environ, {
            "NEONA_STORY_PREPARE_APPROVED_OWNER": "7", "NEONA_OPENAI_API_KEY": "test-text",
            "NEONA_TRANSCRIPTION_OPENAI_API_KEY": "test-audio",
        }), patch.object(drafts, "_find_telegram_wait"), \
             patch("neona_story_delivery.stored_replies", return_value={}), \
             patch.object(drafts, "load_prepared_replies", return_value={}), \
             patch.object(drafts, "_reserve") as reserve:
            self.assertEqual(drafts.prepare_selected_replies(7, items=[item]), 0)
        reserve.assert_not_called()

    def test_empty_completed_reply_does_not_take_a_work_slot(self):
        items = [{"telegram_id": i, "story_id": 9} for i in range(1, 4)]
        prepared = {
            drafts._draft_id(7, items[0]): {"reply": "", "outcome": "no_comment"},
            drafts._draft_id(7, items[1]): {"reply": "Готовый комментарий", "outcome": "prepared"},
        }
        with patch.object(drafts, "_story_set", return_value=(items, prepared)):
            visible = drafts.present_story_selection(7, items)
        self.assertEqual([item["telegram_id"] for item in visible], [2])

    @patch.object(drafts,"_project_paused",lambda owner: False)
    def test_manual_refill_uses_saved_media_without_audience_match(self):
        items = [{"telegram_id": i, "story_id": 9, "audience_rank": 0, "caption": ""}
                 for i in range(1, 7)]
        prepared = {drafts._draft_id(7, item): {"reply": "Спасибо!"} for item in items[:3]}
        prepared[drafts._draft_id(7, items[5])] = {"reply": "   "}

        def refill(owner, *, items, report_block):
            for item in items[3:5]:
                prepared[drafts._draft_id(owner, item)] = {"reply": "Какая красота!"}

        with patch.object(drafts, "_story_set", return_value=(items, prepared)), \
             patch.object(drafts, "load_story_reply_topics", return_value={"recommendations": items}), \
             patch.object(drafts, "prepare_selected_replies", side_effect=refill) as prepare, \
             patch.object(drafts, "_scan_next_stories") as scan:
            self.assertEqual(len(drafts.present_story_selection(7, items)), 3)
            prepare.assert_not_called()
            drafts._search_and_prepare_replies(7)
            prepare.assert_called_once()
            scan.assert_not_called()
            cards = drafts.present_story_selection(7, items)
            self.assertEqual(len(cards), 5)
            self.assertTrue(all(card["draft"]["reply"].strip() for card in cards))
