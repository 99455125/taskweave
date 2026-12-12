"""Task repository lifecycle rollback checks using the real control database."""

import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from taskweave.infrastructure.repositories import build_sqlite_repositories
from taskweave.infrastructure.sqlite_storage import SQLiteStorage
from taskweave.core.validation import TaskError


STEP = "async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n"


class TaskRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = build_sqlite_repositories(SQLiteStorage(Path(self.temp.name)))
        self.task_id = self.repo.tasks.create_task("source")["task_id"]
        self.repo.steps.save_step(self.task_id, {"step_content": STEP})
        self.repo.steps.save_step(self.task_id, {"step_content": STEP})

    def tearDown(self):
        self.temp.cleanup()

    def test_copy_failure_rolls_back_partial_task_and_keeps_source(self):
        original = self.repo.steps.save_step
        source_task = deepcopy(self.repo.tasks.task(self.task_id))
        source_steps = deepcopy(self.repo.steps.steps(self.task_id))
        calls = 0
        target_id = None

        def fail_second_save(*args, **kwargs):
            nonlocal calls, target_id
            calls += 1
            if calls == 2:
                target_id = args[0]
                self.assertNotEqual(target_id, self.task_id)
                self.assertEqual(
                    {row["task_id"] for row in self.repo.tasks.list_tasks()},
                    {self.task_id, target_id},
                )
                self.assertEqual(len(self.repo.steps.steps(target_id)), 1)
                self.assertEqual(self.repo.tasks.task(self.task_id), source_task)
                self.assertEqual(self.repo.steps.steps(self.task_id), source_steps)
                raise RuntimeError("injected step copy failure")
            return original(*args, **kwargs)

        with patch.object(self.repo.steps, "save_step", side_effect=fail_second_save):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.repo.tasks.copy_task(self.task_id)

        self.assertEqual(calls, 2)
        self.assertIsNotNone(target_id)
        self.assertEqual([self.task_id], [row["task_id"] for row in self.repo.tasks.list_tasks()])
        self.assertEqual([], self.repo.steps.steps(target_id))
        self.assertEqual(self.repo.tasks.task(self.task_id), source_task)
        self.assertEqual(self.repo.steps.steps(self.task_id), source_steps)

    def test_repository_set_exposes_all_domains_on_shared_store(self):
        repositories = self.repo
        self.assertEqual(
            {
                "tasks", "steps", "environments", "runs", "results",
                "step_contexts", "plans", "plan_contexts", "plan_generations", "organization", "sequences", "flow_runs",
            },
            set(vars(repositories)),
        )
        for repository in vars(repositories).values():
            self.assertIs(repository.store, self.repo.tasks.store)

    def test_control_flow_save_is_versioned_and_step_edit_preserves_structure(self):
        steps = self.repo.steps.steps(self.task_id)
        first, second = [step["step_id"] for step in steps]
        flow = {"version": 2, "root": {"id": "root", "kind": "sequence", "children": [
            {"id": first, "kind": "action", "step_id": first},
            {"id": "branch", "kind": "if", "name": "条件分支", "cases": [{"id": "match", "name": "分支 1", "condition": {
                "op": "eq", "left": {"literal": True}, "right": {"literal": True}},
             "body": {"id": "yes", "kind": "sequence", "children": [
                 {"id": second, "kind": "action", "step_id": second}]}}],
             "default": {"id": "fallback", "name": "否则", "body": {"id": "no", "kind": "sequence", "children": []}}},
        ]}}
        expected = self.repo.tasks.definition_hash(self.task_id)
        saved = self.repo.tasks.save_flow(self.task_id, flow, expected)
        self.assertNotIn("flow_validation_state", saved)
        with self.assertRaises(TaskError) as error:
            self.repo.tasks.save_flow(self.task_id, flow, expected)
        self.assertEqual(error.exception.code, "EDIT_CONFLICT")
        old = self.repo.steps.step(first)
        self.repo.steps.save_step(self.task_id, {**old, "name": "edited"}, first, old["content_hash"])
        current = self.repo.tasks.task(self.task_id)
        self.assertEqual(current["graph_json"], saved["graph_json"])

    def test_copy_preserves_control_flow_with_new_action_ids(self):
        tasks = self.repo.tasks
        first, second = [step["step_id"] for step in self.repo.steps.steps(self.task_id)]
        flow = {"version": 2, "root": {"id": "root", "kind": "sequence", "children": [{
            "id": "choose", "kind": "if", "name": "条件分支", "cases": [{"id": "match", "name": "分支 1", "condition": {"op": "eq", "left": {"literal": 1}, "right": {"literal": 1}},
            "body": {"id": "yes", "kind": "sequence", "children": [{"id": first, "kind": "action", "step_id": first}]}}],
            "default": {"id": "fallback", "name": "否则", "body": {"id": "no", "kind": "sequence", "children": [{"id": second, "kind": "action", "step_id": second}]}},
        }]}}
        tasks.save_flow(self.task_id, flow, tasks.definition_hash(self.task_id))
        copied = self.repo.tasks.copy_task(self.task_id)
        copied_flow = tasks.flow(copied["task_id"])
        copied_ids = {step["step_id"] for step in self.repo.steps.steps(copied["task_id"])}
        branch = copied_flow["root"]["children"][0]
        self.assertEqual({branch["cases"][0]["body"]["children"][0]["step_id"], branch["default"]["body"]["children"][0]["step_id"]}, copied_ids)


if __name__ == "__main__":
    unittest.main()
