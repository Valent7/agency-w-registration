"""Offline tests for Neonia's Telegram-group daily source.

The selected group supplies active candidates under the current targeting
policy. Personal contacts do not silently replace group candidates in chat mode.
"""
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import neonia_daily_source as policy
import neonia_chat_daily_worker as worker
import telegram_scout_worker as scout_storage


class DailySourcePolicy(unittest.TestCase):
    def test_group_never_matches_contact_batch(self):
        group=9211
        contact_batch={"candidate_ids":[1,2,3,4,5],
                       "source":"neonia_sequential_queue"}
        self.assertFalse(policy.matches_daily_batch(contact_batch,"chats",group))
        correct={"candidate_ids":[6,7,8,9,10],
                 "source":"neonia_sequential_queue",
                 "source_signature":"chats:9211:network-non-ai-v2"}
        self.assertTrue(policy.matches_daily_batch(correct,"chats",group))
        self.assertFalse(policy.matches_daily_batch(correct,"chats",9212))

    def test_group_selected_strictly(self):
        s={"daily_source_mode":"chats",
           "selected_source_chat":9211,
           "chats":[{"chat_id":9211,"type":"Супергруппа","title":"Preferred"},
                    {"chat_id":9212,"type":"Супергруппа","title":"Other"}]}
        self.assertEqual(policy.selected_chat_details(s)["title"],"Preferred")
        s["selected_source_chat"]=0
        self.assertIsNone(policy.selected_chat_details(s))
        self.assertEqual(policy.source_signature(*policy.owner_source(s)),"chats:unset:network-non-ai-v2")

    def test_no_contacts_fallback_when_group_missing(self):
        s={"daily_source_mode":"chats","selected_source_chat":9211,
           "chats":[{"chat_id":9212,"title":"Wrong","type":"Группа"}]}
        self.assertIsNone(policy.selected_chat_details(s))


class DummyStorage:
    def __init__(self):
        self.rows={}
        self.tasks={}
        self.task_exists=False
        self.last_payload=None

    def _workspace_row(self, owner_id):
        return {"encrypted_state":"fake","updated_at":"v1"}
    def _decrypt_json(self, value):
        return self.state
    def _encrypt_json(self, data):
        self.state=data
        return "fake"
    def _normalize_candidate_list(self, data):
        return data
    def _merge_candidate_results(self, old, new):
        ids={int(v["telegram_id"]):v for v in old}
        ids.update({int(v["telegram_id"]):v for v in new})
        return list(ids.values())
    def _shown_candidate_ids(self,*args,**kwargs):
        return {111}
    def _telegram_api_credentials(self):
        return (123,"fake")
    def _sent_ids(self,state):
        return set()
    def _blocked_ids(self,state):
        return set()
    def _known_contact_ids(self,state):
        return set()
    def _classify_workability(self,source,**kwargs):
        return {"work_state":"available","selection_blocked":False,"block_reason":""}
    def _split_analysis_value(self,items):
        return (items,[])
    def _analyze_candidates(self,passport,items):
        result=[]
        for item in items:
            result.append({
                "telegram_id":int(item["telegram_id"]),
                "business_relevant":True,
                "business_evidence":["публичный деловой сигнал"],
                "selection_blocked":False,
                "potential_interest":"высокий" if int(item["telegram_id"]) % 2 else "средний",
                "score":75 if int(item["telegram_id"]) % 2 else 50,
                "warmth":"холодный",
                "status":"Проанализирован",
            })
        return result
    def _candidate_priority(self,item):
        return (-int(item.get("score") or 0),int(item["telegram_id"]))
    def _load_tasks(self, owner_id):
        return [self.tasks["row"]] if self.task_exists else []
    def _active_weekly_task(self,tasks,day):
        return None
    def _daily_task(self,tasks):
        return tasks[0] if tasks else None
    def _ensure_daily_task(self, owner_id,tasks):
        self.task_exists=True
        self.tasks["row"]={"id":"abc","result":{"daily_candidate_feed":{"daily_batches":{}}}}
        return self.tasks["row"]
    def _sb_get(self,table,params):
        if table=="agency_stagirite_tasks":
            return [self.tasks["row"]]
        return []
    def _sb_patch(self,table,filters,payload,**kw):
        self.last_payload=payload
        if table=="agency_stagirite_tasks":
            self.tasks["row"]={**self.tasks["row"],**payload}
            return [self.tasks["row"]]
        return [{"updated_at":"v2"}]


