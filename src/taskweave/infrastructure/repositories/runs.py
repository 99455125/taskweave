"""SQLite persistence for run creation and run-facing read models."""

import json
from taskweave.core.validation import TaskError, fingerprint, dumps, validate
from taskweave.infrastructure.privacy import redact
from taskweave.infrastructure.sqlite_storage import SQLiteStorage, uid, now


UNRESOLVED_ATTEMPT = """a.valid=1 AND
    (a.status='UNKNOWN' OR (a.status='FAILED' AND a.effect_state IN ('UNKNOWN','SUCCEEDED')))"""

SEQUENCE_CLEANUP_OWNERS = """
    SELECT parent.sequence_run_id, child.value AS run_id
    FROM sequence_runs parent, json_each(parent.cleanup_json) child
    WHERE parent.status='DELETING'
"""


class RunRepository:
    def __init__(self, store: SQLiteStorage, tasks, steps, environments, results):
        self.store = store
        self.tasks = tasks
        self.step_repository = steps
        self.environments = environments
        self.results = results

    @property
    def home(self):
        return self.store.home


    def task_path(self, task_id):
        return self.store.task_path(task_id)

    def transaction(self):
        return self.store.transaction()

    def delete_result(self, result_id):
        return self.results.delete_result(result_id)

    def delete_task(self, task_id):
        return self.tasks.delete_task(task_id)

    def task(self, task_id):
        return self.tasks.task(task_id)

    def step(self, step_id):
        return self.step_repository.step(step_id)

    def steps(self, task_id):
        return self.step_repository.steps(task_id)

    def environment(self, environment_id):
        return self.environments.environment(environment_id)

    def definition_hash(self, task_id):
        return self.tasks.definition_hash(task_id)

    def run(self, run_id):
        return self.store.query("SELECT * FROM task_runs WHERE run_id=?", (run_id,), True)

    def run_exists(self, run_id):
        return bool(self.store.query("SELECT 1 FROM task_runs WHERE run_id=?", (run_id,)))

    def command_receipt(self, command_id, run_id, body, operation):
        """Atomically apply a runtime command and persist its idempotency receipt."""
        body_hash = fingerprint(body)
        with self.transaction() as db:
            existing = db.execute(
                "SELECT * FROM command_receipts WHERE command_id=?", (command_id,)
            ).fetchone()
            if existing:
                if existing["body_hash"] != body_hash or existing["run_id"] != run_id:
                    raise TaskError("COMMAND_CONFLICT")
                return json.loads(existing["response_json"] or "{}")
            response = operation()
            db.execute(
                "INSERT INTO command_receipts VALUES(?,?,?,?,?,?)",
                (command_id, run_id, body_hash, "DONE", dumps(response), now()),
            )
            return response

    def has_command_receipt(self, command_id):
        return bool(self.query("SELECT 1 FROM command_receipts WHERE command_id=?", (command_id,)))

    def has_unresolved_attempts(self, run_id):
        return bool(self.query(
            f"SELECT 1 FROM step_attempts a WHERE a.run_id=? AND {UNRESOLVED_ATTEMPT} LIMIT 1",
            (run_id,),
        ))

    def has_successful_attempt(self, run_id, step_id):
        return bool(self.query(
            "SELECT 1 FROM step_attempts WHERE run_id=? AND step_id=? AND valid=1 AND status='SUCCEEDED'",
            (run_id, step_id),
        ))

    def latest_attempt(self, run_id, step_id):
        rows = self.query(
            "SELECT * FROM step_attempts WHERE run_id=? AND step_id=? AND valid=1 "
            "ORDER BY attempt_no DESC LIMIT 1",
            (run_id, step_id),
        )
        return rows[0] if rows else None

    def latest_trial_attempt_status(self, step_id, content_hash):
        rows = self.query(
            "SELECT a.status FROM step_attempts a JOIN task_runs r USING(run_id) "
            "WHERE a.step_id=? AND a.content_hash=? AND a.valid=1 AND r.mode='TRIAL' "
            "ORDER BY a.started_at DESC, a.rowid DESC LIMIT 1",
            (step_id, content_hash),
        )
        return rows[0]['status'] if rows else None

    def latest_attempt_for_instance(self, run_id, execution_path):
        rows = self.query(
            "SELECT * FROM step_attempts WHERE run_id=? AND execution_path=? AND valid=1 "
            "ORDER BY attempt_no DESC LIMIT 1",
            (run_id, execution_path),
        )
        return rows[0] if rows else None

    def latest_successful_attempt(self, run_id):
        rows = self.query(
            "SELECT * FROM step_attempts WHERE run_id=? AND valid=1 AND status='SUCCEEDED' "
            "ORDER BY attempt_no DESC LIMIT 1", (run_id,),
        )
        return rows[0] if rows else None

    def attempt_count(self, run_id):
        return self.query("SELECT COUNT(*) AS total FROM step_attempts WHERE run_id=?", (run_id,), True)["total"]

    def attempts_with_status(self, run_id, status):
        return self.query(
            "SELECT * FROM step_attempts WHERE run_id=? AND status=? ORDER BY attempt_no",
            (run_id, status),
        )

    def attempt(self, attempt_id):
        return self.query("SELECT * FROM step_attempts WHERE attempt_id=?", (attempt_id,), True)

    def attempt_run_id(self, attempt_id):
        return self.query("SELECT run_id FROM step_attempts WHERE attempt_id=?", (attempt_id,), True)["run_id"]

    def runtime_lease(self, run_id):
        rows = self.query("SELECT * FROM runtime_lease WHERE run_id=?", (run_id,))
        return rows[0] if rows else None

    def lease_for_slot(self, slot):
        rows = self.query("SELECT * FROM runtime_lease WHERE slot=?", (slot,))
        return rows[0] if rows else None

    def start_run(self, run_id, command, slot, owner_id, stamp, retry_step_ids=None):
        """Claim the slot and transition the run in the command's transaction."""
        run = self.run(run_id)
        with self.transaction() as db:
            if retry_step_ids:
                marks = ",".join("?" for _ in retry_step_ids)
                db.execute(
                    f"UPDATE step_attempts SET valid=0 WHERE run_id=? AND step_id IN ({marks})",
                    (run_id, *retry_step_ids),
                )
            lease = db.execute("SELECT * FROM runtime_lease WHERE slot=?", (slot,)).fetchone()
            if lease and lease["run_id"] != run_id:
                return False
            db.execute(
                "INSERT INTO runtime_lease VALUES(?,?,?,?) "
                "ON CONFLICT(slot) DO UPDATE SET run_id=excluded.run_id,"
                "owner_id=excluded.owner_id,heartbeat_at=excluded.heartbeat_at",
                (slot, run_id, owner_id, stamp),
            )
            request = {**json.loads(run["request_json"]), "last_command": command}
            db.execute(
                "UPDATE task_runs SET status='RUNNING',started_at=COALESCE(started_at,?),request_json=? WHERE run_id=?",
                (stamp, dumps(request), run_id),
            )
            return True

    def finish_run(self, run_id, status, finished_at, terminal):
        with self.transaction() as db:
            db.execute(
                "UPDATE task_runs SET status=?,finished_at=? WHERE run_id=?",
                (status, finished_at if terminal else None, run_id),
            )
            if terminal:
                db.execute(
                    "UPDATE task_runs SET waiting_step_id=NULL,wait_until=NULL WHERE run_id=?",
                    (run_id,),
                )
                db.execute("DELETE FROM runtime_lease WHERE run_id=?", (run_id,))

    def cancel_run(self, run_id, finished_at, succeeded):
        with self.transaction() as db:
            if not succeeded:
                db.execute(
                    "UPDATE task_runs SET status='CANCELLED',finished_at=? WHERE run_id=?",
                    (finished_at, run_id),
                )
            db.execute("DELETE FROM runtime_lease WHERE run_id=?", (run_id,))

    def set_run_status(self, run_id, status):
        return self.store.execute("UPDATE task_runs SET status=? WHERE run_id=?", (status, run_id))

    def run_has_succeeded_attempts(self, run_id, step_ids):
        return {step_id for step_id in step_ids if self.has_successful_attempt(run_id, step_id)}

    def delete_run_record(self, run_id):
        self._remove_run_result_data(self.run(run_id))
        with self.transaction() as db:
            self._clear_run_history(db, run_id)
            db.execute("DELETE FROM runtime_lease WHERE run_id=?", (run_id,))
            db.execute("UPDATE task_runs SET parent_run_id=NULL WHERE parent_run_id=?", (run_id,))
            db.execute("DELETE FROM task_runs WHERE run_id=?", (run_id,))

    def receipt(self, attempt):
        return self.results.receipt(attempt)

    def read_output(self, run_id, step_id, output="data", registry=None):
        return self.results.read_output(run_id, step_id, output, registry)

    def update_attempt_reconciliation(self, attempt_id, status, effect_state, reconciliation_json, finished_at=None):
        self.store.execute(
            "UPDATE step_attempts SET status=?,effect_state=?,reconciliation_json=? WHERE attempt_id=?",
            (status, effect_state, reconciliation_json, attempt_id),
        )
        if finished_at is not None:
            self.store.execute(
                "UPDATE step_attempts SET finished_at=COALESCE(finished_at,?) WHERE attempt_id=?",
                (finished_at, attempt_id),
            )

    def update_run_request(self, run_id, request_json):
        return self.store.execute("UPDATE task_runs SET request_json=? WHERE run_id=?", (request_json, run_id))

    def provide_run_inputs(self, run_id, task_inputs_json, input_summary_json, request_json, event_id, event_json, created_at):
        with self.transaction() as db:
            if task_inputs_json is not None:
                db.execute(
                    "UPDATE task_runs SET inputs_json=?,input_summary_json=? WHERE run_id=?",
                    (task_inputs_json, input_summary_json, run_id),
                )
            db.execute("UPDATE task_runs SET request_json=? WHERE run_id=?", (request_json, run_id))
            db.execute(
                "INSERT INTO run_events VALUES(?,?,?,?,?,?)",
                (event_id, run_id, None, "InputProvided", event_json, created_at),
            )

    def set_waiting_step(self, run_id, step_id, wait_until):
        return self.store.execute(
            "UPDATE task_runs SET waiting_step_id=?,wait_until=? WHERE run_id=?",
            (step_id, wait_until, run_id),
        )

    def clear_waiting_step(self, run_id):
        return self.store.execute(
            "UPDATE task_runs SET waiting_step_id=NULL,wait_until=NULL WHERE run_id=?", (run_id,)
        )

    def heartbeat(self, run_id, stamp):
        return self.store.execute("UPDATE runtime_lease SET heartbeat_at=? WHERE run_id=?", (stamp, run_id))

    def create_attempt(self, attempt_id, task_id, run_id, step_id, content_hash, stamp, execution_path=None):
        execution_path = execution_path or "/main/" + step_id
        with self.transaction() as db:
            number = db.execute(
                "SELECT COALESCE(MAX(attempt_no),0)+1 FROM step_attempts WHERE run_id=? AND execution_path=?",
                (run_id, execution_path),
            ).fetchone()[0]
            db.execute(
                "INSERT INTO step_attempts(attempt_id,task_id,run_id,step_id,execution_path,attempt_no,content_hash,status,effect_state,started_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (attempt_id, task_id, run_id, step_id, execution_path, number,
                 content_hash, "RUNNING", "NOT_STARTED", stamp),
            )

    def set_attempt_input_summary(self, attempt_id, summary_json):
        return self.store.execute(
            "UPDATE step_attempts SET input_summary_json=? WHERE attempt_id=?",
            (summary_json, attempt_id),
        )

    def mark_attempt_cancelled(self, attempt_id, finished_at):
        return self.store.execute(
            "UPDATE step_attempts SET status='CANCELLED',finished_at=? WHERE attempt_id=?",
            (finished_at, attempt_id),
        )

    def mark_attempt_unknown(self, attempt_id, error_code, error_phase, finished_at=None):
        if finished_at is None:
            return self.store.execute(
                "UPDATE step_attempts SET status='UNKNOWN',effect_state='UNKNOWN',error_code=? WHERE attempt_id=?",
                (error_code, attempt_id),
            )
        return self.store.execute(
            "UPDATE step_attempts SET status='UNKNOWN',effect_state='UNKNOWN',error_code=?,error_phase=?,finished_at=? WHERE attempt_id=?",
            (error_code, error_phase, finished_at, attempt_id),
        )

    def mark_attempt_failed(self, attempt_id, effect_state, error_code, error_phase, summary, finished_at):
        return self.store.execute(
            "UPDATE step_attempts SET status='FAILED',effect_state=?,error_code=?,error_phase=?,error_summary=?,finished_at=? WHERE attempt_id=?",
            (effect_state, error_code, error_phase, summary, finished_at, attempt_id),
        )

    def private_run_request(self, run_id):
        return json.loads(self.query('SELECT request_json FROM task_runs WHERE run_id=?', (run_id,), True)['request_json'])

    def private_run_inputs(self, run_id):
        run = self.run(run_id)
        request = json.loads(run["request_json"])
        return {
            "task": {**request.get("initial_inputs", {}), **request.get("provided_task_inputs", {})},
            "steps": request.get("step_inputs", {}),
        }

    def query(self, sql, args=(), one=False):
        return self.store.query(sql, args, one)

    def execute(self, sql, args=()):
        return self.store.execute(sql, args)

    def run_attention(self, ids=None):
        """Read actionable headers for the navigation badge without loading any result content."""
        args = () if ids is None else (dumps(list(ids)),)
        run_filter = '' if ids is None else ' AND r.run_id IN (SELECT value FROM json_each(?))'
        sequence_filter = '' if ids is None else ' AND s.sequence_run_id IN (SELECT value FROM json_each(?))'
        return self.query("""
            SELECT r.run_id AS id, r.task_id AS owner, r.mode, 'run' AS kind, t.name,
                   COALESCE(json_extract(r.request_json,'$.waiting_input.step_id'),r.trial_step_id,
                       (SELECT a.step_id FROM step_attempts a WHERE a.run_id=r.run_id
                        AND a.valid=1 ORDER BY a.rowid DESC LIMIT 1)) AS step_id,
                   CASE r.status WHEN 'PAUSED' THEN '等待输入' WHEN 'INTERRUPTED' THEN '待核对'
                        ELSE '失败' END AS reason
              FROM task_runs r JOIN tasks t USING(task_id)
             WHERE (r.status IN ('FAILED','INTERRUPTED') OR (r.status='PAUSED'
                    AND json_type(r.request_json,'$.waiting_input')='object'))
               AND NOT EXISTS (SELECT 1 FROM sequence_instances i WHERE i.run_id=r.run_id)
            """ + run_filter + """ UNION ALL
            SELECT s.sequence_run_id, s.sequence_id, COALESCE(json_extract(s.snapshot_json,'$.mode'),'EXECUTION'),
                   'sequence', json_extract(s.snapshot_json,'$.name'), NULL,
                   CASE s.status WHEN 'WAITING_INPUT' THEN '等待输入' ELSE '待处理' END
              FROM sequence_runs s WHERE s.status IN ('BLOCKED','WAITING_INPUT')
            """ + sequence_filter, args + args)

    def home_summary(self, active_ids):
        """Read the three dashboard summaries from the same committed state."""
        with self.store.read_snapshot() as db:
            pending = [dict(row) for row in db.execute(f"""
                WITH matching AS (
                    SELECT a.attempt_id, COUNT(*) OVER () AS total
                      FROM step_attempts a JOIN task_runs r USING(run_id)
                     WHERE r.mode='EXECUTION' AND r.status IN ('FAILED','INTERRUPTED')
                       AND {UNRESOLVED_ATTEMPT}
                     ORDER BY a.started_at, a.attempt_id LIMIT 3
                )
                SELECT a.attempt_id, a.run_id, a.task_id, s.name AS step_name, a.error_summary,
                       r.status, matching.total, i.sequence_run_id, i.execution_path AS sequence_execution_path, EXISTS(
                           SELECT 1 FROM runtime_lease l WHERE l.run_id=a.run_id) AS can_end
                  FROM matching JOIN step_attempts a USING(attempt_id)
                  JOIN task_runs r USING(run_id) JOIN steps s ON s.step_id=a.step_id
                  LEFT JOIN sequence_instances i ON i.run_id=a.run_id
                 ORDER BY a.started_at, a.attempt_id
            """)]
            recent = [dict(row) for row in db.execute(f"""
                WITH recent AS MATERIALIZED (
                    SELECT r.run_id, r.task_id, r.started_at, r.finished_at, r.status, r.rowid AS insertion_order
                      FROM task_runs r WHERE r.mode='EXECUTION'
                       AND r.status IN ('FAILED','INTERRUPTED','SUCCEEDED','CANCELLED')
                       AND r.run_id NOT IN (SELECT value FROM json_each(?))
                       AND (r.status NOT IN ('FAILED','INTERRUPTED') OR NOT EXISTS (
                           SELECT 1 FROM step_attempts a WHERE a.run_id=r.run_id AND {UNRESOLVED_ATTEMPT}))
                     ORDER BY r.started_at DESC, r.rowid DESC LIMIT 5
                )
                SELECT run_id,task_id,started_at,finished_at,status,
                       (SELECT COUNT(*) FROM result_refs f WHERE f.run_id=recent.run_id) AS result_count
                  FROM recent ORDER BY started_at DESC, insertion_order DESC
            """, (dumps(list(active_ids)),))]
            today = db.execute("""SELECT COUNT(*) FROM task_runs WHERE mode='EXECUTION'
                AND date(started_at,'localtime')=date('now','localtime')""").fetchone()[0]
        return {'today_count': today, 'pending_count': pending[0]['total'] if pending else 0,
                'pending': pending, 'recent': recent}

    def normalize_step_inputs(self, task_id, step_inputs):
        steps = self.steps(task_id)
        step_inputs = {sid: dict(values) if isinstance(values, dict) else values for sid, values in (step_inputs or {}).items()}
        for step_id, values in step_inputs.items():
            supplied_step = next((s for s in steps if s['step_id'] == step_id), None)
            if supplied_step is None or not isinstance(values, dict):
                raise TaskError('INPUT_INVALID')
            if set(values) & set(supplied_step['bindings']):
                raise TaskError('INPUT_INVALID', '不能覆盖已绑定的输入')
            if set(values) - set(supplied_step['input_schema'].get('properties', {})):
                raise TaskError('INPUT_INVALID', '未知步骤输入')
            pending = supplied_step['input_schema'].get('required', [])
            for key in list(values):
                if key in pending and (values[key] is None or values[key] == ''):
                    values.pop(key)
            validate(values, supplied_step["input_schema"], partial_object=True)
        return step_inputs

    def create_run(self, task_id, inputs, versions, environment_id=None, trial_step_id=None, flow_trial=False,
                   defer_inputs=False, step_inputs=None, *, trial=False, initial_start_step_id=None, single_step=False):
        flow_trial = flow_trial or trial
        original_inputs = dict(inputs)
        task = self.task(task_id)
        if task['lifecycle'] != 'ACTIVE':
            raise TaskError('TASK_DELETING')
        self.environment(environment_id)
        task_properties = json.loads(task['input_schema_json']).get('properties', {})
        task_defaults = {key: spec['default'] for key, spec in task_properties.items() if 'default' in spec}
        environment, _ = self.environment(environment_id)
        inputs = {**{key: value for key, value in environment.items() if key in task_properties}, **task_defaults, **inputs}
        steps = self.steps(task_id)
        if not steps:
            raise TaskError('EMPTY_TASK')
        if trial_step_id:
            step = self.step(trial_step_id)
            if step['task_id'] != task_id:
                raise TaskError('TASK_MISMATCH')
            if not flow_trial:
                from taskweave.core.validation import automatic_inputs
                environment, _ = self.environment(environment_id)
                task_inputs = {key: value for key, value in inputs.items() if key in task_properties}
                inputs = {**task_inputs, **automatic_inputs(step['input_schema'], environment, inputs, original_inputs)}
            input_schema = json.loads(task['input_schema_json']) if flow_trial else step['input_schema']
            validation_inputs = inputs if flow_trial else automatic_inputs(input_schema, environment, inputs, inputs)
            validate({key: value for key, value in validation_inputs.items() if key not in input_schema.get('required', []) or (value is not None and value != '')} if defer_inputs else validation_inputs, {**input_schema, 'required': []} if defer_inputs else input_schema)
        elif trial:
            task_schema = json.loads(task['input_schema_json'])
            validate(inputs, {**task_schema, 'required': []} if defer_inputs else task_schema)
        else:
            task_schema = json.loads(task['input_schema_json'])
            validate({key: value for key, value in inputs.items() if key not in task_schema.get('required', []) or (value is not None and value != '')} if defer_inputs else inputs, {**task_schema, 'required': []} if defer_inputs else task_schema)
            for step in steps:
                if step['validation_state'] != 'VALIDATED':
                    raise TaskError('STEP_NOT_VALIDATED', step['step_id'])
        step_inputs = self.normalize_step_inputs(task_id, step_inputs)
        flow = self.tasks.flow(task_id)
        run_id = uid()
        mode = 'TRIAL' if trial_step_id or trial else 'EXECUTION'
        if not isinstance(single_step, bool) or (single_step and mode != 'EXECUTION'):
            raise TaskError('MODE_INVALID')
        request = {
            'environment_hash': fingerprint(self.environment(environment_id)),
            'flow_trial': flow_trial, 'full_flow_trial': trial,
            'step_inputs': step_inputs or {}, 'initial_step_inputs': step_inputs or {},
            'initial_inputs': original_inputs,
        }
        if single_step:
            request['single_step'] = True
        if initial_start_step_id is not None:
            from taskweave.core.task_flow import is_linear_flow
            if mode != 'EXECUTION' or not is_linear_flow(flow):
                raise TaskError('FLOW_INSTANCE_REQUIRED')
            if not isinstance(initial_start_step_id, str) or initial_start_step_id not in {step['step_id'] for step in steps}:
                raise TaskError('TARGET_INVALID')
            request['initial_start_step_id'] = initial_start_step_id
        definition = {'task': task, 'steps': steps, 'flow': flow}
        self.execute("""
            INSERT INTO task_runs(
                run_id,task_id,environment_id,mode,status,definition_hash,plugin_versions_json,
                input_summary_json,inputs_json,trial_step_id,request_json,definition_json
            ) VALUES(?,?,?,?,'READY',?,?,?,?,?,?,?)
        """, (run_id, task_id, environment_id, mode, self.definition_hash(task_id), dumps(versions),
              dumps(redact(inputs)), dumps(inputs), trial_step_id, dumps(request), dumps(definition)))
        return self.run(run_id)

    def execution_summaries(self, task_id=None, run_ids=None, mode="EXECUTION", page=None):
        """List card fields only. A push with explicit IDs uses the primary key."""
        from taskweave.core.task_flow import is_linear_flow
        clauses = ["r.mode=?"]
        args = [mode]
        if task_id is not None:
            clauses.append("r.task_id=?")
            args.append(task_id)
        if run_ids is not None:
            clauses.append("r.run_id IN (SELECT value FROM json_each(?))")
            args.append(dumps(run_ids))
        order = ' ORDER BY r.started_at'
        if page is not None:
            from taskweave.infrastructure.repositories.execution_page import page_sql
            clauses.extend(['s.run_id IS NULL', 'cleanup.run_id IS NULL'])
            order = page_sql(page, clauses, args, uid='r.run_id', stamp='r.started_at',
                             owner='r.task_id', name='t.name')
        rows = self.query(f"""
            WITH cleanup AS MATERIALIZED ({SEQUENCE_CLEANUP_OWNERS}), candidates AS MATERIALIZED (
                SELECT r.run_id, t.name AS task_name,
                       COALESCE(s.sequence_run_id,cleanup.sequence_run_id) AS sequence_run_id
                FROM task_runs r JOIN tasks t ON t.task_id=r.task_id
                LEFT JOIN sequence_instances s ON s.run_id=r.run_id
                LEFT JOIN cleanup ON cleanup.run_id=r.run_id
                WHERE """ + " AND ".join(clauses) + order + """)
            SELECT r.run_id, r.task_id, r.mode, r.trial_step_id, r.status, r.started_at, r.environment_id,
                   page.task_name, env.name AS environment_name, page.sequence_run_id,
                   json_extract(r.request_json,'$.deleted_environment_name') AS deleted_environment_name,
                   COALESCE(json_array_length(r.definition_json,'$.steps'),0) AS step_count,
                   json_extract(r.definition_json,'$.flow') AS flow,
                   (SELECT count(*) FROM step_attempts a WHERE a.run_id=r.run_id
                     AND a.valid=1 AND a.status='SUCCEEDED') AS completed_count
              FROM candidates page JOIN task_runs r ON r.run_id=page.run_id
              LEFT JOIN environments env ON env.environment_id=r.environment_id"""
              + (" ORDER BY coalesce(r.started_at,'') DESC,r.run_id DESC" if page else " ORDER BY r.started_at"), args)
        for row in rows:
            flow = row.pop('flow')
            row['controlled'] = bool(flow and not is_linear_flow(json.loads(flow)))
        return rows

    def execution_snapshot(self, run_id):
        return self.query("""SELECT run_id, definition_json, definition_hash, plugin_versions_json,
                     environment_id, json_object('environment_hash',
                         json_extract(request_json,'$.environment_hash')) AS request_json
                FROM task_runs WHERE run_id=?""", (run_id,), True)

    def execution_results(self, run_id, attempt_id=None):
        sql = "SELECT * FROM result_refs WHERE run_id=?"
        return self.query(sql + (" AND attempt_id=?" if attempt_id else ""),
                          (run_id, attempt_id) if attempt_id else (run_id,))

    def execution_progress(self, run_id):
        # Send the frozen graph and step labels to the canvas; source code and
        # input/output schemas belong to the explicit snapshot/prefill actions.
        run = self.query("""
            SELECT r.run_id, r.task_id, r.mode, r.trial_step_id, r.status, r.environment_id,
                   r.started_at, r.finished_at, r.wait_until, r.waiting_step_id,
                   r.flow_cursor_json, r.input_summary_json, r.definition_hash,
                   coalesce(json_extract(r.request_json,'$.single_step'), 0) AS single_step,
                   json_object('flow_trial',json_extract(r.request_json,'$.flow_trial'),
                       'full_flow_trial',json_extract(r.request_json,'$.full_flow_trial'),
                       'last_command',json_object('from',json_extract(r.request_json,'$.last_command.from')),
                       'initial_start_step_id',json_extract(r.request_json,'$.initial_start_step_id'),
                       'environment_hash',json_extract(r.request_json,'$.environment_hash'),
                       'deleted_environment_name',json_extract(r.request_json,'$.deleted_environment_name')) AS request_json,
                   CASE WHEN json_type(r.request_json,'$.waiting_input')='object' THEN
                       json_object('id',json_extract(r.request_json,'$.waiting_input.id'),
                           'scope',json_extract(r.request_json,'$.waiting_input.scope'),
                           'step_id',json_extract(r.request_json,'$.waiting_input.step_id'))
                   END AS waiting_input_header,
                   CASE WHEN r.definition_json IS NOT NULL THEN
                     json_object('task', json_object('name',json_extract(r.definition_json,'$.task.name')),
                         'flow', json_extract(r.definition_json,'$.flow'),
                         'steps', (SELECT json_group_array(json_object(
                             'task_id',r.task_id,'step_id',json_extract(step.value,'$.step_id'),
                             'name',json_extract(step.value,'$.name'),
                             'delay_after_previous_seconds',coalesce(json_extract(step.value,'$.delay_after_previous_seconds'),0)))
                             FROM json_each(r.definition_json,'$.steps') step))
                   END AS definition_json
              FROM task_runs r WHERE r.run_id=?""", (run_id,), True)
        run['single_step'] = bool(run['single_step'])
        if run['waiting_input_header'] is not None:
            run['waiting_input_header'] = json.loads(run['waiting_input_header'])
        run['has_snapshot'] = run['definition_json'] is not None
        if not run['has_snapshot']:
            run['definition_json'] = dumps({'steps': self.query(
                'SELECT task_id,step_id,name,delay_after_previous_seconds FROM steps WHERE task_id=? ORDER BY position',
                (run['task_id'],))})
        self._add_run_history(run, run_id, summary=True)
        return run

    def run_details(self, run_id):
        run = self.run(run_id)
        run.pop('inputs_json')
        self._add_run_history(run, run_id)
        return run

    def _add_run_history(self, run, run_id, *, summary=False):
        run['attempts'] = self.query('SELECT * FROM step_attempts WHERE run_id=? ORDER BY started_at,attempt_no', (run_id,))
        run['results'] = (self.query('SELECT attempt_id,kind,state,media_type,count(*) AS total '
            'FROM result_refs WHERE run_id=? GROUP BY attempt_id,kind,state,media_type', (run_id,))
            if summary else self.execution_results(run_id))
        run['flow_instances'] = [dict(row) for row in self.query(
            'SELECT * FROM flow_instances WHERE run_id=? ORDER BY instance_no', (run_id,))]

    def list_runs(self, task_id=None):
        # Additive read-model markers: old clients keep their fields; desktop can
        # discover changes without reading every frozen definition and output.
        return self.query(f'WITH cleanup AS MATERIALIZED ({SEQUENCE_CLEANUP_OWNERS}) '
            'SELECT r.run_id,r.task_id,r.mode,r.trial_step_id,r.status,r.started_at,r.finished_at,'
            'COALESCE(s.sequence_run_id,cleanup.sequence_run_id) AS sequence_run_id,'
            's.execution_path AS sequence_execution_path,COALESCE(e.revision,0) AS event_revision,COALESCE(f.total,0) AS result_count '
            'FROM task_runs r '
            'LEFT JOIN sequence_instances s ON s.run_id=r.run_id '
            'LEFT JOIN cleanup ON cleanup.run_id=r.run_id '
            'LEFT JOIN (SELECT run_id,MAX(rowid) AS revision FROM run_events GROUP BY run_id) e USING(run_id) '
            'LEFT JOIN (SELECT run_id,COUNT(*) AS total FROM result_refs GROUP BY run_id) f USING(run_id)'
            + (' WHERE r.task_id=?' if task_id else '') + ' ORDER BY r.started_at', (task_id,) if task_id else ())

    def event_page(self, run_id, after=0, limit=100):
        """Additive cursor API; existing full-history events() stays unchanged."""
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise TaskError('EVENT_CURSOR_INVALID', '日志游标或分页大小无效')
        run = self.query('SELECT status FROM task_runs WHERE run_id=?', (run_id,), True)
        if run is None:
            raise TaskError('RUN_NOT_FOUND')
        with self.transaction() as db:
            latest = db.execute('SELECT COALESCE(MAX(rowid),0) FROM run_events WHERE run_id=?', (run_id,)).fetchone()[0]
            reset = after > latest
            if reset:
                after = 0
            rows = [dict(row) for row in db.execute(
                'SELECT rowid AS sequence,event_id,run_id,attempt_id,kind,substr(payload_json,1,12000) AS payload_json,'
                'length(payload_json)>12000 AS payload_truncated,created_at FROM run_events '
                'WHERE run_id=? AND rowid>? ORDER BY rowid LIMIT ?',
                (run_id, after, limit + 1)).fetchall()]
        events = rows[:limit]
        return {'events': events, 'cursor': events[-1]['sequence'] if events else after,
                'has_more': len(rows) > limit, 'reset': reset, 'status': run['status']}

    def events(self, run_id):
        return self.query('SELECT * FROM run_events WHERE run_id=? ORDER BY created_at', (run_id,))

    def feedback(self, attempt_id):
        a = self.query('SELECT * FROM step_attempts WHERE attempt_id=?', (attempt_id,), True)
        return {'format': 'taskweave-feedback-1', 'step_id': a['step_id'], 'content_hash': a['content_hash'], 'status': a['status'], 'effect_state': a['effect_state'], 'error': redact({k: a[k] for k in ('error_code', 'error_phase', 'error_summary')}), 'note': 'Only selected error metadata; no business output or page contents included'}

    def find_trial_command(self, command_id, step_id, inputs, environment_id):
        rows = self.query('SELECT c.*,r.trial_step_id,r.inputs_json,r.environment_id,r.request_json FROM command_receipts c JOIN task_runs r USING(run_id) WHERE c.command_id=?', (command_id,))
        if not rows:
            return None
        row = rows[0]
        expected = fingerprint({'operation': 'start', 'mode': 'ALL', 'target': None, 'retry': None})
        if row['body_hash'] != expected or row['trial_step_id'] != step_id or dumps(json.loads(row['request_json']).get('initial_inputs', json.loads(row['inputs_json']))) != dumps(inputs) or (row['environment_id'] != environment_id):
            raise TaskError('COMMAND_CONFLICT')
        return json.loads(row['response_json'])

    def restore_prefill_inputs(self, run_id):
        run = self.run(run_id)
        request = json.loads(run['request_json'])
        schema = json.loads(self.task(run['task_id'])['input_schema_json'])
        environment, _ = self.environment(run['environment_id'])
        effective = {**{k: v for k, v in environment.items() if k in schema.get('properties', {})},
                     **{k: v['default'] for k, v in schema.get('properties', {}).items() if 'default' in v},
                     **request.get('initial_inputs', {})}
        self.execute('UPDATE task_runs SET inputs_json=?,input_summary_json=? WHERE run_id=?',
                     (dumps(effective), dumps(redact(effective)), run_id))

    def reset_run_results(self, run_id, from_step_id=None):
        self.restore_prefill_inputs(run_id)
        if from_step_id is not None:
            run = self.run(run_id)
            steps = json.loads(run['definition_json'])['steps'] if run['definition_json'] else self.steps(run['task_id'])
            ids = [step['step_id'] for step in steps]
            if from_step_id not in ids:
                raise TaskError('TARGET_INVALID')
            suffix = ids[ids.index(from_step_id):]
            marks = ','.join(('?' for _ in suffix))
            attempts = self.query(f'SELECT attempt_id FROM step_attempts WHERE run_id=? AND step_id IN ({marks})', (run_id, *suffix))
            for attempt in attempts:
                aid = attempt['attempt_id']
                for ref in self.query('SELECT result_id FROM result_refs WHERE attempt_id=?', (aid,)):
                    self.delete_result(ref['result_id'])
                from taskweave.infrastructure.sqlite_storage import connect
                import re
                path = self.task_path(run['task_id'])
                if path.exists():
                    with connect(path) as db:
                        for table in ['step_outputs', 'result_receipts'] + [row['table_name'] for row in db.execute('SELECT table_name FROM plugin_table_schemas')]:
                            if table not in {'step_outputs', 'result_receipts'} and (not re.fullmatch('p_[a-z0-9_]+', table)):
                                raise TaskError('TABLE_SCHEMA_INVALID')
                            db.execute(f'DELETE FROM "{table}" WHERE attempt_id=?', (aid,))
                with self.transaction() as db:
                    db.execute('DELETE FROM result_refs WHERE attempt_id=?', (aid,))
                    db.execute('DELETE FROM run_events WHERE attempt_id=?', (aid,))
                    db.execute('DELETE FROM step_attempts WHERE attempt_id=?', (aid,))
            request = json.loads(run['request_json'])
            request.pop('waiting_input', None)
            request['step_inputs'] = {**{sid: values for sid, values in request.get('step_inputs', {}).items() if sid not in suffix},
                                      **{sid: values for sid, values in request.get('initial_step_inputs', {}).items() if sid in suffix}}
            request.pop('instance_inputs', None)
            request.pop('provided_task_inputs', None)
            self.execute("UPDATE task_runs SET status='READY',finished_at=NULL,waiting_step_id=NULL,wait_until=NULL,request_json=? WHERE run_id=?", (dumps(request), run_id))
            return
        run = self.run(run_id)
        self._remove_run_result_data(run)
        with self.transaction() as db:
            self._clear_run_history(db, run_id)
            request = json.loads(run['request_json'])
            request.pop('waiting_input', None)
            request['step_inputs'] = request.get('initial_step_inputs', {})
            request.pop('instance_inputs', None)
            request.pop('provided_task_inputs', None)
            request.pop('flow_checkpoints', None)
            db.execute("UPDATE task_runs SET status='READY',started_at=NULL,finished_at=NULL,waiting_step_id=NULL,wait_until=NULL,flow_cursor_json=NULL,request_json=? WHERE run_id=?", (dumps(request), run_id))

    def _remove_run_result_data(self, run):
        from taskweave.infrastructure.sqlite_storage import connect
        import shutil
        run_id = run['run_id']
        attempts = self.query('SELECT attempt_id FROM step_attempts WHERE run_id=?', (run_id,))
        for ref in self.query('SELECT result_id FROM result_refs WHERE run_id=?', (run_id,)):
            self.delete_result(ref['result_id'])
        path = self.task_path(run['task_id'])
        directories = [path.parent / 'artifacts' / run_id]
        directories.extend(path.parent / 'staging' / attempt['attempt_id'] for attempt in attempts)
        for directory in directories:
            if directory.exists():
                shutil.rmtree(directory)
        if path.exists():
            with connect(path) as db:
                db.execute('DELETE FROM step_outputs WHERE run_id=?', (run_id,))
                db.execute('DELETE FROM result_receipts WHERE run_id=?', (run_id,))
                import re
                for row in db.execute('SELECT table_name FROM plugin_table_schemas'):
                    if not re.fullmatch('p_[a-z0-9_]+', row['table_name']):
                        raise TaskError('TABLE_SCHEMA_INVALID')
                    db.execute('DELETE FROM "' + row['table_name'] + '" WHERE run_id=?', (run_id,))
    @staticmethod
    def _clear_run_history(db, run_id):
        for table in ('result_refs', 'step_attempts', 'run_events', 'command_receipts', 'flow_instances'):
            db.execute(f'DELETE FROM {table} WHERE run_id=?', (run_id,))

    def finish_pending_deletions(self):
        for task in self.query("SELECT task_id FROM tasks WHERE lifecycle='DELETING'"):
            self.delete_task(task['task_id'])
        for ref in self.query("SELECT result_id FROM result_refs WHERE state='DELETING'"):
            self.delete_result(ref['result_id'])

    def attempt_versions(self, attempt_id):
        row = self.query('SELECT r.plugin_versions_json FROM task_runs r JOIN step_attempts a USING(run_id) WHERE a.attempt_id=?', (attempt_id,), True)
        return json.loads(row['plugin_versions_json'])

    def trial_lease_for_task(self, task_id):
        rows = self.store.query("SELECT l.* FROM runtime_lease l JOIN task_runs r USING(run_id) WHERE r.mode='TRIAL' AND r.task_id=?", (task_id,))
        return rows[0] if rows else None

    def trial_leases_for_task(self, task_id):
        return self.store.query("SELECT l.* FROM runtime_lease l JOIN task_runs r USING(run_id) WHERE r.mode='TRIAL' AND r.task_id=?", (task_id,))

    def has_unsafe_attempts(self, run_id):
        return self.has_unresolved_attempts(run_id)

    def release_lease(self, run_id):
        return self.store.execute("DELETE FROM runtime_lease WHERE run_id=?", (run_id,))

    def runs_for_environment(self, environment_id):
        return self.store.query("SELECT run_id,status FROM task_runs WHERE environment_id=?", (environment_id,))

    def has_runtime_lease(self):
        return bool(self.store.query("SELECT 1 FROM runtime_lease LIMIT 1"))

    def independent_runs_for_task(self, task_id):
        return self.store.query(f"""
            WITH cleanup AS MATERIALIZED ({SEQUENCE_CLEANUP_OWNERS})
            SELECT r.run_id,r.status FROM task_runs r
            WHERE r.task_id=?
              AND NOT EXISTS (SELECT 1 FROM sequence_instances s WHERE s.run_id=r.run_id)
              AND NOT EXISTS (SELECT 1 FROM cleanup WHERE cleanup.run_id=r.run_id)
        """, (task_id,))

    def event(self, run_id, kind, payload, attempt_id=None, event_id=None):
        self.execute('INSERT OR IGNORE INTO run_events VALUES(?,?,?,?,?,?)', (event_id or uid(), run_id, attempt_id, kind, dumps(redact(payload)), now()))

    def register_refs(self, attempt_id, refs):
        with self.transaction() as db:
            a = dict(db.execute('SELECT * FROM step_attempts WHERE attempt_id=?', (attempt_id,)).fetchone())
            for ref in refs:
                db.execute('INSERT OR IGNORE INTO result_refs(result_id,task_id,run_id,step_id,attempt_id,handler_id,kind,locator,media_type,checksum,size_bytes) VALUES(?,?,?,?,?,?,?,?,?,?,?)', (ref['result_id'], a['task_id'], a['run_id'], a['step_id'], attempt_id, ref['handler_id'], ref['kind'], ref['locator'], ref['media_type'], ref.get('checksum'), ref.get('size_bytes')))

    def finish_attempt(self, attempt_id, refs):
        with self.transaction() as db:
            a = dict(db.execute('SELECT * FROM step_attempts WHERE attempt_id=?', (attempt_id,)).fetchone())
            for ref in refs:
                db.execute('INSERT OR IGNORE INTO result_refs(result_id,task_id,run_id,step_id,attempt_id,handler_id,kind,locator,media_type,checksum,size_bytes) VALUES(?,?,?,?,?,?,?,?,?,?,?)', (ref['result_id'], a['task_id'], a['run_id'], a['step_id'], attempt_id, ref['handler_id'], ref['kind'], ref['locator'], ref['media_type'], ref.get('checksum'), ref.get('size_bytes')))
            db.execute("UPDATE step_attempts SET status='SUCCEEDED',effect_state='SUCCEEDED',error_code=NULL,error_phase=NULL,error_summary=NULL,finished_at=? WHERE attempt_id=?", (now(), attempt_id))

    def recover(self):
        for a in self.query("SELECT * FROM step_attempts WHERE status='RUNNING'"):
            refs = self.results.receipt(a)
            if refs is not None:
                self.finish_attempt(a['attempt_id'], refs)
            else:
                self.execute("UPDATE step_attempts SET status='UNKNOWN',effect_state='UNKNOWN',error_code='WORKER_LOST',error_phase='execute',finished_at=? WHERE attempt_id=?", (now(), a['attempt_id']))
        self.execute("UPDATE task_runs SET status='INTERRUPTED' WHERE status='RUNNING'")
        self.execute('DELETE FROM runtime_lease')
        self.execute("UPDATE command_receipts SET state='FAILED',response_json=? WHERE state='ACCEPTED'", (dumps({'code': 'COORDINATOR_RESTARTED'}),))
