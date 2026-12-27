"""Offline regression tests for the read-only Scout report history."""
import os
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


class ReportHistoryTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.http.get.return_value.json.return_value = [{"verdict": "ok"}]
        self.ui = Mock()
        with patch.dict(sys.modules, {"requests": self.http, "streamlit": self.ui}):
            self.load = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scout_center.py"))["load_reports"]
        self.settings = {"SUPABASE_URL": "https://example.invalid/", "SUPABASE_SECRET_KEY": "fixture"}
        self.addCleanup(self.http.post.assert_not_called)

    def test_missing_file_uses_environment_and_keeps_owner_filter(self):
        self.ui.secrets.get.side_effect = FileNotFoundError()
        with patch.dict(os.environ, self.settings, clear=True):
            self.assertEqual(self.load(1, 200), [{"verdict": "ok"}])
        self.http.get.assert_called_once()
        args, kwargs = self.http.get.call_args
        self.assertEqual(args[0], "https://example.invalid/rest/v1/agency_competitor_reports")
        self.assertEqual(kwargs["params"]["owner_telegram_id"], "eq.1")
        self.assertEqual(kwargs["params"]["limit"], "20")
        self.assertEqual(kwargs["headers"]["apikey"], "fixture")

    def test_streamlit_pair_has_priority(self):
        self.ui.secrets = self.settings
        with patch.dict(os.environ, {"SUPABASE_URL": "https://other.invalid",
                                     "SUPABASE_SECRET_KEY": "other"}, clear=True):
            self.load(2)
        args, kwargs = self.http.get.call_args
        self.assertTrue(args[0].startswith("https://example.invalid/"))
        self.assertEqual(kwargs["headers"]["apikey"], "fixture")
        self.assertEqual(kwargs["params"]["owner_telegram_id"], "eq.2")

    def test_no_file_or_environment(self):
        self.ui.secrets.get.side_effect = FileNotFoundError()
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.load(1), [])
        self.http.get.assert_not_called()

    def test_partial_settings_do_not_mix_sources(self):
        for name in self.settings:
            self.ui.secrets = {name: self.settings[name]}
            with patch.dict(os.environ, self.settings, clear=True):
                self.assertEqual(self.load(1), [])
        self.http.get.assert_not_called()

    def test_storage_error_stays_local(self):
        self.ui.secrets = self.settings
        self.http.get.side_effect = TimeoutError()
        self.assertEqual(self.load(1), [])


if __name__ == "__main__":
    unittest.main()
