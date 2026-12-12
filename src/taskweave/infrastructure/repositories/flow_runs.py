"""Durable execution instances and compare-and-set flow transitions."""

import json

from taskweave.core.validation import TaskError, dumps
from taskweave.infrastructure.sqlite_storage import SQLiteStorage, now


class FlowRunRepository:
    def __init__(self, store: SQLiteStorage):
        self.store = store

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        return result

    def cursor(self, run_id):
        row = self.store.query("SELECT flow_cursor_json FROM task_runs WHERE run_id=?", (run_id,), True)
        return json.loads(row["flow_cursor_json"]) if row["flow_cursor_json"] else None

    def instance(self, run_id, execution_path):
        rows = self.store.query(
            "SELECT * FROM flow_instances WHERE run_id=? AND execution_path=?",
            (run_id, execution_path),
        )
        return self._decode(rows[0]) if rows else None

    def instances(self, run_id):
        return [self._decode(row) for row in self.store.query(
            "SELECT * FROM flow_instances WHERE run_id=? ORDER BY instance_no", (run_id,)
        )]

    def commit_transition(self, run_id, expected_cursor, transition):
        """Persist visits and the next cursor in one control-library transaction."""
        with self.store.transaction() as db:
            row = db.execute("SELECT flow_cursor_json FROM task_runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise TaskError("NOT_FOUND")
            actual = json.loads(row[0]) if row[0] else None
            if actual != expected_cursor:
                return False
            stamp = now()
            for visit in transition.get("instances", []):
                path = visit["execution_path"]
                existing = db.execute(
                    "SELECT instance_no FROM flow_instances WHERE run_id=? AND execution_path=?",
                    (run_id, path),
                ).fetchone()
                if existing:
                    db.execute(
                        "UPDATE flow_instances SET status=?,payload_json=?,attempt_id=?,error_code=?,updated_at=? WHERE run_id=? AND execution_path=?",
                        (visit["status"], dumps(visit.get("payload", {})), visit.get("attempt_id"),
                         visit.get("error_code"), stamp, run_id, path),
                    )
                else:
                    db.execute(
                        "INSERT INTO flow_instances(run_id,execution_path,node_id,kind,status,parent_path,payload_json,attempt_id,error_code,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (run_id, path, visit["node_id"], visit["kind"], visit["status"],
                         visit.get("parent_path"), dumps(visit.get("payload", {})),
                         visit.get("attempt_id"), visit.get("error_code"), stamp, stamp),
                    )
            db.execute(
                "UPDATE task_runs SET flow_cursor_json=? WHERE run_id=?",
                (dumps(transition["cursor"]) if transition.get("cursor") is not None else None, run_id),
            )
            return True

    def checkpoint(self, run_id, step_id):
        """Capture the first occurrence of a selectable step in this execution."""
        with self.store.transaction() as db:
            row = db.execute('SELECT request_json,flow_cursor_json FROM task_runs WHERE run_id=?', (run_id,)).fetchone()
            request = json.loads(row['request_json'])
            checkpoints = request.setdefault('flow_checkpoints', {})
            if step_id in checkpoints:
                return
            checkpoints[step_id] = {'order': len(checkpoints), 'cursor': json.loads(row['flow_cursor_json']),
                                    'instances': self.instances(run_id)}
            db.execute('UPDATE task_runs SET request_json=? WHERE run_id=?', (dumps(request), run_id))

    def restart_from(self, run_id, step_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT request_json FROM task_runs WHERE run_id=?', (run_id,)).fetchone()
            request = json.loads(row['request_json'])
            checkpoints = request.get('flow_checkpoints', {})
            checkpoint = checkpoints.get(step_id)
            if checkpoint is None:
                raise TaskError('TARGET_INVALID', '请选择已经执行过的开始步骤，或从头执行')
            kept = {item['attempt_id'] for item in checkpoint['instances'] if item.get('attempt_id')}
            for attempt in db.execute('SELECT attempt_id FROM step_attempts WHERE run_id=? AND valid=1', (run_id,)).fetchall():
                if attempt['attempt_id'] not in kept:
                    db.execute('UPDATE step_attempts SET valid=0 WHERE attempt_id=?', (attempt['attempt_id'],))
            db.execute('DELETE FROM flow_instances WHERE run_id=?', (run_id,))
            for item in checkpoint['instances']:
                db.execute('INSERT INTO flow_instances(run_id,execution_path,node_id,kind,status,parent_path,payload_json,attempt_id,error_code,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (run_id, item['execution_path'], item['node_id'], item['kind'], item['status'], item.get('parent_path'),
                     dumps(item['payload']), item.get('attempt_id'), item.get('error_code'), now(), now()))
            # Later checkpoints refer to results that have just been invalidated.
            request['flow_checkpoints'] = {sid: saved for sid, saved in checkpoints.items()
                                           if saved['order'] < checkpoint['order']}
            request.pop('waiting_input', None)
            request.pop('instance_inputs', None)
            request.pop('provided_task_inputs', None)
            request['step_inputs'] = request.get('initial_step_inputs', {})
            db.execute("UPDATE task_runs SET status='READY',finished_at=NULL,waiting_step_id=NULL,wait_until=NULL,flow_cursor_json=?,request_json=? WHERE run_id=?",
                       (dumps(checkpoint['cursor']), dumps(request), run_id))

    def retry_instance(self, run_id, execution_path):
        """Invalidate attempts of one failed occurrence, preserving other rounds."""
        with self.store.transaction() as db:
            latest = db.execute(
                "SELECT * FROM step_attempts WHERE run_id=? AND execution_path=? AND valid=1 ORDER BY attempt_no DESC LIMIT 1",
                (run_id, execution_path),
            ).fetchone()
            if latest is None or latest["status"] != "FAILED" or latest["effect_state"] not in {"NOT_STARTED", "FAILED"}:
                raise TaskError("EXPLICIT_RETRY_REQUIRED")
            db.execute(
                "UPDATE step_attempts SET valid=0 WHERE run_id=? AND execution_path=?",
                (run_id, execution_path),
            )
            db.execute(
                "UPDATE flow_instances SET status='READY',attempt_id=NULL,error_code=NULL,updated_at=? WHERE run_id=? AND execution_path=?",
                (now(), run_id, execution_path),
            )