@patch("vk_scout_worker._load_target_profiles", new=lambda _: {})
class PersonalContactRoutingTests(unittest.TestCase):
    def test_v7_contact_mode_reaches_contact_scan_instead_of_group_skip(self):
        state = {"schema_version":9,"daily_source_mode":"contacts",
                 "passport":{"analysis":{"audience":"business"}}}
        with patch.object(scout_storage, "_workspace_state", return_value=(state, {})), \
             patch.object(scout_storage, "_current_batch_info",return_value={}), \
             patch.object(scout_storage, "_fetch_contacts_and_statuses",new=__import__("unittest").mock.AsyncMock(return_value=([],{}))), \
             patch.object(worker,"process",side_effect=AssertionError("Wrong source worker")):
            result = scout_storage.process_owner_once(77,"fake")
        self.assertEqual(result["status"],"empty")
        self.assertIn("контакты",result["reason"].lower())

    def test_contacts_require_evidence_and_fit_score(self):
        qualified = {
            "score":50,"business_relevant":True,
            "business_evidence":["Visible repeated admin work"],
            "work_state":"available","selection_blocked":False,
            "_stagirite_activity_tier":0,
            "analysis_policy_version":policy.CANDIDATE_POLICY_VERSION,
            "network_business_signal":True,"ai_provider_or_expert":False,
        }
        check = scout_storage._qualified_personal_candidate
        self.assertTrue(check(qualified))
        self.assertFalse(check({**qualified,"score":49}))
        self.assertFalse(check({**qualified,"business_evidence":[]}))
        self.assertFalse(check({**qualified,"_stagirite_activity_tier":None}))

    def test_complete_selected_group_returns_without_topup(self):
        state={"schema_version":9,"daily_source_mode":"chats",
               "selected_source_chat":9211}
        with patch.object(scout_storage,"_workspace_state",return_value=(state,{})), \
             patch.object(worker,"process",return_value={
                 "status":"ready","count":5,"complete":True
             }) as called, \
             patch.object(
                 scout_storage,
                 "_topup_from_other_telegram_groups",
                 side_effect=AssertionError("top-up must not run for 5/5"),
             ):
            result = scout_storage.process_owner_once(77,"fake")
        self.assertEqual(result["status"],"ready")
        self.assertEqual(result["count"],5)
        called.assert_called_once()

    def test_incomplete_selected_group_tops_up_from_other_groups(self):
        state={"schema_version":9,"daily_source_mode":"chats",
               "selected_source_chat":9211,
               "passport":{"analysis":{"audience":"business"}}}
        alternate=[
            {"telegram_id":3,"username":"u3","source_chat_id":9212},
            {"telegram_id":4,"username":"u4","source_chat_id":9212},
            {"telegram_id":5,"username":"u5","source_chat_id":9213},
        ]
        with patch.object(scout_storage,"_workspace_state",return_value=(state,{})), \
             patch.object(worker,"process",return_value={
                 "status":"incomplete","count":2,"complete":False,"missing":3
             }) as called, \
             patch.object(
                 scout_storage,"_current_batch_info",
                 return_value={"candidate_ids":[1,2]},
             ), \
             patch.object(
                 scout_storage,"_topup_from_other_telegram_groups",
                 return_value=alternate,
             ) as topup, \
             patch.object(
                 scout_storage,"_save_candidate_results_only",
                 return_value=True,
             ), \
             patch.object(
                 scout_storage,"_write_daily_batch",
                 return_value={"candidate_ids":[1,2,3,4,5],"complete":True},
             ):
            result = scout_storage.process_owner_once(77,"fake")
        self.assertEqual(result["status"],"ready")
        self.assertEqual(result["count"],5)
        self.assertEqual(result["missing"],0)
        called.assert_called_once()
        topup.assert_called_once()


