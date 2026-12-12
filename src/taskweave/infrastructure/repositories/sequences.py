"""SQLite records for task-sequence definitions and child ownership."""

import json

from taskweave.core.task_sequences import validate_definition
from taskweave.core.sequence_flow import linear_flow, validate_sequence_flow
from taskweave.core.task_flow import FLOW_VERSION, is_linear_flow, validate_flow_label
from taskweave.infrastructure.repositories.sequence_instances import SequenceInstances
from taskweave.core.validation import TaskError, dumps, fingerprint
from taskweave.infrastructure.sqlite_storage import SQLiteStorage, now, uid


def _canvas_label(record, label):
    validate_flow_label(record, label)
    fields = {'name': record['name']}
    if 'description' in record:
        fields['description'] = record['description']
    return fields


def _canvas_node(node):
    """Keep frozen topology and omit conditions, mapping values and loop operands."""
    kind = node['kind']
    projected = {'id': node['id'], 'kind': kind}
    if kind in {'if', 'foreach', 'loop'}:
        projected.update(_canvas_label(node, '控制节点'))
    if kind == 'sequence':
        projected['children'] = [_canvas_node(child) for child in node['children']]
    elif kind == 'if':
        projected['parallel'] = node.get('parallel', False)
        projected['cases'] = [{'id': case['id'], **_canvas_label(case, '分支'), 'body': _canvas_node(case['body'])}
                              for case in node['cases']]
        fallback = node['default']
        projected['default'] = {'id': fallback['id'], **_canvas_label(fallback, '分支'), 'body': _canvas_node(fallback['body'])}
    elif kind in {'foreach', 'loop'}:
        projected['body'] = _canvas_node(node['body'])
    elif kind == 'action':
        projected['step_id'] = node['step_id']
    return projected


