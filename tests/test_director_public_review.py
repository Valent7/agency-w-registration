"""Public scan, offline fixtures. No API credentials, network or sends."""
import asyncio
from collections import Counter
from datetime import datetime, timezone, timedelta
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo
from test_catalog_wait import extract
from business_tg import instructions
from neonia_intent import review_author


class PublicReview(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.group = dict(chat_id=8, public_username='example',title='МЛМ',topic='МЛМ')
        self.env = dict(datetime=datetime, timezone=timezone, UTC=timezone.utc, BERLIN=ZoneInfo("Europe/Berlin"),
                        MAX_GROUP_ACTIVITY_AGE=timedelta(hours=48), timedelta=timedelta, re=re)
        extract("neonia_selected_source.py", {"_normalized", "_next_public_groups"}, self.env)
        extract("neonia_chat_daily_worker.py", {"_read_active_group_authors"}, self.env)

    def evaluate(self, texts, repeated=(), age=0, review=True):
        client = AsyncMock()
        client.is_user_authorized.return_value = True
        client.get_me.return_value = SimpleNamespace(id=1)
        client.get_entity.return_value = SimpleNamespace(id=8, username='example', megagroup=True)
        async def messages(*args, **kwargs):
            for i, t in enumerate(texts):
                sender = SimpleNamespace(first_name='Анна', username='anna_test')
                yield SimpleNamespace(message=t, id=100-i, date=self.now-timedelta(seconds=age),
                                      sender_id=2, get_sender=AsyncMock(return_value=sender))
        client.iter_messages = Mock(side_effect=messages)
        self.env.update(TelegramClient=Mock(return_value=client),StringSession=str)
        authors, _ = asyncio.run(self.env["_read_active_group_authors"](
            "test", 0, "test", self.group,set(), message_limit=180,public_only=True,review_public=review))
        client.disconnect.assert_awaited_once()
        client.iter_messages.assert_called_once()
        if not authors:
            return None,"absent"
        norm = self.env["_normalized"]
        counts = Counter(norm(t) for t in texts)
        counts.update([norm(t) for t in repeated]*4)
        return review_author(authors[0],self.group,instructions(),counts,norm)

    def test_follow_link_beyond_four_replies(self):
        texts = ["Спасибо!", "Да", "Добрый день!", "🙏", "Я развиваю команду в МЛМ"]
        self.assertIsNone(self.evaluate(texts, review=False)[0])
        card, kind = self.evaluate(texts, ["спасибо", "да", "🙏"])
        self.assertEqual(kind,"team")
        self.assertEqual(card["business_evidence"], ["https://t.me/example/96"])
        self.assertEqual(card["observation"], texts[-1])
        self.assertEqual(card["professional_messages"][0]["url"],card["business_evidence"][0])
        self.assertIn(texts[-1],card["neona_draft"])
        self.assertEqual(len(card["professional_messages"]),4)
        self.assertEqual(len(card["group_messages"]),4)

    def test_deny_repeated_pitch(self):
        ad="Запускаю курс по маркетингу"
        self.assertEqual(self.evaluate(["Спасибо",ad],[ad])[1],"duplicate_spam")
        self.assertEqual(self.evaluate(["Спасибо t.me/sales",ad],["Спасибо t.me/sales"])[1],"duplicate_spam")

    def test_freshness_and_negative_evidence(self):
        pitch = "Ищу партнёров для развития моей команды"
        self.assertEqual(self.evaluate([pitch])[1],"team")
        self.assertIsNone(self.evaluate([pitch],age=172801)[0])
        for unsafe in ["Я программист", "Гарантирую доход", "Ищу в команду менеджера"]:
            self.assertIsNone(self.evaluate([pitch,"Да","Нет","Ок",unsafe])[0])
        for text in ["Не развиваю команду в МЛМ", "Передаю объявление. "+pitch,
                     "Я развиваю команду в МЛМ?", "Спасибо", "Я развиваю команду по футболу"]:
            self.assertIsNone(self.evaluate([text])[0])

    def test_primary_before_unproven_secondary_without_losing_productive_group(self):
        pool = [dict(chat_id=3), self.group, dict(chat_id=5)]
        ranked = self.env["_next_public_groups"](pool,{"5":{"found":1}},self.now,None)
        self.assertEqual([x["chat_id"] for x in ranked],[5,8])
        self.assertEqual(len(pool),3)