class CandidateExclusionTests(unittest.TestCase):
    def test_manual_exclusion_is_a_hard_block_for_future_selection(self):
        state = {
            "blocked_first_messages": [{"telegram_id": 101}],
            "excluded_candidates": [
                {"telegram_id": 202, "reason": "Удалён владельцем"},
            ],
        }
        self.assertEqual(scout_storage._blocked_ids(state), {101, 202})


class DailyWorkerTests(unittest.TestCase):
    def setUp(self):
        real_datetime = datetime
        class Daytime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz).replace(hour=12)
        clock = patch.object(worker, 'datetime', Daytime)
        clock.start()
        self.addCleanup(clock.stop)
        fixture_clock = patch(__name__ + '.datetime', Daytime)
        fixture_clock.start()
        self.addCleanup(fixture_clock.stop)
        self.storage=DummyStorage()
        self.storage.state={
            "schema_version":9, "daily_source_mode":"chats",
            "selected_source_chat":9211,
            "chats":[{"chat_id":9211,"type":"Супергруппа","title":"Preferred Group",
                      "participants_count":12888}],
            "processed_candidates":[111],
            "chat_offsets":{},
            "source_progress":{},
            "candidates":[],
            "passport":{"analysis":{"target":"деловые люди, которым полезна передача рутины ИИ"}},
        }
    def test_group_only_daily_five_comes_from_active_authors_and_is_ranked(self):
        async def fake_active(session,apiid,hash,chat,excluded,desired,message_limit):
            self.assertEqual(chat["title"],"Preferred Group")
            self.assertIn(111,excluded)
            return ([{
                "telegram_id":i,"name":str(i),"username":f"author{i}","source_chat_id":9211,
                "source_chat_title":"Preferred Group","source_type":"telegram_chat",
                "source":"Telegram-чат: Preferred Group",
                "public_info":"Обсуждает бизнес, команду и автоматизацию рабочих процессов в публичном сообщении.",
                "group_messages":["Как автоматизировать работу команды и освободить время для клиентов?"],
                "activity_eligible":True,"telegram_activity_label":"писал сегодня",
                "last_seen_at":datetime.now(timezone.utc).isoformat(),
                "activity_precision":"group_message_exact",
                "_stagirite_activity_tier":0,
            "analysis_policy_version":policy.CANDIDATE_POLICY_VERSION,
            "network_business_signal":True,"ai_provider_or_expert":False,"has_message_history":False,"recent_messages":[],
            } for i in range(201,207)],120)
        async def should_not_need_members(*args,**kwargs):
            raise AssertionError("participant list must not be required when active authors provide five")
        with patch.object(worker,"_read_active_group_authors",new=fake_active), \
             patch.object(worker,"_read_selected_members",new=should_not_need_members):
            result=worker.process(77,"fake",self.storage.state,self.storage)
        self.assertEqual(result["status"],"prepared",result)
        self.assertEqual(result["count"],5)
        stored_batch=self.storage.tasks["row"]["result"]["daily_candidate_feed"]["daily_batches"][
            worker.datetime.now(worker.BERLIN).date().isoformat()]
        self.assertEqual(stored_batch["source_signature"],"chats:9211:network-non-ai-v2")
        self.assertEqual(stored_batch["source"],"neonia_group_activity_targeting")
        self.assertEqual(len(stored_batch["candidate_ids"]),5)
        self.assertNotIn(111,stored_batch["candidate_ids"])
        self.assertTrue(all(201 <= cid <= 206 for cid in stored_batch["candidate_ids"]))
        self.assertEqual(self.storage.state["source_progress"]["selection_method"],"active_group_authors")
        self.assertEqual(self.storage.state["source_progress"]["today"],5)

    def test_local_fallback_requires_practical_agency_signal(self):
        for text in (
            "Обсуждение сетевого бизнеса и работы команды",
            "Не успеваю отвечать на сообщения клиентов, слишком много рутины",
            "Каждый день веду соцсети, публикации и заявки вручную",
        ):
            with self.subTest(text=text):
                self.assertTrue(worker._local_business_signal(
                    {"public_info":text,"group_messages":[]}))
        self.assertFalse(worker._local_business_signal(
            {"public_info":"Доброе утро всем","group_messages":[]}))

    def test_group_author_requires_freshness_and_username(self):
        now = datetime(2026, 10, 30, 7, tzinfo=timezone.utc)
        base = {
            "username":"active_person", "activity_precision":"group_message_exact",
            "last_seen_at":now.isoformat(),
        }
        self.assertTrue(worker._eligible_group_author(base, now))
        self.assertFalse(worker._eligible_group_author(
            {**base, "username":""}, now))
        self.assertFalse(worker._eligible_group_author(
            {**base, "last_seen_at":(now-timedelta(days=30)).isoformat()}, now))
        self.assertFalse(worker._eligible_group_author(
            {**base, "activity_precision":"unknown"}, now))
        self.assertFalse(worker._eligible_group_author(
            {**base, "last_seen_at":"unknown"}, now))

    def test_rank_rejects_unreachable_and_stale_even_if_model_likes_them(self):
        now=datetime.now(timezone.utc)
        def card(uid, age_days, username):
            return {
                "telegram_id":uid, "username":username, "name":str(uid),
                "last_seen_at":(now-timedelta(days=age_days)).isoformat(),
                "activity_precision":"group_message_exact",
                "source_chat_id":9211, "group_messages":["Рутина и бизнес"],
            }
        results=worker._rank_active_group_authors(
            self.storage.state,self.storage,
            [card(201,0,"good201"),card(202,90,"old202"),
             card(203,0,"")],5)
        self.assertEqual([item["telegram_id"] for item in results],[201])

    def test_minimum_fit_and_evidence_are_mandatory(self):
        now = datetime.now(timezone.utc)
        candidate = {
            "telegram_id":220, "username":"real_person", "score":50,
            "activity_precision":"group_message_exact",
            "last_seen_at":now.isoformat(),
            "business_relevant":True,
            "business_evidence":["публичная просьба автоматизировать работу"],
            "work_state":"available","selection_blocked":False,
        }
        self.assertTrue(worker._recommended_group_candidate(candidate))
        self.assertFalse(worker._recommended_group_candidate({**candidate,"score":49}))
        self.assertFalse(worker._recommended_group_candidate({**candidate,"business_evidence":[]}))
        self.assertFalse(worker._recommended_group_candidate({**candidate,"business_relevant":False}))
        self.assertFalse(worker._recommended_group_candidate({**candidate,"username":""}))

    def test_shortage_never_filled_by_inactive_group_members(self):
        async def only_two(session,apiid,hash,chat,excluded,desired,message_limit):
            now = datetime.now(timezone.utc).isoformat()
            return ([{
                "telegram_id":i, "name":str(i), "username":f"author{i}",
                "source_chat_id":9211, "source_chat_title":"Preferred Group",
                "source_type":"telegram_chat", "source":"Telegram-чат: Preferred Group",
                "public_info":"Рутина и автоматизация", "group_messages":["Много рутины в работе"],
                "activity_eligible":True,"activity_precision":"group_message_exact",
                "last_seen_at":now, "telegram_activity_label":"писал сегодня",
                "has_message_history":False, "recent_messages":[],
            } for i in (221,222)], 120)
        async def members(*args,**kwargs):
            return ([{"telegram_id":333,"name":"Inactive group member",
                      "username":"old_member","telegram_activity_label":"время неизвестно"}],
                    300,10,False)
        with patch.object(worker,"_read_active_group_authors",new=only_two), \
             patch.object(worker,"_read_selected_members",new=members):
            result=worker.process(77,"fake",self.storage.state,self.storage)
        self.assertEqual(result["status"],"searching")
        self.assertEqual(result["count"],2)
        self.assertEqual(result["missing"],3)
        batch=self.storage.tasks["row"]["result"]["daily_candidate_feed"]["daily_batches"][
            worker.datetime.now(worker.BERLIN).date().isoformat()]
        self.assertEqual(len(batch["candidate_ids"]),2)
        self.assertNotIn(333,batch["candidate_ids"])

    def test_missing_group_no_fallback(self):
        self.storage.state["selected_source_chat"]=9999
        result=worker.process(77,"fake",self.storage.state,self.storage)
        self.assertEqual(result["status"],"skip")
        self.assertFalse(self.storage.task_exists)

    def test_already_prepared_batch_stays_same(self):
        self.storage.state["candidates"] = [{
            "telegram_id":i, "username":f"author{i}", "source_chat_id":9211,
            "activity_precision":"group_message_exact",
            "last_seen_at":datetime.now(timezone.utc).isoformat(),
            "business_relevant":True, "business_evidence":["доказательство рутины"],
            "score":75,"work_state":"available","selection_blocked":False,
        } for i in range(201, 206)]
        self.storage.task_exists=True
        day=worker.datetime.now(worker.BERLIN).date().isoformat()
        self.storage.tasks["row"]={"id":"abc",
            "result":{"daily_candidate_feed":{"daily_batches":{day:{
                "candidate_ids":[201,202,203,204,205],
                "source":"neonia_sequential_queue",
                "source_signature":"chats:9211:network-non-ai-v2"}}}}}
        result=worker.process(77,"fake",self.storage.state,self.storage)
        self.assertEqual(result["status"],"ready")


