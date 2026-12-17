import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock
from neona_director_handoff import attach, handoff_status, preview
from neonia_delegation_policy import PILOT_OWNER


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.out = dict(direction="от владельца",text="Когда вам удобно созвониться?",
                        date=self.now.isoformat(),message_id=12)
        self.answer = dict(direction="от контакта",text="Завтра после 18",message_id=14)
        self.core = Mock()
        self.core._dialog_state.return_value = None

    def test_local_draft(self):
        self.assertIn("После 18:00", preview([self.out,self.answer]))
        self.assertFalse(preview([self.out,self.answer,self.out]))
        self.assertFalse(preview([self.out,dict(self.answer,text="Нет")]))
        self.assertFalse(preview([self.out,dict(self.answer,text=""),self.answer]))

    def test_selected_only(self):
        attach(self.core,PILOT_OWNER,7,[self.out],[self.out],"Имя",self.now)
        call = self.core.register_confirmed_telegram_touch.call_args
        self.assertEqual(call.args[:3],(PILOT_OWNER,7,12))
        self.assertTrue(call.kwargs["new_only"])

    def test_no_replay(self):
        for latest in ([self.answer],[],[dict(self.out,message_id=18)]):
            with self.assertRaises(ValueError):
                attach(self.core,PILOT_OWNER,7,[self.out],latest,"",self.now)
        with self.assertRaises(ValueError):
            attach(self.core,PILOT_OWNER,7,[self.out],[self.out],"",self.now+timedelta(days=3))
        with self.assertRaises(ValueError):
            attach(self.core,7,8,[self.out],[self.out],"",self.now)
        self.core.register_confirmed_telegram_touch.assert_not_called()

    def test_no_overwrite(self):
        for row in ({"stage":"contact_closed"},{"context":{"telegram_owner_paused":True}},{}):
            self.core._dialog_state.return_value = row
            with self.assertRaises(ValueError):
                attach(self.core,PILOT_OWNER,7,[self.out],[self.out],"",self.now)
        self.core.register_confirmed_telegram_touch.assert_not_called()

    def test_state(self):
        self.assertEqual(handoff_status(None),"unlinked")
        self.assertEqual(handoff_status({"context":{"telegram_owner_paused":True}}),"paused")
        self.assertEqual(handoff_status({"stage":"contact_closed"}),"closed")
        ctx=dict(channel="telegram", telegram_followup_mode="allowed",confirmed_outbound_id=10,
                 inbound_draft_attempts={"12":{"status":"attempted"}})
        self.assertEqual(handoff_status({"context":ctx}),"attempted")
