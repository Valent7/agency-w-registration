"""Offline director regression. No sessions, API clients, network or sends."""
import asyncio
import sys
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from test_catalog_wait import extract
from neonia_passes import pending, record, remember_peers, reuse_peers


class Load(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 19, 14, 23, 1, tzinfo=timezone.utc)
        self.env = dict(datetime=datetime, timezone=timezone, timedelta=timedelta)
        extract("neonia_topup.py", {"_load_deadline"}, self.env)
        self.deadline = self.env["_load_deadline"]

    def row(self, minutes, lane="telegram_recovery"):
        return dict(channel=lane, updated_at=(self.now-timedelta(minutes=minutes)).isoformat())

    def test_group_rest_allows_stories(self):
        data = [self.row(5)]
        self.assertEqual(self.deadline(data,"groups"),self.now+timedelta(minutes=10))
        self.assertLess(self.deadline(data,"stories"),self.now)

    def test_story_rest_allows_groups_after_shared_gap(self):
        self.assertGreater(self.deadline([self.row(3,"story_watch")],"groups"),self.now)
        data = [self.row(4,"story_watch")]
        self.assertEqual(self.deadline(data,"groups"),self.now)
        self.assertEqual(self.deadline(data,"stories"),self.now+timedelta(minutes=176))

    def test_six_hour_ceiling_after_restart(self):
        data = [self.row(i*15) for i in range(1,17)]
        data.insert(1, self.row(6,"story_watch"))
        self.assertEqual(self.deadline(data,"groups"), self.now+timedelta(hours=2))
        self.assertEqual(self.deadline(data[:-1],"groups"),self.now)

    def test_replay_night_load(self):
        receipts = []
        for i in range(48):
            instant = self.now + i*timedelta(seconds=265)
            if not receipts or self.deadline(receipts,"groups") <= instant:
                receipts.append(dict(channel="telegram_recovery",updated_at=instant.isoformat()))
        self.assertLessEqual(len(receipts),14)

    def test_deduplicate_and_resume_next_day(self):
        point = {}
        groups = [dict(chat_id=7),dict(chat_id=7),dict(chat_id=8)]
        self.assertEqual(len(pending(point, groups, "2026-12-19")),2)
        stats = {"group_results":[dict(chat_id=7,latest=115),dict(chat_id=8,paused=True,latest=9)]}
        self.assertEqual(record(point,stats,groups),1)
        self.assertEqual([x["chat_id"] for x in pending(point,groups,"2026-12-19")],[8])
        self.assertEqual([x["min_post"] for x in pending(point,groups,"2026-12-20")],[115,0])
        record(point,{"group_results":[dict(chat_id=7,latest=91)]},groups)
        self.assertEqual(pending(point,groups,"2026-12-21")[0]["min_post"],115)

    def test_cache_scoped_and_invalidated(self):
        pool = [dict(chat_id=7)]
        batch = [dict(pool[0])]
        state = {}
        reuse_peers(state,batch)
        batch[0]["_verified_peer"] = 123
        stats = {"group_results":[dict(chat_id=7)]}
        remember_peers(state,batch,stats,pool)
        self.assertNotIn("123",str(stats)+str(pool))
        reuse_peers({},batch)
        self.assertNotIn("_verified_peer",batch[0])
        reuse_peers(state,batch)
        self.assertEqual(batch[0]["_verified_peer"],123)
        stats["group_results"][0]["failed"] = True
        remember_peers(state,batch,stats,pool)
        self.assertFalse(state["public_peers"])

    def test_cached_lookup_rechecks_public_identity_once(self):
        client = AsyncMock()
        client.is_user_authorized.return_value = True
        client.get_entity.return_value = SimpleNamespace(id=8,megagroup=True,username="changed")
        env = dict(TelegramClient=Mock(return_value=client),StringSession=str)
        extract("neonia_chat_daily_worker.py", {"_read_active_group_authors"},env)
        chat = dict(chat_id=7,public_username="publicgroup",_verified_peer=123)
        types = SimpleNamespace(InputPeerChannel=lambda gid,ref:(gid,ref))
        with patch.dict(sys.modules,{"telethon.tl.types":types}), self.assertRaises(ValueError):
            asyncio.run(env["_read_active_group_authors"]("test",0,"",chat,set(),public_only=True))
        client.get_entity.assert_awaited_once_with((7,123))
        client.iter_messages.assert_not_called()
        client.disconnect.assert_awaited_once()
