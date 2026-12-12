"""Run queries use existing schema fields and support their real consumer."""

import json
import tempfile
import unittest
from pathlib import Path

from taskweave.infrastructure.repositories import build_sqlite_repositories
from taskweave.infrastructure.sqlite_storage import SQLiteStorage
from taskweave.infrastructure.run_coordinator import Coordinator


STEP = "async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n"


class RunRepositoryTests(unittest.TestCase):
    def test_home_counts_pending_attempts_and_only_returns_three_previews(self):
        from taskweave.application.service import Application
        from taskweave.infrastructure.sqlite_storage import now
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task_id, runs = self._task_with_runs(app.repositories, '核对', 4)
            pending, ordinary, trial, active = [r['run_id'] for r in runs]
            store = app.runs.runs
            step, = app.steps.list(task_id)
            with app.storage.transaction():
                for run_id in (pending, ordinary, trial, active):
                    store.set_run_status(run_id, 'FAILED')
                app.storage.execute("UPDATE task_runs SET mode='TRIAL' WHERE run_id=?", (trial,))
                for i, (run_id, status, effect, valid) in enumerate([
                    (pending, 'UNKNOWN', 'UNKNOWN', 1), (pending, 'FAILED', 'SUCCEEDED', 1),
                    (pending, 'FAILED', 'UNKNOWN', 1), (pending, 'UNKNOWN', 'UNKNOWN', 1),
                    (ordinary, 'FAILED', 'FAILED', 1), (ordinary, 'UNKNOWN', 'UNKNOWN', 0),
                    (trial, 'UNKNOWN', 'UNKNOWN', 1),
                ]):
                    store.create_attempt(str(i), task_id, run_id, step['step_id'], step['content_hash'], now(),
                                         execution_path=f'/path/{i}')
                    app.storage.execute('UPDATE step_attempts SET status=?,effect_state=?,valid=? WHERE attempt_id=?',
                                     (status, effect, valid, str(i)))
            summary = app.runs.home_summary([active])
            self.assertEqual(summary['pending_count'], 4)
            self.assertEqual(len(summary['pending']), 3)
            self.assertEqual({row['run_id'] for row in summary['pending']}, {pending})
            self.assertEqual([row['run_id'] for row in summary['recent']], [ordinary])
            for i, remaining in enumerate((3, 2, 1, 0)):
                app.runs.reconcile(str(i), 'not_completed', {'note': '已核实'}, f'review-{i}')
                self.assertEqual(app.runs.home_summary([])['pending_count'], remaining)
            self.assertEqual(store.run(pending)['status'], 'PAUSED')

    def _task_with_runs(self, repos, name, count):
        task = repos.tasks.create_task(name)
        step = repos.steps.save_step(task["task_id"], {"step_content": STEP})
        repos.steps.confirm_manual(step["step_id"], step["content_hash"])
        runs = [repos.runs.create_run(task["task_id"], {}, {}) for _ in range(count)]
        return task["task_id"], runs

    def test_public_history_queries_validate_projection_filters_and_cursor(self):
        from taskweave.application.service import Application
        from taskweave.core.validation import TaskError
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            for operation in ('run.list', 'sequence.run.list'):
                for params in ({'summaries': 'yes'}, {'run_ids': 'abc'}, {'page': []},
                               {'page': {'limit': True}}, {'page': {'limit': 1, 'statuses': ['NEW']}},
                               {'page': {'limit': 2, 'before': ['']}},
                               {'page': {'limit': 3, 'search': None}}):
                    with self.subTest(operation=operation, params=params), self.assertRaises(TaskError) as error:
                        app.dispatch(operation, params)
                    self.assertEqual(error.exception.code, 'FORM_INVALID')
            for operation, params in [('run.get', {'run_id': 'r', 'projection': []}),
                    ('run.get', {'run_id': 'r', 'projection': 'snapshot', 'attempt_id': 'a'}),
                    ('sequence.run.get', {'sequence_run_id': 's', 'projection': 'results'})]:
                with self.assertRaises(TaskError) as error:
                    app.dispatch(operation, params)
                self.assertEqual(error.exception.code, 'FORM_INVALID')
            task_id, runs = self._task_with_runs(app.repositories, 'Straße', 2)
            filters = {'limit': 1, 'search': 'STRASSE', 'owners': [task_id]}
            with app.storage.transaction():
                first = app.runs.list(page=filters)
            second = app.runs.list(page={**filters, 'before': ['', first[0]['run_id']]})
            self.assertEqual({row['run_id'] for row in first + second}, {row['run_id'] for row in runs})
            waiting = {'id': 'i', 'scope': 'step', 'step_id': 's', 'values': {'private': 'secret'}}
            app.storage.execute('UPDATE task_runs SET request_json=? WHERE run_id=?',
                    (json.dumps({'initial_inputs': 'secret', 'waiting_input': waiting}), runs[0]['run_id']))
            progress = app.runs.get(runs[0]['run_id'], projection='progress')
            self.assertNotIn('secret', json.dumps(progress))
            self.assertEqual(progress['waiting_input_header'], {'id': 'i', 'scope': 'step', 'step_id': 's'})
            self.assertNotIn('step_content', progress['definition_json'])
            self.assertTrue(progress['has_snapshot'])
            self.assertEqual(task_id, json.loads(progress['definition_json'])['steps'][0]['task_id'])
            app.storage.execute('UPDATE task_runs SET definition_json=NULL WHERE run_id=?', (runs[0]['run_id'],))
            outline = app.runs.get(runs[0]['run_id'], projection='progress')
            self.assertFalse(outline['has_snapshot'])
            self.assertNotIn('step_content', outline['definition_json'])

    def test_progress_keeps_the_frozen_steps_after_task_edits(self):
        from taskweave.application.service import Application
        from taskweave.presentation.execution import run_progress
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.tasks.create('快照进度')
            first = app.steps.save(task['task_id'], {'name': '最初步骤', 'step_content': STEP})
            app.steps.confirm_manual(first['step_id'], first['content_hash'])
            run = app.runs.create(task['task_id'])
            app.steps.save(task['task_id'], {'name': '改名后的步骤', 'step_content': STEP},
                           first['step_id'], first['content_hash'])
            app.steps.save(task['task_id'], {'name': '后来新增的步骤', 'step_content': STEP})

            progress = run_progress(app.runs.get(run['run_id'], projection='progress'))
            self.assertEqual(progress.count_label, '已完成 0/1 步')
            self.assertEqual(progress.current_nodes, ('最初步骤',))

    def test_independent_runs_for_task_is_empty_and_scoped_and_clear_consumer_uses_it(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = build_sqlite_repositories(SQLiteStorage(Path(directory)))
            target_id, target_runs = self._task_with_runs(repo, "target", 2)
            other_id, other_runs = self._task_with_runs(repo, "other", 1)

            self.assertEqual(repo.runs.independent_runs_for_task("missing-task"), [])
            target_rows = repo.runs.independent_runs_for_task(target_id)
            self.assertEqual({(row["run_id"], row["status"]) for row in target_rows}, {(run["run_id"], "READY") for run in target_runs})
            self.assertEqual({row["run_id"] for row in repo.runs.independent_runs_for_task(other_id)}, {other_runs[0]["run_id"]})

            stores = repo
            coordinator = Coordinator(
                stores.tasks, stores.steps, stores.environments,
                stores.results, None, None, repo.tasks.store.home, recover=False,
                queries=stores.runs, events=stores.runs, leases=stores.runs, writes=stores.runs,
            )
            result = coordinator.clear_task_runs(target_id)
            self.assertEqual(result["deleted_runs"], 2)
            self.assertEqual(repo.runs.independent_runs_for_task(target_id), [])
            self.assertEqual({row["run_id"] for row in repo.runs.independent_runs_for_task(other_id)}, {other_runs[0]["run_id"]})


if __name__ == "__main__":
    unittest.main()
