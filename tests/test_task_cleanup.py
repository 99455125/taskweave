"""Task cleanup preserves configuration and isolates other tasks."""
import tempfile
import unittest
from pathlib import Path
from time import monotonic, sleep
from taskweave.application.service import Application
from taskweave.core.validation import TaskError
from taskweave.infrastructure.sqlite_storage import uid


class TaskCleanupTests(unittest.TestCase):
    def test_run_data_removed_and_configuration_and_unowned_files_retained(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            tasks = []
            for name in ['清理目标', '保留任务']:
                task = app.repositories.tasks.create_task(name)['task_id']
                step = app.repositories.steps.save_step(task, {'name': '输出', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"ok": True})'})
                app.confirm_step_manual(step['step_id'], step['content_hash'])
                run = app.create_run(task)
                app.coordinator.start(run['run_id'], uid())
                app.coordinator.wait(run['run_id'])
                app.coordinator.control(run['run_id'], uid(), 'abandon')
                tasks.append((task, step, run))
            task, step, run = tasks[0]
            config = app.export_task(task)
            root = app.storage.task_path(task).parent
            for relative in [f"artifacts/{run['run_id']}/output.png", 'backups/unowned.db']:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'test')
            app.authoring.conversations[step['step_id']] = ['old conversation']
            app.coordinator.session_run_id = run['run_id']
            result = app.dispatch('task.clear_runs', {'task_id': task})
            self.assertEqual(result['deleted_runs'], 1)
            self.assertFalse((root / 'artifacts' / run['run_id']).exists())
            self.assertTrue((root / 'backups/unowned.db').exists())
            self.assertEqual(app.export_task(task), config)
            self.assertEqual(app.repositories.steps.steps(task)[0]['validation_state'], 'VALIDATED')
            self.assertNotIn(step['step_id'], app.authoring.conversations)
            for table in ['task_runs', 'step_attempts', 'result_refs']:
                self.assertEqual(app.storage.query(f'SELECT * FROM {table} WHERE task_id=?', (task,)), [])
            self.assertTrue(app.repositories.runs.run_details(tasks[1][2]['run_id'])['results'])
            self.assertEqual(app.clear_task_runs(task)['deleted_runs'], 0)
            fresh = app.create_run(task)
            app.coordinator.start(fresh['run_id'], uid())
            self.assertEqual(app.coordinator.wait(fresh['run_id'])['status'], 'SUCCEEDED')

    def test_busy_run_rejected_before_any_deletion(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('执行中')['task_id']
            step = app.repositories.steps.save_step(task, {'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)'})
            app.confirm_step_manual(step['step_id'], step['content_hash'])
            run = app.create_run(task)
            app.storage.execute("UPDATE task_runs SET status='RUNNING' WHERE run_id=?", (run['run_id'],))
            with self.assertRaises(TaskError) as error:
                app.clear_task_runs(task)
            self.assertEqual(error.exception.code, 'RUN_BUSY')
            self.assertEqual(app.repositories.runs.run(run['run_id'])['status'], 'RUNNING')
            app.storage.execute("UPDATE task_runs SET status='READY' WHERE run_id=?", (run['run_id'],))

    def test_task_and_combinations_clear_only_their_own_runs(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.tasks.create('Shared task')['task_id']
            step = app.steps.save(task, {'name': 'Output', 'step_content':
                'async def run(ctx, inputs):\n    return ctx.result(data={"ok": True})'})
            app.confirm_step_manual(step['step_id'], step['content_hash'])
            node = {'node_id': 'first', 'task_id': task, 'environment_id': None, 'inputs': {}, 'step_inputs': {}}
            target, peer = [app.sequences.save(name, [node], {})['sequence_id']
                            for name in ('Target', 'Peer')]
            combinations = [
                app.sequences.start(target, uid(), {}),
                app.sequences.trial(target, uid(), {}),
                app.sequences.start(peer, uid(), {}),
            ]
            children = []
            for started in combinations:
                deadline = monotonic() + 15
                while True:
                    combo = app.sequences.run_get(started['sequence_run_id'])
                    if combo['status'] == 'SUCCEEDED' or monotonic() >= deadline:
                        break
                    sleep(.02)
                self.assertEqual(combo['status'], 'SUCCEEDED', combo)
                children.append(combo['nodes'][0]['run_id'])
            independent = app.create_run(task)['run_id']
            app.runs.start(independent, uid())
            self.assertEqual(app.runs.wait(independent)['status'], 'SUCCEEDED')
            trial = app.trial_step(step['step_id'], {}, uid())['run_id']
            self.assertEqual(app.runs.wait(trial)['status'], 'SUCCEEDED')

            artifacts = {}
            for run_id in [*children, independent, trial]:
                path = Path(home) / 'tasks' / task / 'artifacts' / run_id / 'sample.txt'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(run_id)
                artifacts[run_id] = path

            # Simulate an active peer child to exercise the cleanup preflight boundary.
            app.storage.execute("UPDATE task_runs SET status='RUNNING' WHERE run_id=?", (children[2],))
            try:
                self.assertEqual(app.dispatch('task.clear_runs', {'task_id': task})['deleted_runs'], 2)
                self.assertEqual(app.runs.stored(children[2])['status'], 'RUNNING')
            finally:
                app.storage.execute("UPDATE task_runs SET status='SUCCEEDED' WHERE run_id=?", (children[2],))
            self.assertFalse(any(artifacts[run_id].exists() for run_id in (independent, trial)))
            self.assertEqual({row['run_id'] for row in app.runs.list(task)}, set(children))
            for child in children:
                self.assertEqual(artifacts[child].read_text(), child)
                self.assertEqual(app.runs.output(child, step['step_id']), {'ok': True})

            independent = app.create_run(task)['run_id']
            app.runs.start(independent, uid())
            self.assertEqual(app.runs.wait(independent)['status'], 'SUCCEEDED')
            self.assertEqual(app.dispatch('sequence.clear_runs', {'sequence_id': target})['deleted_runs'], 2)
            self.assertEqual(app.dispatch('sequence.clear_runs', {'sequence_id': target})['deleted_runs'], 0)
            self.assertFalse(any(artifacts[child].exists() for child in children[:2]))
            self.assertEqual(app.sequences.run_list(target), [])
            self.assertEqual(app.sequences.get(target)['nodes'][0]['task_id'], task)
            self.assertEqual({row['run_id'] for row in app.runs.list(task)}, {independent, children[2]})
            for run_id in (independent, children[2]):
                self.assertEqual(app.runs.output(run_id, step['step_id']), {'ok': True})

    def test_combination_clear_rejects_active_run_before_deleting_its_history(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.tasks.create('Shared task')['task_id']
            step = app.steps.save(task, {'name': 'Output', 'step_content':
                'async def run(ctx, inputs):\n    return ctx.result(data={})'})
            app.confirm_step_manual(step['step_id'], step['content_hash'])
            node = {'node_id': 'first', 'task_id': task, 'environment_id': None, 'inputs': {}, 'step_inputs': {}}
            sequence = app.sequences.save('Target', [node], {})['sequence_id']
            active = app.sequences.prepare_start(sequence, uid(), {})['sequence_run_id']
            history = app.sequences.prepare_start(sequence, uid(), {})['sequence_run_id']
            app.sequences.cancel(history, uid())
            with self.assertRaises(TaskError) as error:
                app.dispatch('sequence.clear_runs', {'sequence_id': sequence})
            self.assertEqual(error.exception.code, 'SEQUENCE_RUN_BUSY')
            self.assertEqual({run['sequence_run_id'] for run in app.sequences.run_list(sequence)}, {active, history})
