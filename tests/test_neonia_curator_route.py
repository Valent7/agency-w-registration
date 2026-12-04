import unittest

from marketing_audience_chat import _project_portrait_state, approve_marketing_draft
from neonia_selected_source import _approved_activities, _attributed_activity


class CuratorRouteTests(unittest.TestCase):
    def test_project_portrait_reopens_and_keeps_interview_history(self):
        initial = {
            "audience_chat_v2": {
                "answers": ["Сохранённый ответ"],
                "approved_history": [{"version": 81, "summary": "Архив"}],
                "approved": {"version": 85, "summary": "Сетевой бизнес"},
            },
        }
        portrait = _project_portrait_state(initial)
        updated = approve_marketing_draft({**portrait, "summary": "Сетевой маркетинг"}, 85)
        reopened = _project_portrait_state({**initial, "neonia_project_portrait": updated})
        self.assertEqual(reopened["approved"]["version"], 86)
        self.assertEqual([x["version"] for x in reopened["approved_history"]], [81, 85])
        self.assertEqual(initial["audience_chat_v2"]["answers"], ["Сохранённый ответ"])

    def test_author_can_describe_work_without_pronouns_or_exact_phrase(self):
        activities = _approved_activities({"summary": "Наставники и обучение команды"})
        match = _attributed_activity(activities, "Куратор по обучению новых партнёров.")
        self.assertEqual(match[0][0], "Набор и обучение команды")
        self.assertIsNone(_attributed_activity(activities, "Кто знаком с наставником?"))
        self.assertIsNone(_attributed_activity(activities, "Пример: наставник обучает новичков."))
        self.assertIsNone(_attributed_activity(activities, "Владелец интернет-магазина."))


if __name__ == "__main__":
    unittest.main()
