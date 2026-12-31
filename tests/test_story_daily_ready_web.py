"""Offline regression for Story draft entry points. No Telegram/OpenAI/DB access."""
import ast
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

def module_defs(source, names, context):
    tree = ast.parse(source)
    chosen = [node for node in tree.body if
              isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    exec(compile(ast.Module(body=chosen, type_ignores=[]), "<actual-entrypoints>", "exec"), context)

class StoryTargets(unittest.TestCase):
    def setUp(self):
        source = globals().get("DRAFT_SOURCE") or (Path(__file__).parents[1] / "neona_story_drafts.py").read_text()
        self.rows, self.receipts, self.calls = [], [], []
        self.unknown = False
        self.approved = "123"
        self.owner = 123
        self.now = datetime.now(timezone.utc)
        self.items = [{"telegram_id": i, "story_id": 1, "username": "synthetic",
                       "expire_date": (self.now + timedelta(days=1)).isoformat(), "caption": "Synthetic"}
                      for i in range(1, 21)]
        class ProviderHTTPError(Exception):
            pass
        class ProviderTimeout(Exception):
            pass
        class Flood(Exception):
            pass
        class RPC(Exception):
            pass
        self.ProviderHTTPError = ProviderHTTPError
        self.Flood = Flood
        self.reservation = "reserved"
        self.fail = None
        self.context = {
            "datetime": datetime, "timezone": timezone, "asyncio": asyncio, "os": os,
            "uuid5": uuid5, "NAMESPACE_URL": NAMESPACE_URL,
            "storage": types.SimpleNamespace(_sb_get=self.read, _sb_post=self.write,
                        _encrypt_json=lambda d:d, _decrypt_json=lambda d:d),
            "DRAFT_TASK": "neona_story_prepared_reply", "TASK_TABLE": "tasks",
            "READY_STORY_TARGET":5, "DAILY_STORY_DRAFT_CAP":10,
            "requests":types.SimpleNamespace(HTTPError=ProviderHTTPError, Timeout=ProviderTimeout),
            "FloodWaitError":Flood, "RPCError":RPC,
            "_find_telegram_wait":lambda *a, **k:None, "_save_telegram_wait":lambda *a:None,
            "load_story_reply_topics":lambda owner:{"recommendations":self.items},
            "_eligible_story_authors":lambda owner, items:[x for x in items if x["telegram_id"] not in {1,2}],
            "is_ad_only_caption":lambda caption:False,
            "stored_dismissals":lambda owner:{3},
            "_reserve":lambda *a:self.reserve(), "account_story":self.account,
            "_public_content":self.evidence, "_generate":self.generate,
        }
        # Execute the entire actual module while providing network/storage import doubles.
        # Paths exercised below are real functions; only network and account state are mocked.
        mock_imports = {
            "requests": self.context["requests"],
            "telethon": types.SimpleNamespace(TelegramClient=object),
            "telethon.errors": types.SimpleNamespace(FloodWaitError=Flood, RPCError=RPC),
            "telethon.sessions": types.SimpleNamespace(StringSession=object),
            "telethon.tl.functions.stories": types.SimpleNamespace(GetStoriesByIDRequest=object),
            "telethon.tl.types": types.SimpleNamespace(InputPeerUser=object, StoryItem=object),
            "telegram_scout_worker":self.context["storage"],
            "story_dismissals":types.SimpleNamespace(dismissed_authors=lambda h:set(),
                          stored_dismissals=self.context["stored_dismissals"]),
            "neona_story_quality":types.SimpleNamespace(is_ad_only_caption=self.context["is_ad_only_caption"]),
            "neona_story_finance":types.SimpleNamespace(account_story=self.context["account_story"],
                          reserve_story=self.context["_reserve"]),
            "neonia_pilot_daily":types.SimpleNamespace(TASK_TABLE="tasks",
                          _find_telegram_wait=self.context["_find_telegram_wait"],
                          _save_telegram_wait=self.context["_save_telegram_wait"],
                          load_story_reply_topics=self.context["load_story_reply_topics"]),
        }
        ctx = {"__name__":"story_target_test_module"}
        with patch.dict(sys.modules, mock_imports):
            exec(compile(source,"<actual-neona-story-drafts>","exec"),ctx)
        # Limit the doubles to external state, content/model and Telegram access.
        for key in ("_eligible_story_authors","_public_content","_generate"):
            ctx[key]=self.context[key]
        self.context=ctx
        self.delivery = types.SimpleNamespace(SEND_TASK="send", stored_replies=lambda *a:{},
                            reply_state=lambda owner,item,receipts: item["telegram_id"] in
                            {x["result"]["recipient"] for x in self.receipts})
        self.ui = types.SimpleNamespace(_api_credentials=lambda:(), _load_session=lambda owner:"fake")
        self.modules = patch.dict(sys.modules, {"neona_story_delivery":self.delivery,
                              "telegram_stories_ui":self.ui, "marketing_audience_chat":types.SimpleNamespace(marketing_project_id=lambda owner: "fake-project")})
        self.modules.start()
        self.env = patch.dict(os.environ, {"NEONA_STORY_PREPARE_APPROVED_OWNER":self.approved,
                     "NEONA_OPENAI_API_KEY":"fake_text", "NEONA_TRANSCRIPTION_OPENAI_API_KEY":"fake_audio"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.modules.stop)

    def read(self, table, filters):
        if filters.get("task_kind") == "eq.telegram_story_api_pause":
            return [r for r in self.rows if r.get("task_kind")=="telegram_story_api_pause"]
        if table == "marketing_story_accounting":
            return [{"state":"unknown"}] if self.unknown else []
        if filters.get("task_kind") == "eq.send":
            self.assertIn("result->>sent_at", filters)
            self.assertNotIn("updated_at", filters)
            self.assertTrue(filters["result->>sent_at"].startswith("like."))
            prefix = filters["result->>sent_at"][5:-1]
            return [r for r in self.receipts if r["result"].get("sent_at","").startswith(prefix)]
        if filters.get("id","").startswith("in.("):
            ids = filters["id"][4:-1].split(",")
            return [r for r in self.rows if r["id"] in ids]
        return [r for r in self.rows if r.get("task_kind","neona_story_prepared_reply")=="neona_story_prepared_reply"]

    def write(self, table, row, **kw):
        self.rows.append(row)
        return [row]

    def reserve(self):
        return self.reservation

    @contextmanager
    def account(self,*args):
        before = len(self.calls)
        try:
            yield None
        finally:
            if self.fail and len(self.calls) > before:
                self.unknown = True

    async def evidence(self,session,api,item,key,usage):
        if item["telegram_id"] == 4:
            return None
        return {"author":item["telegram_id"],"partial_audio":False}

    def generate(self,evidence,key,usage):
        self.calls.append(evidence["author"])
        if self.fail:
            exc = self.ProviderHTTPError()
            exc.response=types.SimpleNamespace(status_code=int(self.fail), json=lambda: {"error":{"code":"project_spend_limit_exceeded" if self.fail==429 else "model_not_found"}})
            raise exc
        return {"description":"synthetic","reply":"Specific observation"}

    def process(self,items=None):
        return self.context["prepare_selected_replies"](self.owner, report_block=True,
                              items=self.items if items is None else items)

    def totals(self):
        return self.context["daily_story_comment_totals"](self.owner, self.now, self.items)

    def test_refill_until_daily_cap_unique_and_separate_delivery(self):
        self.assertEqual(self.process(),5)
        self.assertEqual(self.totals(),(5,0))
        first = [r["result"]["author_id"] for r in self.rows if r["result"]["outcome"]=="prepared"]
        self.assertTrue(set(first).isdisjoint({1,2,3,4}))
        self.assertEqual(self.process(),0)
        self.assertEqual(self.totals(),(5,0))
        self.receipts = [{"result":{"recipient":a,"message_id":1000+a,"sent_at":self.now.isoformat()}}
                         for a in first]
        self.assertEqual(self.process(),5)
        self.assertEqual(self.totals(),(10,5))
        self.assertEqual(self.process(),0)
        self.assertEqual(len(set(self.calls)),10)

    def test_search_entrypoint_daily_cap_stops_before_scan(self):
        for i in range(10):
            self.rows.append({"id":f"old-{i}","result":{"author_id":101+i,"outcome":"prepared",
                                                       "encrypted_draft":{"reply":"old"}}})
        self.context["_scan_next_stories"] = lambda *a: self.assertTrue(False, "unexpected scan")
        report = self.context["_search_and_prepare_replies"](self.owner)
        self.assertIn("предел подготовки 10", report)
        self.assertEqual(self.calls, [])

    def test_confirmed_receipts_count_unique_authors_and_sent_day(self):
        self.receipts = [
            {"result":{"recipient":1,"message_id":91,"sent_at":self.now.isoformat()}},
            {"result":{"recipient":1,"message_id":92,"sent_at":self.now.isoformat()}},
            {"result":{"recipient":2,"message_id":0,"sent_at":self.now.isoformat()}},
            {"result":{"recipient":3,"message_id":93,"sent_at":(self.now-timedelta(days=1)).isoformat()}},
        ]
        self.assertEqual(self.totals(),(0,1))

    def test_receipt_crosses_local_midnight_with_z_and_dst(self):
        for day in (datetime(2027,3,28,12,tzinfo=timezone.utc),
                    datetime(2027,10,31,12,tzinfo=timezone.utc)):
            from zoneinfo import ZoneInfo
            start=day.astimezone(ZoneInfo("Europe/Berlin")).replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc)
            self.receipts = [
                {"created_at":(start-timedelta(minutes=2)).isoformat(),
                 "result":{"recipient":1,"message_id":91,"sent_at":(start+timedelta(seconds=1)).isoformat().replace("+00:00","Z")}},
                {"result":{"recipient":2,"message_id":92,"sent_at":start.isoformat()}},
                {"result":{"recipient":3,"message_id":93,"sent_at":(start-timedelta(seconds=1)).isoformat()}},
                {"result":{"recipient":4,"message_id":94,"sent_at":(day+timedelta(minutes=1)).isoformat()}},
            ]
            self.assertEqual(self.context["daily_story_comment_totals"](self.owner,day,self.items),(0,2))

    def test_unknown_stops_before_generation(self):
        self.unknown=True
        with self.assertRaises(self.context["StoryPreparationUnavailable"]):
            self.process()
        self.assertEqual(self.calls,[])

    def test_404_stops_and_does_not_retry_other_authors(self):
        self.fail=404
        with self.assertRaises(self.context["StoryPreparationUnavailable"]):
            self.process()
        self.assertEqual(len(self.calls),1)
        with self.assertRaises(self.context["StoryPreparationUnavailable"]):
            self.process()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.totals(),(0,0))

    def test_429_stops_and_does_not_retry_other_authors(self):
        self.fail=429
        with self.assertRaises(self.context["StoryPreparationUnavailable"]):
            self.process()
        self.assertEqual(len(self.calls),1)
        with self.assertRaises(self.context["StoryPreparationUnavailable"]):
            self.process()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.totals(),(0,0))

    def test_legacy_metric_reports_known_and_unresolved_separately(self):
        self.rows.append({"id":"legacy-unmapped","result":{"outcome":"prepared",
                          "encrypted_draft":{"reply":"old"}}})
        self.assertEqual(self.context["daily_story_comment_summary"](self.owner,self.now,self.items),(0,0,1))
        self.rows.append({"id":"new","result":{"author_id":101,"outcome":"prepared",
                          "encrypted_draft":{"reply":"new"}}})
        self.assertEqual(self.context["daily_story_comment_summary"](self.owner,self.now,self.items),(1,0,1))

    def test_budget_and_owner_guard(self):
        self.reservation="limit_reached"
        with self.assertRaises(self.context["StoryPreparationUnavailable"]):
            self.process()
        self.assertEqual(self.calls,[])
        with patch.dict(os.environ,{"NEONA_STORY_PREPARE_APPROVED_OWNER":"456"}):
            with self.assertRaises(self.context["StoryPreparationUnavailable"]):
                self.process()
        self.assertEqual(self.calls,[])

    def test_unknown_legacy_author_blocks_without_counting_as_send(self):
        self.rows.append({"id":"legacy-unmapped","result":{"outcome":"prepared",
                          "encrypted_draft":{"reply":"old"}}})
        self.assertEqual(self.totals(),(1,0))
        with self.assertRaises(self.context["StoryPreparationUnavailable"]):
            self.process()
        self.assertEqual(self.calls,[])