if __name__=="__main__":
    unittest.main()


def test_chat_queue_uses_durable_daily_count_and_visible_member_list():
    from neonia_daily_source import queue_summary

    queue = queue_summary({
        "total": 1589, "today": 0, "source_name": "Личные контакты Telegram",
        "preferred_chat_title": "Golden Connect",
        "public_message_checkpoints": {"1866473691": {"member_offset": 22, "members_exhausted": True}},
    }, "chats", 1866473691, {"active": True, "candidate_ids": [1, 2, 3, 4, 5]})
    assert queue["source"] == "Telegram-чат: Golden Connect"
    assert queue["metrics"][0][1] == 22
    assert queue["metrics"][-1] == ("Сегодня", 5)


def test_stale_workspace_write_preserves_current_search_queue():
    import pytest
    from workspace_persistence import QUEUE_FIELDS, _merge_search_queue

    baseline = dict.fromkeys(QUEUE_FIELDS)
    baseline["source_progress"] = {"public_message_checkpoints": {"1": {"oldest": 200}}}
    local = {**baseline, "other_workspace_data": "edited"}
    durable = {
        **baseline, "daily_source_mode": "chats", "selected_source_chat": 1,
        "source_progress": {"public_message_checkpoints": {"1": {"oldest": 140}, "2": {"oldest": 90}}},
        "candidates": [{"telegram_id": 1}],
    }
    merged = _merge_search_queue(local, baseline, durable)
    assert all(merged[key] == durable[key] for key in QUEUE_FIELDS)
    assert merged["other_workspace_data"] == "edited"
    with pytest.raises(RuntimeError, match="другой вкладке"):
        _merge_search_queue({**local, "source_progress": {}}, baseline, durable)


