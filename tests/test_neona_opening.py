import json
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock, patch

import business_tg
import neona_first_message_editor as editor
import neona_opening as opening
from neonia_delegation_policy import PILOT_OWNER


def candidate():
    rules = business_tg.instructions()
    return dict(telegram_id=9, publication_author=9, source_type="telegram_chat",
                commercial_version=rules["version"], kb=rules["kb"], intent="service",
                publication_timestamp=datetime.now(timezone.utc).timestamp(),
                need=rules["routes"]["service"][0], product="Неона", address="Антон",
                observation="Занимаюсь монтажом видео для экспертов", private_note="not for model")


GOOD = ("Антон, здравствуйте! Я Неона из Агентства W. "
        "Из одной записи вебинара можно сделать серию коротких роликов. "
        "Показать, как предложить такую серию автору?")
OLD = ("Антон, здравствуйте! Я Неона из Агентства W. "
       "Пока вы собираете ролик, можно уточнить сроки и формат. "
       "Что ещё вы обычно спрашиваете до начала работы?")


class TestOpening(unittest.TestCase):
    def test_from_evidence_and_wishes(self):
        ask = Mock(return_value=GOOD)
        self.assertEqual(opening.compose(candidate(), PILOT_OWNER, ask, "Коротко"), GOOD)
        ask.assert_called_once()
        data = json.loads(ask.call_args.args[1])
        self.assertEqual(data["фрагмент публикации"],candidate()["observation"])
        self.assertEqual(data["пожелания директора"], "Коротко")
        self.assertNotIn("not for model", ask.call_args.args[1])
        self.assertIn("ТЫ — НЕОНА", ask.call_args.args[0])

    def test_new_angle_does_not_copy_rejected_text(self):
        for command in ["Найди оффер на клиентов", "зацепи внимание", "Напиши заново"]:
            ask = Mock(return_value=GOOD)
            result = opening.compose(candidate(), PILOT_OWNER, ask, "",
                                     original=OLD, previous=OLD, instruction=command)
            self.assertEqual(result, GOOD)
            self.assertNotIn("текст для правки", json.loads(ask.call_args.args[1]))
            self.assertIn("с нуля",ask.call_args.args[0])

    def test_small_edit_preserves_source(self):
        ask = Mock(return_value=GOOD.replace("серия", "подборка"))
        opening.compose(candidate(),PILOT_OWNER,ask,"",original=GOOD,previous=GOOD,
                        instruction="Только замени слово")
        self.assertEqual(json.loads(ask.call_args.args[1])["текст для правки"], GOOD)

    def test_question_count_does_not_change_draft_or_revision(self):
        for count in (0, 3, 20, 21):
            with self.subTest(count=count):
                text = "Здравствуйте! Я Неона. Рада знакомству." + "".join(
                    f" Вариант {n}?" for n in range(count))
                ask = Mock(return_value=text)
                self.assertEqual(opening.compose(candidate(), PILOT_OWNER, ask, ""), text)
                ask.assert_called_once()
                edit = Mock(return_value=text)
                self.assertEqual(editor.revise_draft(OLD, "Просто познакомься", edit), text)
                edit.assert_called_once()

    def test_fail_closed(self):
        for result in ("", "Я Неона. Вот оффер по клиентам", "Я Неона. Лид-магнит", OLD,
                       GOOD + " Второй вопрос?", GOOD + " Подробнее.", "Я Неона. Нашла вам клиентов."):
            with self.assertRaises(ValueError):
                opening.check(result, GOOD)

    def test_first_contact_tone(self):
        for phrase in ("Пока ты работаешь", "В твоих проектах", "Хочешь пример?",
                       "Где прячется второй чек?", "Обсудим допродажи?"):
            with self.subTest(phrase=phrase), self.assertRaises(ValueError):
                opening.check("Антон, здравствуйте! Я Неона. " + phrase)
        self.assertEqual(opening.check(GOOD), GOOD)

    def test_new_client_signal(self):
        ask = Mock(return_value=GOOD)
        opening.compose(candidate(), PILOT_OWNER, ask, "", instruction="Придумай оффер")
        system = ask.call_args.args[0]
        self.assertIn("НОВОГО заказчика", system)
        self.assertIn("Обращайся на «вы»", system)

    def test_guard_before_provider(self):
        ask=Mock()
        for changes in (dict(publication_author=11), dict(publication_timestamp=0),dict(product="X"),
                        dict(kb="missing"), dict(source_type="elsewhere")):
            with self.assertRaises((ValueError, PermissionError)):
                opening.compose({**candidate(),**changes},PILOT_OWNER,ask,"")
        with self.assertRaises(PermissionError):
            opening.compose(candidate(),99,ask,"")
        ask.assert_not_called()

    def test_reuse_ready_editor(self):
        provider = Mock()
        with patch.object(editor,"_get",return_value=dict(state="ready",encrypted={"text":GOOD})), \
                patch.object(editor.storage,"_decrypt_json",side_effect=lambda x:x):
            self.assertEqual(editor.first_business_text(PILOT_OWNER,candidate(),provider),GOOD)
        provider.assert_not_called()

    def test_invalid_result_never_sent_or_saved(self):
        st = Mock()
        st.session_state = {}
        st.form.return_value = unittest.mock.MagicMock()
        st.text_area.side_effect = [OLD, "Новый оффер"]
        st.audio_input.return_value = None
        st.form_submit_button.side_effect = [False, True, False]
        transport, save = Mock(), Mock()
        ask=Mock(return_value=OLD + " Предлагаем оффер.")
        def revise(original, instruction):
            return opening.compose(candidate(),PILOT_OWNER,ask,"",instruction=instruction,
                                   previous=original,original=original)
        with patch.object(editor,"st",st),patch.object(editor,"load_editor",return_value=dict(
                state="ready",revision=1,encrypted={"text":OLD})),patch.object(editor,"claim"), \
                patch.object(editor.storage,"_decrypt_json",side_effect=lambda x:x), \
                patch.object(editor,"save_revision") as store:
            editor.render_editor(PILOT_OWNER,9,{},save,revise,Mock(),transport,Mock(),business=True)
            st.warning.assert_called_once()
            ask.assert_called_once()
            save.assert_not_called()
            store.assert_not_called()
            transport.assert_not_called()
