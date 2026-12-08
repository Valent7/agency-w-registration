import unittest
from unittest.mock import patch

from neona_telegram_contact_boundaries import DialogError, check_telegram_outreach_allowed
from neonia_pilot_daily import _exclude_closed_story_authors


class TelegramCabinetBoundaries(unittest.TestCase):
    def test_sending_checks_current_state_for_exact_owner_and_recipient(self):
        with patch("telegram_scout_worker._sb_get", return_value=[
            {"stage": "contact_closed", "context": {"contact_boundary": "do_not_contact"}},
        ]) as read:
            with self.assertRaises(DialogError):
                check_telegram_outreach_allowed(11, 22, read)
            self.assertEqual(read.call_args.args[1]["owner_telegram_id"], "eq.11")
            self.assertEqual(read.call_args.args[1]["contact_telegram_id"], "eq.22")

    def test_prepared_story_recommendations_filter_closed_contacts(self):
        with patch("telegram_scout_worker._sb_get", return_value=[
            {"contact_telegram_id": 22, "stage": "contact_closed", "context": {}},
        ]):
            result = _exclude_closed_story_authors(11, {
                "recommendations": [{"telegram_id": 22}, {"telegram_id": 33}],
                "manual_review": [{"telegram_id": 22}],
            })
        self.assertEqual(result["recommendations"], [{"telegram_id": 33}])
        self.assertEqual(result["manual_review"], [])
