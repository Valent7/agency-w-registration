"""Regression tests for Agency W Nov 2026 calendar and VK replies."""
import unittest
from datetime import date, datetime, timezone, timedelta
from unittest.mock import patch
import agency_team_schedule
import theo_consultant as theo

MSK = theo.MSK
UTC = timezone.utc

class TeamScheduleTests(unittest.TestCase):
    def test_new_class_blocks_only_on_monday_wednesday_friday(self):
        for weekday, expected in [
            (date(2026, 11, 12), False),
            (date(2026, 11, 13), True),
            (date(2026, 11, 16), True),
            (date(2026, 11, 17), False),
            (date(2026, 11, 18), True),
        ]:
            with self.subTest(day=weekday):
                blocks = agency_team_schedule.effective_blocks([], weekday)
                self.assertEqual(any(b.get("_agency_team_schedule") for b in blocks), expected)

    def test_legacy_group_meetings_retired_but_private_blocks_kept(self):
        old = {"weekday": 3, "title": "Командная встреча",
               "start_time": "20:00:00", "end_time": "21:00:00", "active": True}
        personal = {"weekday": 3, "title": "Личная встреча",
                    "start_time": "20:00:00", "end_time": "21:00:00", "active": True}
        result = agency_team_schedule.effective_blocks([old, personal], date(2026, 11, 12))
        self.assertNotIn(old, result)
        self.assertIn(personal, result)
        self.assertEqual(len(result), 1)
        past = agency_team_schedule.effective_blocks([old], date(2026, 11, 11))
        self.assertIn(old, past)

    def test_avoid_duplicate_new_class_block(self):
        b = {"weekday": 4, "title": agency_team_schedule.TITLE,
             "start_time": "19:00:00", "end_time": "19:30:00", "active": True}
        self.assertEqual(len(agency_team_schedule.effective_blocks([b], date(2026, 11, 13))), 1)

