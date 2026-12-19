import unittest
from datetime import date
from unittest.mock import Mock

from stagirite_night_control import _audit_tasks, evaluate_owner, latest_batch


class NightFeedTest(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 12, 18)
        self.storage = Mock()
        self.recent = [{"id": str(i), "task_kind": "scan"} for i in range(100)]
        self.storage._load_tasks.return_value = self.recent
        self.row = {"id": "feed", "task_kind": "daily_candidates", "status": "active",
                    "batch": {"candidate_ids": [1, 2, 3, 4, 5], "source_mode": "contacts"}}
        self.storage._sb_get.return_value = [self.row]

    def test_old_feed_is_included_for_this_owner_and_day_only(self):
        tasks = _audit_tasks(self.storage, 42, self.day)
        table, query = self.storage._sb_get.call_args.args
        self.assertEqual(table, "agency_stagirite_tasks")
        self.assertEqual(query["owner_telegram_id"], "eq.42")
        self.assertEqual(query["task_kind"], "eq.daily_candidates")
        path = "result->daily_candidate_feed->daily_batches->2026-12-18"
        self.assertEqual(query[path], "not.is.null")
        self.assertIn("batch:" + path, query["select"])
        self.assertEqual(len(self.recent), 100)
        self.assertEqual(latest_batch(tasks, self.day), self.row["batch"])
        self.assertFalse(latest_batch(tasks, date(2026, 12, 17)))
        report = evaluate_owner({"passport": {}}, tasks, self.day)
        self.assertEqual(report["signals"]["candidate_count"], 5)
        self.assertNotIn("daily_batch_missing", [i["code"] for i in report["issues"]])

    def test_existing_feed_avoids_extra_read(self):
        self.recent.append({"result": {"weekly_goal": {"daily_batches": {
            self.day.isoformat(): self.row["batch"]}}}})
        self.assertIs(_audit_tasks(self.storage, 42, self.day), self.recent)
        self.storage._sb_get.assert_not_called()

    def test_missing_and_malformed_results_do_not_create_candidates(self):
        for rows in ([], [{"batch": None}], [{"batch": []}], [{"batch": {}}]):
            self.storage._sb_get.return_value = rows
            tasks = _audit_tasks(self.storage, 42, self.day)
            self.assertFalse(latest_batch(tasks, self.day))
            report = evaluate_owner({"passport": {}}, tasks, self.day)
            self.assertIn("daily_batch_missing", [i["code"] for i in report["issues"]])

    def test_preserve_duplicate_warning_and_do_not_double_count_task(self):
        self.recent.append({"id": "feed", "task_kind": "daily_candidates"})
        self.row["batch"]["candidate_ids"] = [1, 1, 2, 3, 4]
        tasks = _audit_tasks(self.storage, 42, self.day)
        self.assertEqual(len(tasks), len(self.recent))
        report = evaluate_owner({"passport": {}}, tasks, self.day)
        self.assertIn("duplicate_candidate_ids", [i["code"] for i in report["issues"]])
