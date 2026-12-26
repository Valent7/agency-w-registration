import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import neona_story_delivery as delivery
import neona_story_drafts as drafts
import neonia_pilot_daily as pilot
import telegram_stories_ui as ui
from telethon.tl.types import InputPeerUser, InputReplyToStory, UpdateShortSentMessage


class StoryDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.story = {"telegram_id": 456, "story_id": 87, "username": "story_author",
                      "expire_date": (self.now + timedelta(hours=1)).isoformat()}

    def test_confirmed_edited_text_and_idempotent_send(self):
        with patch.object(delivery.storage, "_workspace_state", return_value=({"story_rotation_history": []}, "saved")), \
             patch.object(delivery, "_find_telegram_wait"), \
             patch.object(delivery.storage, "_sb_post", side_effect=[[{}], []]), \
             patch.object(delivery.storage, "_encrypt_json", return_value="sealed") as seal, \
             patch.object(delivery.storage, "_sb_patch", return_value=[{}]), \
             patch.object(delivery, "_send", AsyncMock(return_value=100)) as send:
            receipt = asyncio.run(delivery.send_story_reply(1, self.story, "  Исправленный текст  ", "", (1, "key")))
            self.assertEqual(receipt["message_id"], 100)
            seal.assert_called_once_with({"text": "Исправленный текст"})
            with self.assertRaises(RuntimeError):
                asyncio.run(delivery.send_story_reply(1, self.story, "Ещё раз", "", (1, "key")))
            send.assert_awaited_once()

    @patch.object(delivery, "StringSession")
    def test_transport_targets_exact_story(self, _session):
        peer = InputPeerUser(user_id=456, access_hash=100)
        client = AsyncMock(return_value=UpdateShortSentMessage(id=125, pts=1, pts_count=1, date=self.now))
        client.get_input_entity.return_value = peer
        with patch.object(delivery, "TelegramClient", return_value=client), \
             patch("neona_telegram_contact_boundaries.check_telegram_outreach_allowed"):
            self.assertEqual(asyncio.run(delivery._send(1, "", (1, "key"), self.story, "Готовый ответ", 10)), 125)
            request = client.await_args.args[0]
            self.assertIsInstance(request.reply_to, InputReplyToStory)
            self.assertEqual(request.reply_to.story_id, 87)
            self.assertEqual(request.peer.user_id, 456)

    def test_dialog_receipt_starts_after_outgoing_id(self):
        receipt = {"recipient": 456, "story_id": 87, "message_id": 125,
                   "sent_at": self.now.isoformat(), "encrypted_text": "sealed"}
        with patch.object(ui.st, "session_state", {}), patch.object(ui, "persist_workspace_if_changed"), \
             patch.object(delivery.storage, "_decrypt_json", return_value={"text": "Текст"}), \
             patch.object(ui, "initialize_dialog_after_story_reply") as activate:
            ui._register_story_reply_for_neona(1, self.story, receipt=receipt)
            boundary = activate.call_args.kwargs["baseline_incoming_id"]
            self.assertEqual(boundary, 125)
            self.assertEqual([msg for msg in [25, 122, 126] if msg > boundary], [126])

    @patch.object(ui, "StringSession")
    def test_old_text_match_cannot_confirm_current_story(self, _session):
        old = SimpleNamespace(id=20, out=True, message="Совпадает", reply_to=SimpleNamespace(story_id=87),
                              date=self.now-timedelta(days=60))
        old.peer_id = old.reply_to.peer = SimpleNamespace(user_id=456)
        async def history(*args, **kwargs):
            yield old
        client = AsyncMock()
        client.is_user_authorized.return_value = True
        client.iter_messages = history
        client.get_me.return_value = SimpleNamespace(id=1)
        client.get_input_entity.return_value = SimpleNamespace(user_id=456)
        with patch.object(pilot, "_find_telegram_wait"), patch.object(ui, "TelegramClient", return_value=client), \
             patch.object(ui, "_load_session", return_value=""), patch.object(ui, "_api_credentials", return_value=(1, "key")):
            with self.assertRaises(ui.ConfirmationProblem):
                asyncio.run(ui._confirmed_story_reply_cursor(1, 456, 87, "Совпадает", self.now, "story_author"))

    def test_unapproved_or_unfunded_preparation_makes_no_paid_calls(self):
        for stub in (patch.object(drafts.storage, "_workspace_state", return_value=({"story_rotation_history": []}, "saved")),
                     patch.object(drafts.storage, "_sb_get", return_value=[]),
                     patch("stagirite_center.get_all_shown_candidate_ids_for_stagirite", return_value=[])):
            stub.start()
            self.addCleanup(stub.stop)
        with patch.dict(drafts.os.environ, {
            "NEONA_STORY_PREPARE_APPROVED_OWNER": "", "NEONA_OPENAI_API_KEY": "text",
            "NEONA_TRANSCRIPTION_OPENAI_API_KEY": "audio",
        }), patch.object(drafts, "_generate") as generate, patch.object(drafts, "_public_content") as content:
            self.assertEqual(drafts.prepare_selected_replies(1), 0)
            with patch.dict(drafts.os.environ, {"NEONA_STORY_PREPARE_APPROVED_OWNER": "1"}), \
                 patch.object(drafts, "_find_telegram_wait"), \
                 patch.object(delivery, "stored_replies", return_value={}), \
                 patch.object(drafts, "load_story_reply_topics", return_value={"recommendations": [self.story]}), \
                 patch.object(drafts, "load_prepared_replies", return_value={}), \
                 patch.object(drafts, "_reserve", return_value="no_budget"):
                self.assertEqual(drafts.prepare_selected_replies(1), 0)
            content.assert_not_called()
            generate.assert_not_called()

    def test_radar_keeps_search_button_when_storage_is_unavailable(self):
        from streamlit.testing.v1 import AppTest

        app = AppTest.from_string(
            "from telegram_stories_ui import render_telegram_stories_radar\n"
            f"render_telegram_stories_radar({pilot.PILOT_OWNER})"
        )
        with patch.object(pilot, "load_story_reply_topics", side_effect=TimeoutError):
            app.run()
        self.assertFalse(app.exception)
        self.assertEqual([button.label for button in app.button], ["Проверить доступ к модели без генерации", "Найти 5 Stories"])
        self.assertIn("TimeoutError", app.error[0].value)

    def test_manual_radar_displays_persisted_draft_after_next_story_fails(self):
        from streamlit.testing.v1 import AppTest

        owner = pilot.PILOT_OWNER
        first = dict(self.story, caption="Сегодня открыла первый клуб для предпринимателей",
                     story_url="https://t.me/story_author/s/87")
        second = dict(first, telegram_id=457, username="second_author",
                      story_url="https://t.me/second_author/s/87")
        rows = {}

        def read(table, params):
            if table != pilot.TASK_TABLE:
                return []
            matching = list(rows.values())
            if params.get("task_kind", "").startswith("eq."):
                matching = [row for row in matching if row["task_kind"] == params["task_kind"][3:]]
            return matching

        def write(_table, row, **kwargs):
            rows[row["id"]] = row
            return [row]

        app = AppTest.from_string(
            "from telegram_stories_ui import render_telegram_stories_radar\n"
            f"render_telegram_stories_radar({owner})"
        )
        with patch("neonia_selected_source.selected_search_lock", return_value=nullcontext()), \
             patch("stagirite_center.get_all_shown_candidate_ids_for_stagirite", return_value=[]), \
             patch.object(drafts, "account_story", return_value=nullcontext()), \
             patch.dict(drafts.os.environ, {
            "NEONA_STORY_PREPARE_APPROVED_OWNER": str(owner), "NEONA_OPENAI_API_KEY": "text",
            "NEONA_TRANSCRIPTION_OPENAI_API_KEY": "audio",
        }), patch.object(pilot.telegram, "_sb_get", side_effect=read), \
             patch.object(pilot.telegram, "_sb_post", side_effect=write), \
             patch.object(pilot.telegram, "_workspace_state", return_value=({"story_rotation_history": []}, 1)), \
             patch.object(ui, "_persisted_story_cooldown_authors", return_value=set()), \
             patch.object(ui, "fetch_telegram_story_feed", AsyncMock(return_value={
                 "stories": [first, second], "available_people": 2, "skipped_repeats": 0, "checked": 2,
                 "pages": 1, "active_stories": 2, "excluded_authors": 0,
                 "duplicate_stories": 0, "pagination_stalled": False, "next_state": None,
             })) as search, patch.object(ui, "_load_session", return_value=""), \
             patch.object(ui, "_api_credentials", return_value=(1, "token")), \
             patch.object(drafts, "_reserve", return_value="reserved"), \
             patch.object(drafts, "_public_content", AsyncMock(return_value={"partial_audio": False})), \
             patch.object(drafts, "_generate", side_effect=[
                 {"description": "Открытие клуба", "reply": "Поздравляю с открытием клуба!"},
                 TimeoutError(),
             ]), patch.object(drafts.storage, "_encrypt_json", side_effect=lambda value: value), \
             patch.object(drafts.storage, "_decrypt_json", side_effect=lambda value: value), \
             patch.object(delivery, "send_story_reply", AsyncMock()) as send:
            app.run()
            controls = ["Проверить доступ к модели без генерации", "Найти 5 Stories"]
            self.assertEqual([button.label for button in app.button], controls)
            app.button[1].click().run()
            self.assertFalse(app.exception)
            search.assert_awaited_once()
            self.assertEqual(app.text_area[0].value, "Поздравляю с открытием клуба!")
            self.assertEqual([button.label for button in app.button],
                             controls + ["Удалить", "Отправить комментарий"])
            app.run()
            self.assertEqual(app.text_area[0].value, "Поздравляю с открытием клуба!")
            send.assert_not_awaited()

    def test_repeat_search_resumes_cursor_and_removes_sent_work(self):
        owner = pilot.PILOT_OWNER
        sent = self.story
        new = dict(sent, telegram_id=457, story_id=88)
        old_id = drafts._draft_id(owner, sent)
        new_id = drafts._draft_id(owner, new)
        receipt_id = delivery._filters(owner, sent)["id"][3:]
        prepared = {old_id: {"reply": "Отправлено"}, new_id: {"reply": "Готово"}}

        with patch("neonia_selected_source.selected_search_lock", return_value=nullcontext()), \
             patch("stagirite_center.get_all_shown_candidate_ids_for_stagirite", return_value=[]), \
             patch.object(drafts.storage, "_workspace_state", return_value=({}, "")), \
             patch.object(drafts.storage, "_sb_get", return_value=[]), \
             patch.object(drafts, "load_story_reply_topics", return_value={
            "recommendations": [sent], "next_state": "next-page",
            "day": datetime.now(pilot.BERLIN).date().isoformat(),
        }), patch.object(pilot, "search_story_reply_topics", return_value={
            "recommendations": [new], "next_state": None,
        }) as search, patch.object(drafts, "prepare_selected_replies") as prepare, \
             patch.object(delivery, "stored_replies", return_value={receipt_id: {"status": "Выполнено"}}), \
             patch.object(drafts, "load_prepared_replies", return_value=prepared):
            drafts.search_and_prepare_replies(owner)
            search.assert_called_once_with(owner, cursor="next-page", excluded={"456:87"})
            self.assertEqual(prepare.call_args.kwargs["items"], [sent, new])
            self.assertEqual([x["story_id"] for x in drafts.working_story_replies(owner, [sent, new])], [88])

    def test_paid_draft_requires_reservation_and_reads_only_selected_story_once(self):
        for stub in (patch.object(drafts.storage, "_workspace_state", return_value=({"story_rotation_history": []}, "saved")),
                     patch.object(drafts.storage, "_sb_get", return_value=[]),
                     patch("stagirite_center.get_all_shown_candidate_ids_for_stagirite", return_value=[])):
            stub.start()
            self.addCleanup(stub.stop)
        token = drafts._draft_id(1, self.story)
        media = {"partial_audio": False}
        with patch.dict(drafts.os.environ, {
            "NEONA_STORY_PREPARE_APPROVED_OWNER": "1", "NEONA_OPENAI_API_KEY": "text",
            "NEONA_TRANSCRIPTION_OPENAI_API_KEY": "audio",
        }), patch.object(drafts, "_find_telegram_wait"), \
             patch.object(ui, "_load_session", return_value=""), \
             patch.object(delivery, "stored_replies", return_value={}), \
             patch.object(ui, "_api_credentials", return_value=(1, "token")), \
             patch.object(drafts, "load_story_reply_topics", return_value={"recommendations":[self.story]}), \
             patch.object(drafts, "load_prepared_replies", side_effect=[{}, {token: {"reply": "Готово"}}]), \
             patch.object(drafts, "_reserve", return_value="reserved") as reserve, \
             patch.object(drafts, "_public_content", AsyncMock(return_value=media)) as read, \
             patch.object(drafts, "_generate", return_value={"description": "Содержание", "reply": "Готово"}) as generate, \
             patch.object(drafts.storage, "_encrypt_json", return_value="sealed"), \
             patch.object(drafts.storage, "_sb_post", return_value=[{}]):
            self.assertEqual(drafts.prepare_selected_replies(1), 1)
            self.assertEqual(drafts.prepare_selected_replies(1), 0)
            reserve.assert_called_once_with(1, token)
            read.assert_awaited_once()
            self.assertEqual(read.await_args.args[:4], ("", (1, "token"), self.story, "audio"))
            generate.assert_called_once()
            self.assertEqual(generate.call_args.args[:2], (media, "text"))


