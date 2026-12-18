import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import neona_touch_watch as watch


class TouchWatch(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.storage = Mock()
        self.storage._workspace_state.return_value = ({"candidates":[]}, "version")
        self.storage._blocked_ids.return_value = set()
        self.storage._decrypt_json.return_value = {"text":"the approved comment"}
        self.storage._sb_post.side_effect = lambda t,row,**kw:[row]
        self.common = {"sent_at":(self.now-timedelta(minutes=2)).isoformat(), "message_id":47}
        self.story = {"task_kind":watch.STORY,"id":watch.key("agency-w:story-reply:1:2:7"),
                      "status":"Выполнено", "result":{**self.common,"recipient":2,"story_id":7,"encrypted_text":"sample"}}
        self.action = {"task_kind":watch.ACTION,"id":watch.key("agency-w:neona:1:3:send:"),
                       "result":{"action":"send","contact_id":3}}
        self.editor = {"result":{**self.common,"dispatched_at":self.common["sent_at"],"state":"sent"}}

    def run_watch(self, exclude=False):
        return watch.reconcile(self.storage,1,self.now,lambda row,peer:exclude)

    def test_confirmed_both_paths(self):
        self.storage._sb_get.side_effect = [[self.story,self.action],[self.editor],[],[]]
        totals = self.run_watch()
        self.assertEqual(totals["recovered"],2)
        for call,kind,peer in zip(self.storage._sb_post.call_args_list,
                ["telegram_story_reply","agency_w_first_message"],[2,3]):
            self.assertIn("ignore-duplicates",call.kwargs["prefer"])
            self.assertEqual(call.args[0],"agency_dialog_states")
            row = call.args[1]
            self.assertEqual(row["contact_telegram_id"],peer)
            self.assertEqual(row["last_incoming_message_id"],47)
            self.assertEqual(row["context"]["activated_by"],kind)
            self.assertEqual(row["context"]["confirmed_outbound_id"],47)
            self.assertEqual(row["context"]["telegram_followup_mode"],"allowed")
            self.assertTrue(row["context"]["pre_activation_history_forbidden"])

    def test_pending_or_unconfirmed_never_enables(self):
        self.story["status"]="В работе"
        self.editor["result"]["state"]="sending"
        self.storage._sb_get.side_effect=[[self.story,self.action],[self.editor]]
        self.assertEqual(self.run_watch()["confirmed"],0)
        self.storage._sb_post.assert_not_called()

    def test_owner_pause_closed_and_hold_preserved(self):
        for state in [{"telegram_owner_paused":True},{"telegram_followup_mode":"incident_hold"},
                      {"contact_boundary":"do_not_contact"},{"telegram_followup_mode":"closed"}]:
            self.storage._sb_get.side_effect=[[self.story],[{"context":state}]]
            self.assertEqual(self.run_watch()["protected"],1)
        self.storage._sb_post.assert_not_called()
        self.storage._sb_patch.assert_not_called()

    def test_excluded_not_restored(self):
        self.storage._sb_get.side_effect=[[self.story],[]]
        self.assertEqual(self.run_watch(True)["protected"],1)
        self.storage._sb_post.assert_not_called()

    def test_expired_or_invalid_not_restored(self):
        self.action["id"]="wrong"
        self.story["result"]["sent_at"]=(self.now-timedelta(days=2)).isoformat()
        self.storage._sb_get.side_effect=[[self.story,self.action]]
        self.assertEqual(self.run_watch()["confirmed"],0)
        self.storage._sb_post.assert_not_called()

    def test_conflict_does_not_overwrite(self):
        self.storage._sb_get.side_effect=[[self.story],[]]
        self.storage._sb_post.side_effect=None
        self.storage._sb_post.return_value=[]
        self.assertEqual(self.run_watch()["recovered"],0)
        self.storage._sb_patch.assert_not_called()

    def test_idempotent_if_already_connected(self):
        state = {"channel":"telegram","telegram_followup_mode":"allowed","confirmed_outbound_id":47}
        self.storage._sb_get.side_effect=[[self.story],[{"context":state}]]
        self.assertEqual(self.run_watch()["linked"],1)
        self.storage._sb_post.assert_not_called()

    def test_bad_receipt_does_not_hide_following_confirmed_receipt(self):
        broken = dict(self.story, result=dict(self.story["result"], sent_at="unknown"))
        self.storage._sb_get.side_effect=[[broken,self.story],[]]
        totals = self.run_watch()
        self.assertEqual(totals["confirmed"],1)
        self.assertEqual(totals["recovered"],1)
        self.storage._sb_post.assert_called_once()