def test_morning_window_is_berlin_and_runs_only_after_fifth_december():
    from datetime import datetime, timezone
    from unittest.mock import patch
    import neonia_pilot_daily as pilot

    with patch("agency_access_control.is_agency_access_revoked", return_value=False), \
         patch.object(pilot, "_channel", return_value={"status": "completed"}) as once:
        assert pilot.run_director_morning(datetime(2026, 12, 5, 5, tzinfo=timezone.utc))["status"] == "outside_morning_window"
        assert pilot.run_director_morning(datetime(2026, 12, 6, 4, tzinfo=timezone.utc))["status"] == "outside_morning_window"
        assert pilot.run_director_morning(datetime(2026, 12, 6, 5, tzinfo=timezone.utc))["status"] == "completed"
        assert once.call_count == 1
        assert once.call_args.args[0] == "director_morning"


def test_selected_source_lock_blocks_second_executor_until_release():
    from unittest.mock import patch
    import pytest
    import neonia_selected_source as selected

    with patch.object(selected.storage, "_sb_post", side_effect=[[{}], []]), \
         patch.object(selected.storage, "_sb_patch", side_effect=[[], [{}]]) as patch_row:
        with selected.selected_search_lock(1):
            with pytest.raises(RuntimeError, match="уже выполняется"):
                with selected.selected_search_lock(1):
                    raise AssertionError("parallel executor entered")
        assert "result->>token" in patch_row.call_args.args[1]


