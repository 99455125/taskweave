"""Thread and asyncio-task local SQLite transactions for repository operations."""

from contextlib import contextmanager
import asyncio
import itertools
import sqlite3
import threading

from taskweave.infrastructure.run_changes import install_run_change_triggers


def register_query_functions(db):
    db.create_function('taskweave_casefold', 1,
                       lambda value: value.casefold() if value is not None else '', deterministic=True)


class SQLiteUnitOfWork:
    """Bind nested repository work to one connection and one outer transaction."""

    def __init__(self, path, timeout=5, *, run_changes=None):
        self.path = str(path)
        self.timeout = timeout
        self._local = threading.local()
        self._savepoints = itertools.count(1)
        self.run_changes = run_changes
        self._idle_writer = None
        self._writer_lock = threading.Lock()
        self._reuse_writers = False

    def reuse_writers(self):
        # Only the application with an explicit close lifecycle retains a connection.
        self._reuse_writers = True

    def close(self):
        with self._writer_lock:
            self._reuse_writers = False
            if self._idle_writer is not None:
                self._idle_writer.close()
                self._idle_writer = None

    @staticmethod
    def _owner_key():
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        return task

    def _connections(self):
        if not hasattr(self._local, "connections"):
            self._local.connections = {}
        return self._local.connections

    def current_connection(self):
        return self._connections().get(self._owner_key())

    def _open(self):
        with self._writer_lock:
            if self._idle_writer is not None:
                db, self._idle_writer = self._idle_writer, None
                return db
        db = sqlite3.connect(self.path, timeout=self.timeout, check_same_thread=False)
        db.row_factory = sqlite3.Row
        register_query_functions(db)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"PRAGMA busy_timeout={int(self.timeout * 1000)}")
        if self.run_changes is not None:
            install_run_change_triggers(db)
        return db

    @contextmanager
    def transaction(self):
        connections = self._connections()
        key = self._owner_key()
        db = connections.get(key)
        outermost = db is None
        savepoint = None
        changes = frozenset()
        if outermost:
            db = self._open()
            connections[key] = db
            try:
                db.execute("BEGIN IMMEDIATE")
            except BaseException:
                connections.pop(key, None)
                db.close()
                raise
        else:
            savepoint = f"uow_sp_{next(self._savepoints)}"
            db.execute(f'SAVEPOINT "{savepoint}"')

        try:
            yield db
        except BaseException:
            if outermost:
                db.rollback()
            else:
                db.execute(f'ROLLBACK TO SAVEPOINT "{savepoint}"')
                db.execute(f'RELEASE SAVEPOINT "{savepoint}"')
            raise
        else:
            if outermost:
                try:
                    if self.run_changes is not None:
                        changes = frozenset(tuple(row) for row in db.execute('SELECT kind,id FROM temp.tw_run_changes'))
                        if changes:
                            db.execute('DELETE FROM temp.tw_run_changes')
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            else:
                db.execute(f'RELEASE SAVEPOINT "{savepoint}"')
        finally:
            if outermost:
                connections.pop(key, None)
                with self._writer_lock:
                    if self._reuse_writers and self._idle_writer is None and not db.in_transaction:
                        self._idle_writer = db
                    else:
                        db.close()
        if changes:
            self.run_changes.publish(changes)
