"""Configuration archives preserve definitions and omit execution state."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
import zipfile
from taskweave.infrastructure.sqlite_storage import SQLiteStorage
from taskweave.infrastructure.repositories import build_sqlite_repositories
from taskweave.core.validation import TaskError
from taskweave.infrastructure.locking import InstanceLock
from scripts.export_configuration import export_configuration, digest


class ConfigurationExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / 'source'
        repo = build_sqlite_repositories(SQLiteStorage(self.home))
        self.task_id = repo.tasks.create_task('Portable task')['task_id']
        repo.steps.save_step(self.task_id, {'name': 'Step', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={})\n'})
        repo.environments.save_environment('Portable environment', {'file_root': '/unchanged/path'})
        with closing(sqlite3.connect(self.home / 'taskweave.db')) as db, db:
            db.execute('INSERT INTO task_runs(run_id,task_id,mode,status,definition_hash) VALUES(?,?,?,?,?)',
                       ('run-fixture', self.task_id, 'EXECUTION', 'SUCCEEDED', 'hash-fixture'))
        (self.home / 'workbench.json').write_text('{"executor_max_threads": 3}')
        (self.home / 'logs').mkdir()
        (self.home / 'logs/server.log').write_text('history-fixture')

    def test_archive_preserves_configuration_and_excludes_history(self):
        before = digest(self.home / 'taskweave.db')
        archive, counts = export_configuration(self.home, self.root / 'out')
        self.assertEqual(counts['tasks'], 1)
        self.assertEqual(counts['steps'], 1)
        self.assertEqual(counts['environments'], 1)
        self.assertEqual(digest(self.home / 'taskweave.db'), before)
        with zipfile.ZipFile(archive) as bundle:
            self.assertNotIn('workspace/logs/server.log', bundle.namelist())
            self.assertEqual(json.loads(bundle.read('workspace/workbench.json')), {'executor_max_threads': 3})
            restored = self.root / 'restored.db'
            restored.write_bytes(bundle.read('workspace/taskweave.db'))
        with closing(sqlite3.connect(restored)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM task_runs').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT task_id FROM tasks').fetchone()[0], self.task_id)
            config = json.loads(db.execute('SELECT public_config_json FROM environments').fetchone()[0])
            self.assertEqual(config['file_root'], '/unchanged/path')
        self.assertTrue(archive.with_name(archive.name + '.sha256').is_file())

    def test_active_workspace_is_rejected_without_publishing_archive(self):
        owner = InstanceLock(self.home / 'coordinator.lock')
        try:
            with self.assertRaises(TaskError) as caught:
                export_configuration(self.home, self.root / 'out')
            self.assertEqual(caught.exception.code, 'INSTANCE_RUNNING')
            self.assertFalse((self.root / 'out').exists())
        finally:
            owner.close()

    def test_invalid_settings_do_not_publish_archive(self):
        (self.home / 'workbench.json').write_text('{invalid')
        with self.assertRaises(ValueError):
            export_configuration(self.home, self.root / 'out')
        self.assertEqual(list((self.root / 'out').glob('*.zip')), [])
