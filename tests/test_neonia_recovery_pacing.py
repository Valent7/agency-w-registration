"""Offline-only checks using fake storage and Telegram clients."""
import asyncio
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock, patch
from uuid import uuid4, uuid5, NAMESPACE_URL
from test_catalog_wait import extract


class Pacing(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 14, 22, 32, tzinfo=timezone.utc)
        self.storage = Mock()
        self.env = dict(telegram=self.storage, storage=self.storage, TASK_TABLE="tasks",
                        datetime=datetime, timedelta=timedelta, BERLIN=timezone.utc,
                        contextmanager=contextmanager, uuid4=uuid4, uuid5=uuid5, NAMESPACE_URL=NAMESPACE_URL)
        extract("neonia_pilot_daily.py", {"_find_telegram_wait", "TelegramSearchPaused"}, self.env)
        extract("neonia_selected_source.py", {"_scope_lock","selected_search_lock","_next_public_groups"}, self.env)
        self.wait = self.env["_find_telegram_wait"]
        self.enterContext(patch.dict(sys.modules, {"neonia_delegation_policy": SimpleNamespace(PILOT_OWNER=1)}))

    def test_short_warnings_escalate_without_touching_delivery(self):
        for count, minutes in enumerate((15,30,60), 1):
            self.storage._sb_get.return_value = [
                {"result":{"seconds":11,"until":(self.now+timedelta(seconds=11,minutes=-12*i)).isoformat()}}
                for i in range(count)]
            self.assertEqual(self.wait(1,self.now+timedelta(seconds=12),background=True),
                             self.now+timedelta(minutes=minutes))
            self.assertEqual(self.wait(1,self.now+timedelta(seconds=12)), self.now+timedelta(seconds=11))
            self.assertIsNone(self.wait(1,self.now+timedelta(minutes=minutes),background=True))
        self.storage._sb_post.assert_not_called()

    def test_long_pause_exact_deadline_and_clean_recovery(self):
        self.storage._sb_get.return_value = [{"result":{"until":self.now.isoformat(),"seconds":55105}}]
        with self.assertRaises(self.env["TelegramSearchPaused"]) as e:
            self.wait(1,self.now-timedelta(microseconds=1),background=True)
        self.assertEqual(e.exception.until,self.now)
        self.assertIsNone(self.wait(1,self.now,background=True))
        self.storage._sb_get.return_value = []
        self.assertIsNone(self.wait(1,self.now,background=True))

    def test_prioritize_results_never_consume_other_groups(self):
        groups = [{"chat_id":i} for i in range(4)]
        scores = {"0":{"found":4,"last":{"paused":True}}, "2":{"found":1}}
        select = self.env["_next_public_groups"]
        self.assertEqual(select(groups,scores,self.now,self.now),[groups[2]])
        self.assertEqual(select(groups,scores,self.now+timedelta(hours=1),self.now),[groups[2],groups[1]])
        self.assertEqual(select(groups[0:1],scores,self.now,None),groups[0:1])
        self.assertEqual([g["chat_id"] for g in groups],list(range(4)))

    def test_concurrent_scopes_and_release_on_exception(self):
        locks = {}
        def create(table,row,**kwargs):
            if row["id"] in locks:
                return []
            locks[row["id"]] = row["result"]["token"]
            return [row]
        def update(table,filters,body):
            key = filters["id"][3:]
            if locks.get(key) != filters.get("result->>token","")[3:]:
                return []
            del locks[key]
            return [body]
        self.storage._sb_post.side_effect = create
        self.storage._sb_patch.side_effect = update
        lock = self.env["selected_search_lock"]
        with self.assertRaises(ValueError):
            with lock(1):
                with self.assertRaises(RuntimeError):
                    with lock(1,scope="stories"):
                        self.fail("overlap")
                with lock(2):
                    self.assertEqual(len(locks),3)
                raise ValueError("read failed")
        self.assertFalse(locks)
        with self.env["_scope_lock"](1,"stories"):
            with self.assertRaises(RuntimeError):
                with lock(1):
                    self.fail("browser overlap")
            self.assertEqual(len(locks),1)
        self.assertFalse(locks)

    def test_only_one_catalogue_query_per_pass(self):
        client = AsyncMock(return_value=SimpleNamespace(chats=[]))
        client.get_me.return_value = SimpleNamespace(id=1)
        self.storage._telegram_api_credentials.return_value = (1,"test")
        self.env.update(TelegramClient=Mock(return_value=client),StringSession=str,db=self.storage,
                        PILOT_OWNER=1,QUERIES=[("a","b")],PROFESSIONS=[],SearchRequest=Mock())
        extract("neonia_group_catalog.py",{"discover"},self.env)
        state = {}
        asyncio.run(self.env["discover"]("test",state,self.now))
        client.assert_awaited_once()
        client.disconnect.assert_awaited_once()
        self.assertEqual(state["cursor"],1)
