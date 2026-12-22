import os
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
import neona_google_calendar as g


class CalendarTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, NEONA_GCAL_OWNER_ID="42", NEONA_GCAL_CALENDAR_ID="primary")
        env.start()
        g.activate()
        self.addCleanup(env.stop)
        self.row = dict(owner_telegram_id=42, source="Неона — сайт test", status="Подтверждена",
            id="4c5",start_at="2027-01-03T11:00:00+00:00",end_at="2027-01-03T11:30:00+00:00",
            notes="private",contact_name="secret")
        self.saved = {}
        self.posts = 0
        self.busy = []
        mock = patch.object(g,"api",side_effect=self.call)
        self.api = mock.start()
        self.addCleanup(mock.stop)

    def call(self, method, path, body=None):
        if path == "/freeBusy":
            return 200, {"calendars":{"primary":{"busy":self.busy}}}
        if method=="GET":
            return (200,self.saved) if self.saved else (404,{})
        if method=="POST":
            self.posts += 1
            self.saved = dict(body,status="confirmed")
            if self.posts == 1:
                raise TimeoutError("lost reply after successful insert")
            return 200,self.saved
        if method=="DELETE":
            self.saved = {}
            return 204,{}
        raise AssertionError(method)

    def test_retry_after_timeout_and_cancel(self):
        with self.assertRaises(TimeoutError):
            g.reconcile(self.row)
        g.reconcile(self.row)
        g.reconcile(self.row)
        self.assertEqual(self.posts,1)
        self.assertNotIn("secret",str(self.saved))
        self.assertNotIn("private@",str(self.saved))
        self.assertNotIn("notes",self.saved)
        g.reconcile(dict(self.row,status="Отменена"))
        self.assertFalse(self.saved)

    def test_other_partners(self):
        g.reconcile(dict(self.row,owner_telegram_id=43))
        g.reconcile(dict(self.row,source="manual"))
        self.api.assert_not_called()

    def test_google_busy(self):
        self.busy = [{"start":self.row["start_at"]}]
        with self.assertRaises(RuntimeError):
            g.reconcile(self.row)
        self.assertEqual(self.posts,0)

    def test_error_is_not_free(self):
        now = datetime.now(timezone.utc)
        self.api.side_effect = TimeoutError()
        self.assertEqual(g.available(42,now,now),"unavailable")

    def test_wrong_event(self):
        self.saved = {"id":"some-other-event"}
        with self.assertRaises(RuntimeError):
            g.reconcile(dict(self.row,status="Отменена"))
        self.assertTrue(self.saved)

    def test_timezones(self):
        self.assertTrue(g.same_time("2027-01-03T14:00:00+03:00","2027-01-03T11:00:00Z"))