class VKMeetingRepliesTests(unittest.TestCase):
    def setUp(self):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = cls(2026, 12, 14, 8, tzinfo=UTC)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
        clock = patch.object(theo, "datetime", Clock)
        clock.start()
        self.addCleanup(clock.stop)

    def context(self):
        return {
            "requested_date": "2026-12-15",
            "requested_time": "19:00",
            "contact_timezone": "Europe/Moscow",
            "meeting_format": "WhatsApp",
            "offered_slots": [
                datetime(2026, 12, 15, hour, 0, tzinfo=MSK).astimezone(UTC).isoformat()
                for hour in (14, 15, 16)
            ],
        }

    def answer(self, text, state="awaiting_slot_choice", context=None):
        return theo._schedule_reply(
            owner_id=1,
            owner_name="Валентина",
            vk_user_id=42,
            visitor_first_name="Татьяна",
            incoming_text=text,
            meeting_state=state,
            meeting_context=self.context() if context is None else context,
            first_contact=False,
        )

    def test_new_1800_beats_old_numbered_options(self):
        with patch.object(theo, "_slot_availability", return_value="free"):
            reply, state, context, booking = self.answer(
                "Ни один мне не подходит, но могу перенести на 18:00 МСК")
        self.assertEqual(state, "awaiting_confirmation")
        self.assertIn("18:00", reply)
        self.assertEqual(datetime.fromisoformat(context["proposed_start_at"]).astimezone(MSK).hour, 18)
        self.assertNotIn("offered_slots", context)
        self.assertIsNone(booking)

    def test_time_change_in_confirmation_stage(self):
        context = self.context()
        context["proposed_start_at"] = datetime(2026, 12, 15, 19, 0, tzinfo=MSK).astimezone(UTC).isoformat()
        with patch.object(theo, "_slot_availability", return_value="free"):
            reply, state, ctx, booking = self.answer(
                "Лучше в 18:00 МСК, WhatsApp", "awaiting_confirmation", context)
        self.assertIn("18:00", reply)
        self.assertEqual(state, "awaiting_confirmation")
        self.assertIsNone(booking)
        self.assertEqual(datetime.fromisoformat(ctx["proposed_start_at"]).astimezone(MSK).hour, 18)


    def test_busy_requested_evening_does_not_jump_to_next_morning(self):
        near = [datetime(2026, 12, 15, hour, 30, tzinfo=MSK).astimezone(UTC)
                for hour in (17, 18)]
        with patch.object(theo, "_slot_availability", return_value="busy_meeting"), \
             patch.object(theo, "_near_requested_slots", return_value=near) as find:
            reply, stage, context, booking = self.answer(
                "Нет, хочу 15.12.2026 в 18:00 МСК, WhatsApp")
        self.assertEqual(stage, "awaiting_slot_choice")
        self.assertIn("18:00", reply)
        self.assertIn("15.12.2026", reply)
        self.assertNotIn("16.12.2026", reply)
        self.assertNotIn("10:00", reply)
        self.assertIsNone(booking)
        self.assertTrue(find.call_args.kwargs.get("same_day_only"))

    def test_busy_requested_evening_with_no_nearby_options_asks_before_changing_date(self):
        with patch.object(theo, "_slot_availability", return_value="busy_block"), \
             patch.object(theo, "_near_requested_slots", return_value=[]):
            reply, stage, context, booking = self.answer(
                "Нет, мне подходит только 15.12.2026 в 18:00 МСК, WhatsApp")
        self.assertIn("18:00", reply)
        self.assertIn("другую дату", reply)
        self.assertNotIn("10:00", reply)
        self.assertNotIn("16.12.2026", reply)
        self.assertEqual(stage, "collecting_meeting_details")
        self.assertIsNone(booking)

    def test_calendar_error_never_claims_time_busy_or_offers_morning(self):
        with patch.object(theo, "_slot_availability", return_value="unavailable"), \
             patch.object(theo, "_near_requested_slots") as find:
            reply, stage, context, booking = self.answer(
                "Мне удобно 15.12.2026 в 18:00 МСК, WhatsApp")
        self.assertIn("не удалось проверить календарь", reply)
        self.assertNotIn("Это время занято.", reply)
        self.assertIn("не буду утверждать", reply)
        self.assertNotIn("10:00", reply)
        self.assertEqual(stage, "collecting_meeting_details")
        self.assertIsNone(booking)
        find.assert_not_called()

    def test_half_hour_gap_before_1900_block_is_respected(self):
        # At 18:00–18:30 the person has a full 30 min before the 19:00 meeting.
        at_18 = datetime(2026, 12, 15, 18, 0, tzinfo=MSK).astimezone(UTC)
        at_1830 = at_18 + timedelta(minutes=30)
        at_19 = at_18 + timedelta(minutes=60)
        blocks = [{
            "weekday": 1, "active": True, "title": "Личная встреча",
            "start_time": "19:00:00", "end_time": "20:00:00",
        }]
        with patch.object(theo, "_list_meetings", return_value=[]), \
             patch.object(theo, "_recurring_blocks", return_value=blocks):
            self.assertEqual(theo._slot_availability(
                1, at_18, at_1830), "free")
            self.assertEqual(theo._slot_availability(
                1, at_1830, at_19), "busy_block")

    def test_half_hour_gap_before_1900_meeting_is_respected(self):
        # The confirmed 19:00–20:00 meeting must remain booked, without
        # unnecessarily blocking a 30-min meeting ending at 18:30.
        at_18 = datetime(2026, 12, 15, 18, 0, tzinfo=MSK).astimezone(UTC)
        at_1830 = at_18 + timedelta(minutes=30)
        at_19 = at_18 + timedelta(minutes=60)
        confirmed = {"start_at": at_19, "end_at": at_19 + timedelta(hours=1)}
        def matches(owner_id, expanded_start, expanded_end):
            return [confirmed] if (
                expanded_start < confirmed["end_at"]
                and expanded_end > confirmed["start_at"]
            ) else []
        with patch.object(theo, "_list_meetings", side_effect=matches), \
             patch.object(theo, "_recurring_blocks", return_value=[]):
            self.assertEqual(theo._slot_availability(
                1, at_18, at_1830), "free")
            self.assertEqual(theo._slot_availability(
                1, at_1830, at_19), "busy_meeting")

    def test_theo_and_neona_share_same_gap_rule(self):
        import neona_dialog_policy as neona
        self.assertEqual(agency_team_schedule.MEETING_BUFFER_MINUTES, 30)
        self.assertEqual(theo.BUFFER_MINUTES, 30)
        self.assertEqual(neona.BUFFER_MINUTES, 30)
        at_18 = datetime(2026, 12, 15, 18, 0, tzinfo=MSK).astimezone(UTC)
        at_1830 = at_18 + timedelta(minutes=30)
        at_19 = at_18 + timedelta(minutes=60)
        confirmed = {"start_at": at_19, "end_at": at_19 + timedelta(hours=1)}
        def matching(config, owner_id, expanded_start, expanded_end):
            return [confirmed] if (
                expanded_start < confirmed["end_at"]
                and expanded_end > confirmed["start_at"]
            ) else []
        from types import SimpleNamespace
        fake_json = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: [],
        })()
        cfg = SimpleNamespace(supabase_url="https://example.invalid")
        with patch.object(neona, "datetime", theo.datetime), patch.object(neona.core, "_list_meetings", side_effect=matching), \
             patch.object(neona.core, "_headers", return_value={}), \
             patch.object(neona.requests, "get", return_value=fake_json):
            self.assertTrue(neona._slot_free_with_buffer(
                cfg, 1, at_18, at_1830))
            self.assertFalse(neona._slot_free_with_buffer(
                cfg, 1, at_1830, at_19))

    def test_calendar_network_error_is_not_booking(self):
        start = datetime(2026, 12, 15, 18, 0, tzinfo=MSK).astimezone(UTC)
        with patch.object(theo, "_list_meetings", side_effect=TimeoutError("timeout")):
            self.assertEqual(
                theo._slot_availability(1, start, start + timedelta(minutes=30)),
                "unavailable"
            )

    def test_missing_day_asks_once_for_day(self):
        context = {"contact_timezone": "Europe/Moscow",
                   "meeting_format": "WhatsApp", "offered_slots": self.context()["offered_slots"]}
        reply, state, ctx, booking = self.answer("18:00 МСК", context=context)
        self.assertEqual(state, "collecting_meeting_details")
        self.assertIn("день", reply.lower())
        self.assertNotIn("номер", reply.lower())
        self.assertIsNone(booking)

    def test_declined_offers_generate_new_choices(self):
        other = [datetime(2026, 12, 16, hour, 0, tzinfo=MSK).astimezone(UTC)
                 for hour in (12, 13, 14)]
        with patch.object(theo, "_find_three_slots", return_value=other):
            reply, state, ctx, booking = self.answer("Ни один не подходит")
        self.assertEqual(state, "awaiting_slot_choice")
        self.assertIn("другие варианты", reply.lower())
        self.assertIn("16.12.2026", reply)
        self.assertIsNone(booking)

if __name__ == "__main__":
    unittest.main()