if __name__ == "__main__":
    unittest.main()


@patch.object(drafts,"_project_paused",lambda owner: False)
def test_budget_block_preserves_pending_stories_without_empty_cards():
    from streamlit.testing.v1 import AppTest

    owner = pilot.PILOT_OWNER
    now = datetime.now(timezone.utc)
    story = {"telegram_id": 456, "story_id": 87, "username": "story_author",
             "name": "Проверка Stories", "caption": "Доступное содержание",
             "expire_date": (now + timedelta(hours=1)).isoformat()}
    app = AppTest.from_string(
        "from telegram_stories_ui import render_telegram_stories_radar\n"
        f"render_telegram_stories_radar({owner})"
    )
    with patch.object(pilot, "load_story_reply_topics", return_value={"recommendations": [story]}), \
         patch.object(drafts, "_story_set", return_value=([story], {})):
        app.run()
        assert [button.label for button in app.button] == ["Проверить доступ к модели без генерации", "Найти 5 Stories"]
        assert not app.text_area and not app.exception

    with patch("neonia_selected_source.selected_search_lock", return_value=nullcontext()), \
         patch.object(drafts, "load_story_reply_topics", return_value={}), \
         patch.object(drafts, "prepare_selected_replies",
                      side_effect=drafts.StoryPreparationUnavailable("Достигнут лимит")) as prepare, \
         patch.object(drafts, "_story_set", return_value=([], {})), \
         patch.object(pilot, "search_story_reply_topics", return_value={
             "recommendations": [story], "next_state": None,
         }) as search:
        with unittest.TestCase().assertRaisesRegex(drafts.StoryPreparationUnavailable, "Достигнут лимит"):
            drafts.search_and_prepare_replies(owner)
        search.assert_called_once_with(owner, cursor=None, excluded=set())
        prepare.assert_called_once()


