"""Repository transactions use one shared SQLite work unit."""

import tempfile
import unittest

from taskweave.infrastructure.repositories import build_sqlite_repositories
from taskweave.infrastructure.sqlite_storage import SQLiteStorage


class SharedRepositoryTransactionTests(unittest.TestCase):
    def test_cross_repository_writes_share_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = SQLiteStorage(directory)
            repositories = build_sqlite_repositories(storage)
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with storage.transaction():
                    repositories.tasks.create_task("rollback")
                    repositories.plans.create("rollback")
                    raise RuntimeError("rollback")
            self.assertEqual([], repositories.tasks.list_tasks())
            self.assertEqual([], repositories.plans.list())
