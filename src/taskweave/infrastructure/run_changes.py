"""Committed changes to execution records in the local application."""

import logging
import threading


class RunChanges:
    def __init__(self):
        self._lock = threading.Lock()
        self._listeners = set()

    def subscribe(self, listener):
        with self._lock:
            self._listeners.add(listener)

        def unsubscribe():
            with self._lock:
                self._listeners.discard(listener)
        return unsubscribe

    def publish(self, changes):
        if not changes:
            return
        with self._lock:
            listeners = tuple(self._listeners)
        for listener in listeners:
            try:
                listener(changes)
            except Exception:
                # The write has committed. A failed observer must not turn it into a failed write.
                logging.getLogger(__name__).exception('执行状态订阅回调失败')


def install_run_change_triggers(db):
    """A connection-local set follows SQLite transactions and nested savepoint rollbacks."""
    db.execute('CREATE TEMP TABLE tw_run_changes(kind TEXT, id TEXT, PRIMARY KEY(kind,id)) WITHOUT ROWID')
    watched = (
        ('task_runs', 'run_id', 'run'),
        ('step_attempts', 'run_id', 'run'),
        ('flow_instances', 'run_id', 'run'),
        ('run_events', 'run_id', 'log'),
        ('result_refs', 'run_id', 'result'),
        ('runtime_lease', 'run_id', 'run'),
        ('sequence_runs', 'sequence_run_id', 'sequence'),
        ('sequence_instances', 'sequence_run_id', 'sequence'),
        ('sequence_commands', 'sequence_run_id', 'sequence'),
    )
    for table, key, kind in watched:
        for operation in ('INSERT', 'UPDATE', 'DELETE'):
            if operation == 'UPDATE' and table == 'runtime_lease':
                continue  # Lease heartbeats have no visible state change.
            row = 'OLD' if operation == 'DELETE' else 'NEW'
            changes = f"INSERT INTO tw_run_changes VALUES ('{kind}', {row}.{key}) ON CONFLICT DO NOTHING;"
            if table == 'task_runs':
                condition = 'NEW.status IS NOT OLD.status' if operation == 'UPDATE' else '1'
                changes += (f" INSERT INTO tw_run_changes SELECT 'run_state', {row}.{key} "
                            f"WHERE {condition} ON CONFLICT DO NOTHING;")
            if table in ('task_runs', 'sequence_runs'):
                states = "('FAILED','INTERRUPTED','PAUSED','BLOCKED','WAITING_INPUT')"
                versions = ('NEW', 'OLD') if operation == 'UPDATE' else (row,)
                attention = ' OR '.join(f'{v}.status IN {states}' for v in versions)
                changes += (f" INSERT INTO tw_run_changes SELECT 'attention', {row}.{key} "
                            f"WHERE {attention} ON CONFLICT DO NOTHING;")
            elif table == 'step_attempts':
                # Resolving one of several attempts can leave the parent run status unchanged.
                versions = ('NEW', 'OLD') if operation == 'UPDATE' else (row,)
                failed = ' OR '.join(f"({v}.valid=1 AND {v}.status IN ('UNKNOWN','FAILED'))" for v in versions)
                changes += (f" INSERT INTO tw_run_changes SELECT 'attention', {row}.{key} "
                            f"WHERE {failed} ON CONFLICT DO NOTHING;")
            db.execute(f'CREATE TEMP TRIGGER tw_{table}_{operation} AFTER {operation} ON main.{table} '
                       f'BEGIN {changes} END')