def test_free_daily_stories_never_calls_preparation_or_reservation():
    owner = pilot.PILOT_OWNER
    story = {"telegram_id": 456, "story_id": 87, "draft": {}}
    with patch("neonia_selected_source.selected_search_lock", return_value=nullcontext()), \
         patch.object(drafts, "load_story_reply_topics", side_effect=[{}, {"recommendations": [story]}]), \
         patch.object(drafts, "present_story_selection", side_effect=[[], [story]]), \
         patch.object(drafts, "_scan_next_stories", return_value={"next_state": "next"}) as scan, \
         patch.object(drafts, "prepare_selected_replies", side_effect=AssertionError("paid preparation")), \
         patch.object(drafts, "_reserve", side_effect=AssertionError("reservation")):
        result = drafts.run_daily_stories(owner)
        assert (result["found"], result["ready"]) == (1, 0)
        scan.assert_called_once_with(owner, [], None)


@patch.object(drafts,"_project_paused",lambda owner: False)
def test_daily_radar_continues_after_empty_filtered_page():
    owner = pilot.PILOT_OWNER
    first = {"recommendations": [], "next_state": "next-page"}
    last = {"recommendations": [], "next_state": None}
    with patch("neonia_selected_source.selected_search_lock", return_value=nullcontext()), \
         patch.object(drafts, "load_story_reply_topics", return_value={}), \
         patch.object(drafts, "working_story_replies", return_value=[]), \
         patch.object(drafts, "prepare_selected_replies"), \
         patch.object(drafts, "_scan_next_stories", side_effect=[first, last]) as scan:
        result = drafts.search_and_prepare_replies(owner)

    assert [call.args[2] for call in scan.call_args_list] == [None, "next-page"]
    assert result == "Доступная лента исчерпана. Готовых комментариев: 0 из 5."