class SequenceRepository(SequenceInstances):
    def __init__(self, store: SQLiteStorage):
        self.store = store

    @staticmethod
    def _definition(row):
        return {**row, "input_schema": json.loads(row["input_schema_json"]),
                "nodes": json.loads(row["nodes_json"]),
                "flow": json.loads(row["flow_json"])}

    def save(self, name, nodes, input_schema, description="", sequence_id=None, expected_revision=None, flow=None):
        flow = flow if flow is not None else linear_flow(nodes)
        validate_definition(name, nodes, input_schema, flow)
        stamp = now()
        with self.store.transaction() as db:
            environment_ids = {node['environment_id'] for node in nodes} - {None}
            for environment_id in environment_ids:
                if db.execute("SELECT 1 FROM environments WHERE environment_id=?", (environment_id,)).fetchone() is None:
                    raise TaskError("NOT_FOUND", "所选执行环境已不存在，请重新选择")
            if sequence_id is None:
                sequence_id = uid()
                db.execute("INSERT INTO task_sequences(sequence_id,name,description,input_schema_json,nodes_json,revision,created_at,updated_at,flow_json) VALUES(?,?,?,?,?,?,?,?,?)",
                           (sequence_id, name.strip(), description, dumps(input_schema), dumps(nodes), 1, stamp, stamp, dumps(flow)))
            else:
                row = db.execute("SELECT revision FROM task_sequences WHERE sequence_id=?", (sequence_id,)).fetchone()
                if row is None:
                    raise TaskError("SEQUENCE_NOT_FOUND")
                if expected_revision != row["revision"]:
                    raise TaskError("EDIT_CONFLICT")
                db.execute("UPDATE task_sequences SET name=?,description=?,input_schema_json=?,nodes_json=?,flow_json=?,revision=revision+1,updated_at=? WHERE sequence_id=?",
                           (name.strip(), description, dumps(input_schema), dumps(nodes), dumps(flow), stamp, sequence_id))
        return self.get(sequence_id)

    def get(self, sequence_id):
        row = self.store.query("SELECT * FROM task_sequences WHERE sequence_id=?", (sequence_id,), True)
        if row is None:
            raise TaskError("SEQUENCE_NOT_FOUND")
        definition = self._definition(row)
        validate_sequence_flow(definition["flow"], definition["nodes"])
        return definition

    def list(self):
        return [self._definition(row) for row in self.store.query("SELECT * FROM task_sequences ORDER BY updated_at DESC")]

    def delete_definition(self, sequence_id, expected_revision):
        with self.store.transaction() as db:
            row = db.execute("SELECT revision FROM task_sequences WHERE sequence_id=?", (sequence_id,)).fetchone()
            if row is None:
                raise TaskError("SEQUENCE_NOT_FOUND")
            if row["revision"] != expected_revision:
                raise TaskError("EDIT_CONFLICT")
            db.execute("DELETE FROM task_sequences WHERE sequence_id=?", (sequence_id,))
        return {"deleted": sequence_id}

    @staticmethod
    def _launch_fingerprint(sequence_id, inputs, node_inputs, node_step_inputs, mode, guided, launch_revision):
        arguments = {"sequence_id": sequence_id, "inputs": inputs, "node_inputs": node_inputs or {},
                     "node_step_inputs": node_step_inputs or {}}
        if mode != "EXECUTION":
            arguments["mode"] = mode
        if guided:
            arguments["guided"] = True
        if launch_revision is not None:
            arguments["expected_revision"] = launch_revision
        return fingerprint(arguments)

    def create_run(self, sequence_id, request_id, inputs, task_hashes, environment_hashes, plugin_versions=None,
                   expected_revision=None, node_inputs=None, node_step_inputs=None, *, mode="EXECUTION",
                   guided=False, launch_revision=None):
        previous = self.replay_start(sequence_id, request_id, inputs, node_inputs, node_step_inputs,
                                     mode=mode, guided=guided, launch_revision=launch_revision)
        if previous:
            return previous
        definition = self.get(sequence_id)
        snapshot = {"mode": mode, "name": definition["name"], "revision": definition["revision"],
                    "input_schema": definition["input_schema"], "nodes": definition["nodes"], "flow": definition["flow"],
                    "task_hashes": dict(task_hashes), "environment_hashes": dict(environment_hashes),
                    "plugin_versions": dict(plugin_versions or {}),
                    "node_inputs": node_inputs or {}, "node_step_inputs": node_step_inputs or {}}
        if guided:
            snapshot["guided"] = True
        body_hash = self._launch_fingerprint(sequence_id, inputs, node_inputs, node_step_inputs,
                                             mode, guided, launch_revision)
        stamp = now()
        with self.store.transaction() as db:
            previous = db.execute("SELECT sequence_run_id,request_hash FROM sequence_runs WHERE request_id=?", (request_id,)).fetchone()
            if previous:
                if previous["request_hash"] != body_hash:
                    raise TaskError("COMMAND_CONFLICT")
                return self.get_run(previous["sequence_run_id"])
            current = db.execute("SELECT revision FROM task_sequences WHERE sequence_id=?", (sequence_id,)).fetchone()
            if current is None or (expected_revision is not None and current["revision"] != expected_revision):
                raise TaskError("EDIT_CONFLICT")
            sequence_run_id = uid()
            db.execute("INSERT INTO sequence_runs(sequence_run_id,sequence_id,request_id,request_hash,status,snapshot_json,inputs_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (sequence_run_id, sequence_id, request_id, body_hash, "READY", dumps(snapshot), dumps(inputs), stamp, stamp))
            if is_linear_flow(definition["flow"]):
                def placed(node, path):
                    if node["kind"] == "sequence":
                        for child in node["children"]:
                            yield from placed(child, path + "/" + child["id"].replace("~", "~0").replace("/", "~1"))
                    else:
                        yield node, path
                configured = {node["node_id"]: node for node in definition["nodes"]}
                for leaf, path in placed(definition["flow"]["root"], "/" + definition["flow"]["root"]["id"]):
                    self.ensure_action(sequence_run_id, {"step_id": leaf["step_id"], "execution_path": path}, configured[leaf["step_id"]]["task_id"])
        return self.get_run(sequence_run_id)

    def replay_start(self, sequence_id, request_id, inputs, node_inputs=None, node_step_inputs=None, *,
                     mode="EXECUTION", guided=False, launch_revision=None):
        row = self.store.query("SELECT sequence_run_id,request_hash FROM sequence_runs WHERE request_id=?", (request_id,))
        if not row:
            return None
        if row[0]["request_hash"] != self._launch_fingerprint(sequence_id, inputs, node_inputs, node_step_inputs,
                                                              mode, guided, launch_revision):
            raise TaskError("COMMAND_CONFLICT")
        return self.get_run(row[0]["sequence_run_id"])

    def get_run(self, sequence_run_id):
        row = self.store.query("SELECT * FROM sequence_runs WHERE sequence_run_id=?", (sequence_run_id,), True)
        if row is None:
            raise TaskError("SEQUENCE_RUN_NOT_FOUND")
        return {**row, "snapshot": json.loads(row["snapshot_json"]), "inputs": json.loads(row["inputs_json"]),
                "cleanup": json.loads(row["cleanup_json"] or "[]"),
                "control_command": (self.commands(sequence_run_id, False) or [None])[-1],
                "nodes": [dict(item, position=index) for index, item in enumerate([item for item in self.instances(sequence_run_id) if item['kind'] == 'action'])],
                "flow_instances": self.instances(sequence_run_id), "cursor": self.cursor(sequence_run_id),
                "commands": self.commands(sequence_run_id),
                "current_execution_path": row["current_path"]}

    def run_summaries(self, sequence_id=None, run_ids=None, page=None):
        clauses = []
        args = []
        if sequence_id is not None:
            clauses.append('r.sequence_id=?')
            args.append(sequence_id)
        if run_ids is not None:
            clauses.append('r.sequence_run_id IN (SELECT value FROM json_each(?))')
            args.append(dumps(run_ids))
        order = ' ORDER BY r.created_at DESC'
        if page is not None:
            from taskweave.infrastructure.repositories.execution_page import page_sql
            clauses.append("coalesce(json_extract(r.snapshot_json,'$.mode'),'EXECUTION')='EXECUTION'")
            order = page_sql(page, clauses, args, uid='r.sequence_run_id', stamp='r.created_at',
                             owner="'sequence:' || coalesce(r.sequence_id,'None')",
                             name="json_extract(r.snapshot_json,'$.name')")
        rows = self.store.query("""
            SELECT r.sequence_run_id, r.sequence_id, r.status, r.created_at, r.current_node_id,
                   r.current_path AS current_execution_path, r.stop_intent, r.error_code,
                   json_extract(r.snapshot_json,'$.name') AS name,
                   coalesce(json_extract(r.snapshot_json,'$.mode'),'EXECUTION') AS mode,
                   (SELECT count(*) FROM sequence_instances i WHERE i.sequence_run_id=r.sequence_run_id
                       AND i.kind='action' AND i.status='SUCCEEDED') AS completed_count
            FROM sequence_runs r""" + (' WHERE ' + ' AND '.join(clauses) if clauses else '')
            + order, args)
        for row in rows:
            row['snapshot'] = {'name': row.pop('name'), 'mode': row.pop('mode')}
        return rows

    def run_progress(self, run_id):
        with self.store.read_snapshot() as db:
            row = db.execute("""
                SELECT sequence_run_id, sequence_id, status, created_at, current_node_id,
                       current_path AS current_execution_path, stop_intent, error_code,
                       json_extract(snapshot_json,'$.name') AS name,
                       json_extract(snapshot_json,'$.mode') AS mode,
                       json_extract(snapshot_json,'$.guided') AS guided,
                       json_extract(snapshot_json,'$.flow') AS flow, cursor_json,
                       (SELECT json_group_array(json_object('node_id',json_extract(n.value,'$.node_id'),
                           'task_id',json_extract(n.value,'$.task_id')))
                        FROM json_each(snapshot_json,'$.nodes') n) AS frozen_nodes
                FROM sequence_runs WHERE sequence_run_id=?
                """, (run_id,)).fetchone()
            if row is None:
                raise TaskError('SEQUENCE_RUN_NOT_FOUND')
            instances = db.execute("""
                SELECT i.execution_path,i.node_id,i.kind,i.status,i.task_id,i.run_id,i.error_code,
                       CASE WHEN i.kind='if' THEN i.payload_json -> '$.selected' END AS selected,
                       child.status AS child_status
                FROM sequence_instances i LEFT JOIN task_runs child ON child.run_id=i.run_id
                WHERE i.sequence_run_id=? ORDER BY i.instance_no
                """, (run_id,)).fetchall()
        result = dict(row)
        raw_flow = result.pop('flow')
        flow = json.loads(raw_flow) if raw_flow is not None else {}
        if flow.get('version') != FLOW_VERSION:
            raise TaskError('FLOW_INVALID', '组合执行快照需要离线数据维护')
        result['snapshot'] = {'name': result.pop('name'), 'mode': result.pop('mode'),
                              'flow': {'version': FLOW_VERSION, 'root': _canvas_node(flow['root'])},
                              'nodes': json.loads(result.pop('frozen_nodes'))}

        if result.pop('guided'):
            result['snapshot']['guided'] = True

        def canvas_cursor(cursor):
            return {'frames': [{'path': frame['path'], 'lanes': [canvas_cursor(lane)
                                for lane in frame.get('lanes', [])]}
                               for frame in cursor.get('frames', [])]}

        cursor = result.pop('cursor_json')
        result['flow_cursor_json'] = dumps(canvas_cursor(json.loads(cursor))) if cursor else None
        nodes, visits = [], []
        for instance in instances:
            path, node_id, kind, status, task_id, child, error, selected, child_status = instance
            if kind == 'action':
                if ((status == 'RUNNING' and result['status'] in {'PAUSED', 'CANCELLED'}
                     and child_status in {'PAUSED', 'CANCELLED'})
                        or (status == 'WAITING_CONFIRMATION' and child_status == 'CANCELLED')):
                    status = child_status
                detail = dict(execution_path=path, node_id=node_id, status=status, task_id=task_id,
                              run_id=child, error_code=error, position=len(nodes))
                if result['snapshot'].get('guided') and status == 'RUNNING' and child_status == 'READY':
                    detail['pending_start'] = True
                nodes.append(detail)
            else:
                visits.append(dict(execution_path=path, status=status, error_code=error,
                                   payload={'selected': json.loads(selected)} if selected is not None else {}))
        return dict(result, nodes=nodes, flow_instances=visits,
                    completed_count=sum(node['status'] == 'SUCCEEDED' for node in nodes))

    def handoff_data(self, run_id, path):
        with self.store.read_snapshot() as db:
            row = db.execute("""SELECT r.snapshot_json,i.node_id,i.status,i.run_id,i.error_code,i.payload_json,
                                       i.resolved_inputs_json,i.resolved_step_inputs_json,child.definition_json
                                  FROM sequence_runs r JOIN sequence_instances i USING(sequence_run_id)
                                  LEFT JOIN task_runs child ON child.run_id=i.run_id
                                 WHERE r.sequence_run_id=? AND i.execution_path=? AND i.kind='action'
                                   AND (i.run_id IS NOT NULL OR i.error_code IS NOT NULL)
                                   AND json_extract(r.snapshot_json,'$.guided')=1""", (run_id, path)).fetchone()
            if row is None:
                raise TaskError("SEQUENCE_CHILD_NOT_READY")
            snapshot = json.loads(row["snapshot_json"])
            node = next(node for node in snapshot["nodes"] if node["node_id"] == row["node_id"])
            steps = json.loads(row["definition_json"] or "{}").get("steps", [])
            return {"node": node, "revision": snapshot["revision"], "error_code": row["error_code"],
                    "error": json.loads(row["payload_json"]), "run_id": row["run_id"], "status": row["status"],
                    "inputs": json.loads(row["resolved_inputs_json"] or "{}"),
                    "step_inputs": json.loads(row["resolved_step_inputs_json"] or "{}"),
                    "step_names": {step["step_id"]: step["name"] for step in steps},
                    "manual": snapshot["node_inputs"].get(node["node_id"], {}),
                    "manual_steps": snapshot["node_step_inputs"].get(node["node_id"], {})}

    def run_document(self, run_id, field):
        sql = {'snapshot': 'SELECT snapshot_json AS document FROM sequence_runs WHERE sequence_run_id=?',
               'inputs': 'SELECT inputs_json AS document FROM sequence_runs WHERE sequence_run_id=?'}
        row = self.store.query(sql[field], (run_id,), True)
        return {field: json.loads(row['document'])}

    def list_runs(self, sequence_id=None):
        rows = self.store.query("SELECT sequence_run_id FROM sequence_runs" + (" WHERE sequence_id=?" if sequence_id else "") + " ORDER BY created_at DESC", (sequence_id,) if sequence_id else ())
        return [self.get_run(row["sequence_run_id"]) for row in rows]

    def recoverable_runs(self):
        return self.store.query("SELECT sequence_run_id,status FROM sequence_runs "
                                "WHERE status IN ('READY','RUNNING','DELETING') ORDER BY created_at DESC")

    def set_run_status(self, sequence_run_id, status, current_node_id=None, error_code=None, stop_intent=None, execution_path=None):
        with self.store.transaction() as db:
            row = db.execute("SELECT stop_intent,status FROM sequence_runs WHERE sequence_run_id=?", (sequence_run_id,)).fetchone()
            if row is None:
                raise TaskError("SEQUENCE_RUN_NOT_FOUND")
            if row["status"] == "DELETING" or (row["stop_intent"] and stop_intent is None and status not in {"PAUSED", "CANCELLED"}):
                raise TaskError("SEQUENCE_STOPPED")
            db.execute("UPDATE sequence_runs SET status=?,current_node_id=?,current_path=?,error_code=?,stop_intent=?,updated_at=?,finished_at=? WHERE sequence_run_id=?",
                       (status, current_node_id, execution_path, error_code, stop_intent, now(), now() if status in {"SUCCEEDED", "CANCELLED"} else None, sequence_run_id))

    def resume(self, sequence_run_id, current_node_id=None):
        with self.store.transaction() as db:
            row = db.execute("SELECT status FROM sequence_runs WHERE sequence_run_id=?", (sequence_run_id,)).fetchone()
            if row is None or row["status"] not in {"PAUSED", "BLOCKED"}:
                raise TaskError("SEQUENCE_STATE_INVALID")
            db.execute("UPDATE sequence_runs SET status='RUNNING',current_node_id=?,stop_intent=NULL,error_code=NULL,updated_at=? WHERE sequence_run_id=?",
                       (current_node_id, now(), sequence_run_id))

    def task_is_referenced(self, task_id):
        if self.store.query("SELECT 1 FROM sequence_instances WHERE task_id=? LIMIT 1", (task_id,)):
            return True
        for run in self.list_runs():
            if any(node['task_id'] == task_id for node in run['snapshot']['nodes']):
                return True
        for definition in self.list():
            if any(node["task_id"] == task_id for node in definition["nodes"]):
                return True
        return False

    def begin_cleanup(self, sequence_run_id):
        with self.store.transaction() as db:
            row = db.execute("SELECT status,cleanup_json FROM sequence_runs WHERE sequence_run_id=?", (sequence_run_id,)).fetchone()
            if row is None:
                raise TaskError("SEQUENCE_RUN_NOT_FOUND")
            if row["status"] != "DELETING":
                if row["status"] in {"READY", "RUNNING"}:
                    raise TaskError("SEQUENCE_RUN_BUSY")
                children = [item[0] for item in db.execute(
                    "SELECT run_id FROM sequence_instances WHERE sequence_run_id=? AND run_id IS NOT NULL ORDER BY instance_no DESC",
                    (sequence_run_id,)).fetchall()]
                db.execute("UPDATE sequence_runs SET status='DELETING',cleanup_json=?,updated_at=? WHERE sequence_run_id=?",
                           (dumps(children), now(), sequence_run_id))
        return self.get_run(sequence_run_id)["cleanup"]

    def detach_child_for_cleanup(self, sequence_run_id, run_id):
        with self.store.transaction() as db:
            row = db.execute("SELECT status,cleanup_json FROM sequence_runs WHERE sequence_run_id=?", (sequence_run_id,)).fetchone()
            if row is None or row["status"] != "DELETING" or run_id not in json.loads(row["cleanup_json"] or "[]"):
                raise TaskError("SEQUENCE_CLEANUP_INVALID")
            db.execute("UPDATE sequence_instances SET run_id=NULL WHERE sequence_run_id=? AND run_id=?",
                       (sequence_run_id, run_id))

    def finish_cleanup(self, sequence_run_id):
        with self.store.transaction() as db:
            db.execute("DELETE FROM sequence_runs WHERE sequence_run_id=? AND status='DELETING'", (sequence_run_id,))