class SharedLockTests(unittest.TestCase):
    def test_two_independent_contexts_share_same_database_lock(self):
        from uuid import uuid4
        import threading
        source = globals().get("LOCK_SOURCE") or (Path(__file__).parents[1] / "neonia_selected_source.py").read_text()
        rows = {}
        gate = threading.Lock()
        def post(table, payload, **kw):
            with gate:
                if payload["id"] in rows:
                    return []
                rows[payload["id"]] = payload.copy()
                return [payload]
        def update(table, filters, patch):
            with gate:
                row = rows[filters["id"][3:]]
                if row["status"] != filters["status"][3:]:
                    return []
                if "result->>token" in filters and row["result"]["token"] != filters["result->>token"][3:]:
                    return []
                row.update(patch)
                return [row]
        db = types.SimpleNamespace(_sb_post=post,_sb_patch=update)
        def context():
            ctx = {"uuid5":uuid5,"uuid4":uuid4,"NAMESPACE_URL":NAMESPACE_URL,"contextmanager":contextmanager,
                   "storage":db,"TASK_TABLE":"tasks"}
            module_defs(source, {"selected_search_lock"},ctx)
            return ctx
        one, two = context(), context()
        with one["selected_search_lock"](123, scope="stories"):
            with self.assertRaises(RuntimeError):
                with two["selected_search_lock"](123, scope="stories"):
                    self.fail("parallel owner stories lock admitted")
        with two["selected_search_lock"](123, scope="stories"):
            self.assertEqual(len(rows),1)
        self.assertEqual(next(iter(rows.values()))["status"],"Выполнено")

if __name__ == "__main__":
    unittest.main()