def test_morning_never_triggers_stories_on_telegram_failure():
    from unittest.mock import patch
    import neonia_pilot_daily as pilot

    with patch("neona_story_drafts.run_daily_stories", side_effect=AssertionError) as radar, \
         patch("stagirite_center.ensure_weekly_candidates_for_neona", side_effect=TimeoutError), \
         patch.object(pilot.telegram, "_workspace_state", side_effect=AssertionError("paid draft stage")):
        report = pilot._director_morning_results()
        assert report["partners"]["ok"] is False
        radar.assert_not_called()
        assert "stories" not in report
        assert report["status"] == "partial"


def test_morning_journal_reuses_saved_run_and_open_tab_preserves_its_cursor():
    from datetime import datetime, timezone
    from unittest.mock import patch

    import neonia_pilot_daily as pilot
    from workspace_persistence import QUEUE_FIELDS, _merge_search_queue

    rows = {}
    before = dict.fromkeys(QUEUE_FIELDS)
    before["source_progress"] = {"public_message_checkpoints": {"1": {"oldest": 200}}}
    after = {**before, "source_progress": {"public_message_checkpoints": {"1": {"oldest": 140}}}}

    def insert(_table, row, **_kwargs):
        if row["id"] in rows:
            return []
        rows[row["id"]] = dict(row)
        return [row]

    def read(_table, filters):
        return [rows[filters["id"][3:]]]

    def save(_table, filters, changes):
        row = rows[filters["id"][3:]]
        row.update(changes)
        return [row]

    def cycle():
        assert _merge_search_queue(before, before, after)["source_progress"] == after["source_progress"]
        return {"status": "partial", "partners": {"candidate_ids": [1, 2]}, "stories": {"found": 5, "ready": 0}}

    with patch("agency_access_control.is_agency_access_revoked", return_value=False), \
         patch.object(pilot.telegram, "_sb_post", side_effect=insert), \
         patch.object(pilot.telegram, "_sb_get", side_effect=read), \
         patch.object(pilot.telegram, "_sb_patch", side_effect=save), \
         patch.object(pilot, "_director_morning_results", side_effect=cycle) as work:
        time = datetime(2026, 12, 6, 5, tzinfo=timezone.utc)
        first = pilot.run_director_morning(time)
        repeat = pilot.run_director_morning(time)
        work.assert_called_once()
        assert repeat == {**first, "reused": True}


def test_status_update_preserves_concurrent_topup_and_rejects_conflicting_status():
    from workspace_persistence import _merge_candidate_statuses
    card = {"telegram_id":1, "status":"pending"}
    local = [{**card,"status":"edited"}]
    remote = [{"telegram_id":2}, {**card, "evidence":"new"}]
    assert _merge_candidate_statuses([card],local,remote) == [remote[0],{**local[0],"evidence":"new"}]
    assert _merge_candidate_statuses([card],local,[]) is None
    assert _merge_candidate_statuses([card],local,[{**card,"status":"sent"}]) is None
