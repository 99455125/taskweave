import tempfile
import unittest

from taskweave.infrastructure.repositories import build_sqlite_repositories
from taskweave.infrastructure.sqlite_storage import SQLiteStorage


class CommittedRunChangesTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.repo = build_sqlite_repositories(SQLiteStorage(home.name))
        self.task = self.repo.tasks.create_task('progress')
        step = self.repo.steps.save_step(self.task['task_id'], {'name': 'one', 'step_content': 'async def run(ctx, inputs): pass'})
        self.run = self.repo.runs.create_run(self.task['task_id'], {}, {}, trial_step_id=step['step_id'])

    def test_observer_sees_only_committed_changes_from_the_outer_transaction(self):
        changes = []
        stop = self.repo.tasks.store.run_changes.subscribe(changes.append)
        self.addCleanup(stop)
        run_id = self.run['run_id']
        with self.repo.tasks.store.transaction():
            self.repo.tasks.store.execute("UPDATE task_runs SET status='RUNNING' WHERE run_id=?", (run_id,))
            with self.assertRaises(ValueError):
                with self.repo.tasks.store.transaction():
                    self.repo.runs.event(run_id, 'RolledBack', {})
                    raise ValueError
            self.assertEqual(changes, [])
        self.assertEqual(changes, [frozenset({('run', run_id), ('run_state', run_id)})])
        with self.assertRaises(ValueError):
            with self.repo.tasks.store.transaction():
                self.repo.runs.event(run_id, 'AlsoRolledBack', {})
                raise ValueError
        self.assertEqual(len(changes), 1)
        with self.repo.tasks.store.transaction():
            self.repo.runs.event(run_id, 'Line', {})
            self.repo.runs.event(run_id, 'Line', {})
        self.assertEqual(changes[-1], {('log', run_id)})
        stop()
        self.repo.runs.event(run_id, 'Later', {})
        self.assertEqual(len(changes), 2)

    def test_attention_uses_only_actionable_state_and_clears_after_resolution(self):
        repo = self.repo.runs
        run_id = self.run['run_id']
        self.assertEqual(repo.run_attention([run_id]), [])
        self.repo.tasks.store.execute("UPDATE task_runs SET status='PAUSED' WHERE run_id=?", (run_id,))
        self.assertEqual(repo.run_attention([run_id]), [])
        self.repo.tasks.store.execute("""UPDATE task_runs SET request_json='{"waiting_input":{"scope":"step"}}' WHERE run_id=?""", (run_id,))
        row, = repo.run_attention()
        self.assertEqual((row['id'], row['reason'], row['name']), (run_id, '等待输入', 'progress'))
        self.repo.tasks.store.execute("UPDATE task_runs SET status='CANCELLED' WHERE run_id=?", (run_id,))
        self.assertEqual(repo.run_attention([run_id]), [])