def test_story_radar_separates_first_outreach_from_story_replies():
    owner = pilot.PILOT_OWNER
    items = [{"telegram_id": i, "story_id": 8} for i in range(1, 6)]
    reasons = {}
    with patch.object(drafts.storage, "_workspace_state", return_value=(
        {"sent_log": [2], "blocked_first_messages": [1]}, "version"
    )), patch("stagirite_center.get_all_shown_candidate_ids_for_stagirite", return_value=[3]), \
         patch.object(drafts.storage, "_sb_get", return_value=[{"result": {"recipient": 4}}]):
        eligible = drafts._eligible_story_authors(owner, items, rejections=reasons)

    assert eligible == [items[1], items[2], items[4]]
    assert reasons == {"blocked_author": 1, "recent_story_reply": 1}


def test_manual_story_media_fallback_and_public_boundaries():
    now = datetime.now(timezone.utc)
    def story(key, caption, public=True):
        return SimpleNamespace(id=key, caption=caption, public=public, date=now,
                               expire_date=now + timedelta(hours=1), media=SimpleNamespace(photo=True))
    private, photo, text = story(1,"",False), story(2,""), story(3,"Собрали команду")
    ad = story(4,"Пишите мне в личку!")
    assert ui._public_story_choice([private,ad,photo],123,set(),True) == (photo,True)
    assert ui._public_story_choice([private,ad,photo],123,set(),False) == (None,False)
    assert ui._public_story_choice([photo,text],123,set(),True) == (text,False)
    assert ui._public_story_choice([photo],123,{ui._story_key(123,2)},True) == (None,False)


