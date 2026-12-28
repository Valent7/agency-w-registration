"""Regression checks for general tasks, with no network or Streamlit startup."""
import ast
from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest.mock import Mock


class GeneralProviderFailures(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "stagirite_center.py"
        self.tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {"_process_assignment", "_safe_general_task", "_execute_general_director_task"}
        functions = [n for n in self.tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        self.env = dict(
            Any=object, datetime=datetime, UTC=timezone.utc,
            _detect_intents=lambda _: ["general"], _needs_semantic_director=lambda *_: False,
            _normalize_stagirite_intents=lambda intents, _: intents,
            _meeting_count_from_text=lambda _: 1, _editorial_output_requested=lambda _: False,
            _make_plan=lambda *a, **kw: [], _is_core_mission_question=lambda _: False,
            _agency_current_release_brief=lambda: "", STAGIRITE_CORE="", MISSION_TEST_CORE="",
        )
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), self.env)
        self.failure = 'Ошибка OpenAI: {"error":{"code":"project_spend_limit_exceeded","detail":"PRIVATE"}}'

    def process(self, callback):
        return self.env["_process_assignment"](0, "", "Задание", callback)

    def test_limit_no_approval_no_details_no_retry(self):
        callback = Mock(return_value=self.failure)
        task = self.process(callback)
        callback.assert_called_once()
        self.assertEqual(task["status"], "Ошибка")
        self.assertNotIn("general_answer", task["result"])
        self.assertNotIn("PRIVATE", str(task))
        self.assertIn("лимит расходов", task["result"]["general_error"])

    def test_legacy_task_view_is_safe_without_changing_original(self):
        old = {"task_kind":"general", "status":"Готово к утверждению",
               "result":{"general_answer":self.failure}}
        view = self.env["_safe_general_task"](old)
        self.assertEqual(view["status"], "Ошибка")
        self.assertNotIn("PRIVATE", str(view))
        self.assertEqual(old["result"]["general_answer"], self.failure)
        self.assertEqual(self.env["_safe_general_task"](view), view)
        render = next(n for n in self.tree.body if isinstance(n, ast.FunctionDef)
                      and n.name == "render_stagirite_center")
        self.assertIn("_safe_general_task(item)", ast.unparse(render))

    def test_empty_transport_and_unavailable(self):
        for callback in (None, Mock(return_value=""), Mock(side_effect=RuntimeError()),
                         Mock(return_value="Не удалось связаться с ИИ."),
                         Mock(return_value="Ошибка OpenAI: unavailable")):
            with self.subTest(callback=callback):
                self.assertEqual(self.process(callback)["status"], "Ошибка")

    def test_success_and_other_routes(self):
        task = self.process(Mock(return_value="Задача выполнена."))
        self.assertEqual(task["status"], "Готово к утверждению")
        self.assertEqual(task["result"]["general_answer"], "Задача выполнена.")
        for other in ({"task_kind":"content"}, {"task_kind":"general","result":{"note":"?"}}):
            self.assertIs(self.env["_safe_general_task"](other), other)


if __name__ == "__main__":
    unittest.main()