@patch.object(drafts,"_project_paused",lambda owner: False)
def test_manual_radar_reports_the_actual_rejection_counts():
    batch = {"recommendations": [], "next_state":None, "rejection_reasons":{"blocked_author":1}}
    with patch.object(drafts,"load_story_reply_topics",return_value={}), \
         patch.object(drafts,"working_story_replies",return_value=[]), \
         patch.object(drafts,"prepare_selected_replies"),patch.object(drafts,"_scan_next_stories",return_value=batch):
        assert "исключённые авторы — 1" in drafts._search_and_prepare_replies(pilot.PILOT_OWNER)


def test_recent_legacy_and_exact_replies_and_closed_contacts():
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=31)).isoformat()
    recent = (now - timedelta(days=29)).isoformat()
    items = [{"telegram_id": i, "story_id": 11} for i in range(1,10)]
    state = {"sent_log":[{"kind":"story_reply","telegram_id":4,"story_id":10,"sent_at":recent},
                         {"kind":"first_message","telegram_id":6,"sent_at":recent}],
             "story_rotation_history":[{"action":"dismissed","story_id":11,"telegram_id":7}]}
    def read(table,params):
        if table == "agency_dialog_states":
            return [{"contact_telegram_id":5, "context":{"contact_boundary":"owner_only"}},
                    {"contact_telegram_id":8, "context":{"story_reply_sent_at":recent}}]
        return [{"status":"Выполнено", "result":{"recipient":uid,"story_id":sid,"sent_at":at}}
                for uid,sid,at in [(1,10,old),(2,10,recent),(3,11,old)]]
    with patch.object(drafts.storage,"_workspace_state",return_value=(state,None)), \
         patch.object(drafts.storage,"_sb_get",side_effect=read):
        assert [x["telegram_id"] for x in drafts._eligible_story_authors(22,items)] == [1,6,9]


def test_better_public_signal_outranks_relationship_and_feed_order():
    items = [{"telegram_id":1,"caption":"Привет"},
             {"telegram_id":2,"caption":"Сетевой бизнес"},
             {"telegram_id":3,"caption":"Я предприниматель в сетевом бизнесе","contact":True}]
    ranked = drafts._rank_stories(items, {"summary":"сетевой бизнес"}, [])
    assert [x["telegram_id"] for x in ranked] == [3,2,1]
    assert ranked[-1]["audience_rank"] == 0
    assert all(x["audience_rank"] == 0 for x in drafts._rank_stories(items, None, []))


@patch.object(drafts,"_project_paused",lambda owner: False)
def test_later_page_precedes_paid_analysis():
    pages = [{"next_state":"next","recommendations":[{"telegram_id":1,"story_id":1}]},
             {"next_state":None,"recommendations":[{"telegram_id":2,"story_id":1,"audience_rank":8}]}]
    with patch.object(drafts,"load_story_reply_topics",return_value={}), \
         patch.object(drafts,"working_story_replies",return_value=[]), \
         patch.object(drafts,"prepare_selected_replies") as prepare, \
         patch.object(drafts,"_scan_next_stories",side_effect=pages):
        drafts._search_and_prepare_replies(pilot.PILOT_OWNER)
    prepare.assert_called_once()
    assert prepare.call_args.kwargs["items"][0]["telegram_id"] == 2
