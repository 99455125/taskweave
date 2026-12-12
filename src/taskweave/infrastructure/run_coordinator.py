"""Durable sequential coordinator; one spawn worker per active run."""

from dataclasses import asdict
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import threading
import time
from taskweave.core.validation import TaskError, dumps, fingerprint, resolve, validate
from taskweave.core.repositories import EnvironmentRepository, ResultRepository, StepRepository, TaskRepository
from taskweave.infrastructure.sqlite_storage import now, uid, valid_id, initialize
from taskweave.infrastructure.privacy import redact
from taskweave.infrastructure.worker_transport import WorkerTransport
from taskweave.core.run_ports import RunQueries, RunEvents, RunLeases, RunWrites
from taskweave.core.task_flow import is_linear_flow

_RESULT_INITIALIZATION_LOCK = threading.Lock()


class Coordinator:
    def __init__(self, tasks: TaskRepository, steps: StepRepository, environments: EnvironmentRepository, results: ResultRepository, registry, factory, home, recover=True, *, queries: RunQueries, events: RunEvents, leases: RunLeases, writes: RunWrites, flow_runs=None):
        self.tasks, self.steps, self.environments, self.results = tasks, steps, environments, results
        self.queries, self.events, self.leases, self.writes = queries, events, leases, writes
        self.flow_runs = flow_runs
        self.registry, self.factory = registry, factory
        self.home = Path(home).resolve()
        self.task_data_root = self.home / "tasks"
        self.lock = threading.RLock()
        self.transport = WorkerTransport(self.home, self.factory)
        self.thread = None
        self._finished_thread = None
        self.on_available = None
        self.session_key = self.session_run_id = None
        self.context_session_id = None
        self.context_paths = {}
        self.context_step_id = None
        self.context_recordings = set()
        self.context_recording_delivered = {}
        self.context_recording_capabilities = {}
        self.pause_requested = threading.Event()
        self.cancel = self.transport.cancel
        self.closing = False
        self.branch_workers = {}
        self.explicit_scene = False
        self.borrowed_scene = False
        self.max_parallel_actions = 8
        self.execution_capacity = None
        if recover:
            self.leases.recover()

    @staticmethod
    def lease_slot(run):
        if run['mode'] == 'TRIAL':
            request = json.loads(run.get('request_json') or '{}')
            return 'trial:' + (run['run_id'] if 'debug_scene' in request or request.get('full_flow_trial') else run['task_id'])
        return 'execution:' + run['run_id']

    @property
    def process(self):
        return self.transport.process

    @process.setter
    def process(self, value):
        self.transport.process = value

    @property
    def pipe(self):
        return self.transport.pipe

    @pipe.setter
    def pipe(self, value):
        self.transport.pipe = value

    def _worker(self):
        if self.transport.start():
            self.transport.session_id = uid()
        self.context_session_id = self.transport.session_id

    def _stop_worker(self, force=False):
        for worker in list(self.branch_workers.values()):
            worker._stop_worker(force)
        self.branch_workers.clear()
        self.context_recordings.clear()
        self.context_recording_delivered.clear()
        self.context_recording_capabilities.clear()
        self.session_key = self.session_run_id = None
        self.context_session_id = None
        self.context_paths.clear()
        self.context_step_id = None
        self.transport.stop(force)

    def has_context_recordings(self):
        return bool(self.context_recordings) or any(
            worker.has_context_recordings() for worker in list(self.branch_workers.values()))

    def assert_scene_idle(self, allow_run_id=None):
        for transport in (*self.transport.parents, self.transport):
            if (transport.operation_lock.locked()
                    and (allow_run_id is None or transport.owner_run_id != allow_run_id)):
                raise TaskError('RUN_BUSY', '该现场正在执行或采集')
        for worker in list(self.branch_workers.values()):
            worker.assert_scene_idle(allow_run_id)

    @contextmanager
    def scene_guard(self):
        transport = self.transport
        transport.claim('lifecycle:' + uid())
        try:
            yield
        finally:
            transport.release()
            self._signal_available(self.session_run_id)

    def executing(self):
        thread = self.thread
        return bool(thread and thread is not self._finished_thread and thread.is_alive())

    def _signal_available(self, run_id):
        if self.on_available is not None and run_id:
            self.on_available(run_id)

    def _done(self, run_id, status):
        terminal = status in {"SUCCEEDED", "CANCELLED"}
        self.writes.finish_run(run_id, status, now() if terminal else None, terminal)
        if status == "CANCELLED":
            self._stop_worker()

    def _receipt(self, command_id, run_id, body, operation):
        return self.leases.command_receipt(command_id, run_id, body, operation)

    def single_step_enabled(self, run_id):
        return self.queries.private_run_request(run_id).get('single_step', False)

    def start(
        self, run_id, command_id, mode="ALL", target_step_id=None, retry_step_id=None, start_step_id=None,
        retry_execution_path=None, *, _restart_origin=None,
    ):
        with self.lock:
            started = []
            body = {
                "operation": "start",
                "mode": mode,
                "target": target_step_id,
                "retry": retry_step_id,
            }
            if _restart_origin is not None:
                body["restart_origin"] = _restart_origin
            if retry_execution_path is not None:
                body["retry_execution_path"] = retry_execution_path

            if start_step_id is not None:
                body['from'] = start_step_id

            def operation():
                self.assert_scene_idle()
                if self.has_context_recordings():
                    raise TaskError('CONTEXT_RECORDING_PENDING', '请先保存确认或丢弃录制，再运行步骤')
                run = self.queries.run(run_id)
                if mode not in {"NEXT", "UNTIL", "ALL"}:
                    raise TaskError("MODE_INVALID")
                if run["status"] not in {"READY", "PAUSED", "FAILED", "INTERRUPTED"}:
                    raise TaskError("RUN_STATE_INVALID")
                if self.executing():
                    raise TaskError("RUN_BUSY")
                if run["definition_hash"] != self.tasks.definition_hash(run["task_id"]):
                    raise TaskError("RUN_CONFIG_CHANGED")
                if json.loads(run["request_json"]).get(
                    "environment_hash"
                ) != fingerprint(self.environments.environment(run["environment_id"])):
                    raise TaskError("ENVIRONMENT_CHANGED")
                if json.loads(run["plugin_versions_json"]) != self.registry.versions:
                    raise TaskError("PLUGIN_VERSION_MISMATCH")
                if self.queries.has_unresolved_attempts(run_id):
                    raise TaskError("RECONCILIATION_REQUIRED")
                steps = self.steps.steps(run["task_id"])
                frozen_flow = json.loads(run["definition_json"])["flow"]
                controlled = (not is_linear_flow(frozen_flow)
                              and (run["mode"] != "TRIAL" or json.loads(run["request_json"]).get("flow_trial")))
                if run["trial_step_id"]:
                    if json.loads(run['request_json']).get('flow_trial'):
                        steps = steps[:next(i for i, s in enumerate(steps) if s['step_id'] == run['trial_step_id']) + 1]
                    else:
                        steps = [s for s in steps if s["step_id"] == run["trial_step_id"]]
                elif run["mode"] != "TRIAL" and any(
                    s["validation_state"] != "VALIDATED"
                    for s in steps
                ):
                    raise TaskError("STEP_NOT_VALIDATED")
                ids = [s["step_id"] for s in steps]
                if mode == "UNTIL" and target_step_id not in ids:
                    raise TaskError("TARGET_INVALID")
                retry_ids = []
                if controlled:
                    if retry_step_id or start_step_id:
                        raise TaskError("FLOW_INSTANCE_REQUIRED")
                    if run["status"] == "FAILED" and not retry_execution_path:
                        raise TaskError("EXPLICIT_RETRY_REQUIRED")
                    if retry_execution_path:
                        instance = self.flow_runs.instance(run_id, retry_execution_path)
                        if instance is None or instance["kind"] != "action":
                            raise TaskError("FLOW_INSTANCE_REQUIRED")
                        self.flow_runs.retry_instance(run_id, retry_execution_path)
                elif retry_step_id:
                    if retry_step_id not in ids:
                        raise TaskError("TARGET_INVALID")
                    retry_ids = ids[ids.index(retry_step_id) :]
                elif run["status"] == "FAILED":
                    raise TaskError("EXPLICIT_RETRY_REQUIRED")
                slot = self.lease_slot(run)
                self.transport.claim(run_id)
                try:
                    if not self.writes.start_run(run_id, body, slot, str(os.getpid()), now(), retry_ids):
                        raise TaskError("RUN_LEASE_BUSY")
                except BaseException:
                    self.transport.release()
                    raise
                started.append(True)
                return {"run_id": run_id, "status": "RUNNING", "command_id": command_id}

            response = self._receipt(command_id, run_id, body, operation)
            if started:
                run = self.queries.run(run_id)
                key = (run['task_id'], run['mode'],
                       run['environment_id'], json.loads(run['request_json']).get('environment_hash'),
                       None if run['mode'] == 'TRIAL' else run_id)
                if self.session_key is not None and self.session_key != key:
                    self._stop_worker()
                self.session_key, self.session_run_id = key, run_id
                self.pause_requested.clear()
                self.cancel.clear()
                self.thread = threading.Thread(
                    target=self._drive_scene, args=(run_id, mode, target_step_id), daemon=True
                )
                self.thread.start()
            return response

    def control(self, run_id, command_id, operation, *, enabled=None):
        with self.lock, (self.scene_guard() if operation == 'abandon' else nullcontext()):
            if operation not in {'abandon', 'set_single_step'}:
                self.assert_scene_idle(allow_run_id=run_id)
            owned = []

            def apply():
                if self.has_context_recordings() and operation == 'abandon':
                    raise TaskError('CONTEXT_RECORDING_PENDING', '请先保存确认或丢弃录制，再结束实例')
                run = self.queries.run(run_id)
                if operation == "set_single_step":
                    if not isinstance(enabled, bool):
                        raise TaskError("MODE_INVALID")
                    if run["mode"] != "EXECUTION" or run["status"] not in {
                        "READY", "RUNNING", "PAUSED", "FAILED", "INTERRUPTED",
                    }:
                        raise TaskError("RUN_STATE_INVALID")
                    request = json.loads(run["request_json"])
                    request["single_step"] = enabled
                    self.writes.update_run_request(run_id, dumps(request))
                    return {"run_id": run_id, "single_step": enabled}
                if operation == "pause":
                    if run["status"] != "RUNNING":
                        raise TaskError("RUN_STATE_INVALID")
                    self.pause_requested.set()
                elif operation == "cancel":
                    if run["status"] != "RUNNING":
                        raise TaskError("RUN_STATE_INVALID")
                    self.cancel.set()
                elif operation == "abandon":
                    if run["status"] == "RUNNING":
                        raise TaskError("RUN_BUSY", "Cancel active execution first")
                    if run["status"] == "CANCELLED":
                        raise TaskError("RUN_STATE_INVALID")
                    if self.session_run_id == run_id:
                        owned.append(True)
                    owned.extend([True] if self.leases.runtime_lease(run_id) else [])
                    self.writes.cancel_run(run_id, now(), run['status'] == 'SUCCEEDED')
                else:
                    raise TaskError("COMMAND_INVALID")
                return {"run_id": run_id, "requested": operation}

            body = {"operation": operation}
            if operation == "set_single_step":
                body["enabled"] = enabled
            response = self._receipt(command_id, run_id, body, apply)
            if (
                operation == "abandon"
                and owned
                and not self.executing()
            ):
                self._stop_worker()
            return response

    def clear_task_runs(self, task_id):
        with self.lock:
            self.tasks.task(task_id)
            runs = self.queries.independent_runs_for_task(task_id)
            ids = {run['run_id'] for run in runs}
            if any(run['status'] == 'RUNNING' for run in runs) or (self.session_run_id in ids and self.executing()):
                raise TaskError('RUN_BUSY', '请先暂停或结束正在执行的步骤，再清理任务')
            if self.session_run_id in ids:
                if self.has_context_recordings():
                    raise TaskError('CONTEXT_RECORDING_PENDING', '请先处理未保存录制，再清理运行')
                self.assert_scene_idle()
            for run in runs:
                self.delete_run(run['run_id'])
            return {'task_id': task_id, 'deleted_runs': len(runs)}

    def delete_run(self, run_id):
        with self.lock, self.scene_guard():
            run = self.queries.run(run_id)
            if run['status'] == 'RUNNING' or (self.executing() and self.session_run_id == run_id):
                raise TaskError('RUN_BUSY', '请先结束正在执行的步骤，再删除执行')
            if self.session_run_id == run_id:
                if self.has_context_recordings():
                    raise TaskError('CONTEXT_RECORDING_PENDING', '请先处理未保存录制，再删除运行')
                self._stop_worker()
            self.writes.delete_run_record(run_id)
            return {'deleted': run_id}

    def restart(self, run_id, command_id, target_step_id, start_step_id=None):
        with self.lock:
            self.assert_scene_idle()
            if self.has_context_recordings():
                raise TaskError('CONTEXT_RECORDING_PENDING', '请先处理未保存录制，再重新运行')
            if self.leases.has_command_receipt(command_id):
                definition = json.loads(self.queries.run(run_id)['definition_json'])
                structured = not is_linear_flow(definition['flow'])
                return self.start(run_id, command_id, mode='UNTIL', target_step_id=target_step_id, start_step_id=None if structured else start_step_id, _restart_origin=start_step_id or '$root')
            with self.scene_guard():
                run = self.queries.run(run_id)
                frozen_flow = json.loads(run["definition_json"])["flow"]
                controlled = not is_linear_flow(frozen_flow)
                if run['mode'] != 'EXECUTION' or run['status'] == 'RUNNING' or self.executing():
                    raise TaskError('RUN_BUSY', '请先暂停或结束正在执行的步骤')
                if run['definition_hash'] != self.tasks.definition_hash(run['task_id']):
                    raise TaskError('RUN_CONFIG_CHANGED')
                if json.loads(run['request_json']).get('environment_hash') != fingerprint(self.environments.environment(run['environment_id'])):
                    raise TaskError('ENVIRONMENT_CHANGED')
                if json.loads(run['plugin_versions_json']) != self.registry.versions:
                    raise TaskError('PLUGIN_VERSION_MISMATCH')
                if any(s['validation_state'] != 'VALIDATED' for s in self.steps.steps(run['task_id'])):
                    raise TaskError('STEP_NOT_VALIDATED')
                if target_step_id not in {s['step_id'] for s in self.steps.steps(run['task_id'])}:
                    raise TaskError('TARGET_INVALID')
                if self.queries.has_unresolved_attempts(run_id):
                    raise TaskError('RECONCILIATION_REQUIRED')
                if controlled and start_step_id is not None:
                    self.flow_runs.restart_from(run_id, start_step_id)
                    self.writes.restore_prefill_inputs(run_id)
                elif start_step_id is not None:
                    ids = [step['step_id'] for step in self.steps.steps(run['task_id'])]
                    if start_step_id not in ids or ids.index(start_step_id) > ids.index(target_step_id):
                        raise TaskError('TARGET_INVALID')
                    for sid in ids[:ids.index(start_step_id)]:
                        if not self.queries.has_successful_attempt(run_id, sid):
                            raise TaskError('TARGET_INVALID', '请从前面尚未完成的步骤开始')
                else:
                    self._stop_worker()
                self.leases.release_lease(run_id)
                if not controlled or start_step_id is None:
                    self.writes.reset_run_results(run_id, from_step_id=start_step_id)
            return self.start(run_id, command_id, mode='UNTIL', target_step_id=target_step_id, start_step_id=None if controlled else start_step_id, _restart_origin=start_step_id or '$root')

    def reconcile(self, attempt_id, decision, evidence, command_id):
        if decision not in {"not_completed", "completed"}:
            raise TaskError("RECONCILIATION_INVALID")
        evidence = evidence or {}
        a = self.queries.attempt(attempt_id)
        with self.lock:

            def apply():
                run = self.queries.run(a["run_id"])
                if run["status"] not in {"INTERRUPTED", "FAILED"}:
                    raise TaskError("RUN_STATE_INVALID")
                current = self.queries.attempt(attempt_id)
                if not current["valid"] or (
                    current["status"] != "UNKNOWN"
                    and not (
                        current["status"] == "FAILED"
                        and current["effect_state"] in {"SUCCEEDED", "UNKNOWN"}
                    )
                ):
                    raise TaskError("RECONCILIATION_INVALID")
                from taskweave.infrastructure.privacy import redact

                self.writes.update_attempt_reconciliation(
                    attempt_id,
                    "SUCCEEDED" if decision == "completed" else "FAILED",
                    "SUCCEEDED" if decision == "completed" else "NOT_STARTED",
                    dumps(redact({"decision": decision, "evidence": evidence})),
                    now() if decision == "completed" else None,
                )
                if not self.queries.has_unresolved_attempts(a["run_id"]):
                    self.writes.set_run_status(a["run_id"], "PAUSED")
                return {"attempt_id": attempt_id, "decision": decision}

            return self._receipt(
                command_id,
                a["run_id"],
                {
                    "operation": "reconcile",
                    "attempt_id": attempt_id,
                    "decision": decision,
                    "evidence": evidence,
                },
                apply,
            )

    @staticmethod
    def missing_inputs(schema, values):
        return [key for key in schema.get('required', [])
                if key not in values or values[key] is None or values[key] == '']

    def effective_inputs(self, run, step):
        from taskweave.core.validation import automatic_inputs
        environment, _ = self.environments.environment(run['environment_id'])
        schema = json.loads(self.tasks.task(run['task_id'])['input_schema_json'])
        task = {key: spec['default'] for key, spec in schema.get('properties', {}).items() if 'default' in spec}
        task.update(json.loads(run['inputs_json']))
        request = json.loads(run['request_json'])
        values = (json.loads(run['inputs_json']) if run['mode'] == 'TRIAL' and not request.get('flow_trial')
                  else resolve(step['bindings'], task, environment,
                      lambda sid, output: self.results.read_output(run['run_id'], sid, output, self.registry)))
        values.update(request.get('step_inputs', {}).get(step['step_id'], {}))
        return automatic_inputs(step['input_schema'], environment, task, values,
            task_overrides={**request.get('initial_inputs', {}), **request.get('provided_task_inputs', {})})

    def wait_for_inputs(self, run, scope, step, schema, values, missing, execution_path=None):
        editable = {key: spec for key, spec in schema.get('properties', {}).items()
                    if scope == 'task' or key not in step['bindings']}
        waiting = {'id': uid(), 'scope': scope, 'step_id': step['step_id'],
            'schema': {**schema, 'properties': editable,
                       'required': [key for key in schema.get('required', []) if key in editable]},
            'values': {key: values[key] for key in editable if key in values}, 'missing': missing}
        if execution_path is not None:
            waiting['execution_path'] = execution_path
        with self.lock:
            request = json.loads(self.queries.run(run['run_id'])['request_json'])
            request['waiting_input'] = waiting
            self.writes.update_run_request(run['run_id'], dumps(request))
        self.events.event(run['run_id'], 'InputRequested', {'scope': scope, 'step_id': step['step_id'], 'missing': missing})
        self._done(run['run_id'], 'PAUSED')

    def save_prefills(self, run_id, command_id, inputs, step_inputs):
        with self.lock:
            def apply():
                run = self.queries.run(run_id)
                if run['mode'] != 'EXECUTION' or run['status'] in {'CANCELLED', 'DELETING'}:
                    raise TaskError('RUN_STATE_INVALID')
                if run['definition_hash'] != self.tasks.definition_hash(run['task_id']):
                    raise TaskError('RUN_CONFIG_CHANGED')
                schema = json.loads(self.tasks.task(run['task_id'])['input_schema_json'])
                if not isinstance(inputs, dict) or set(inputs) - set(schema.get('properties', {})):
                    raise TaskError('INPUT_INVALID')
                validate(inputs, {**schema, 'required': []})
                supplied = self.writes.normalize_step_inputs(run['task_id'], step_inputs)
                request = json.loads(run['request_json'])
                # Replace editable prefills; pause-time inputs remain temporary.
                request.pop('provided_task_inputs', None)
                request['initial_inputs'] = inputs
                request['initial_step_inputs'] = supplied
                request['step_inputs'] = supplied
                request.pop('instance_inputs', None)
                request.pop('waiting_input', None)
                environment, _ = self.environments.environment(run['environment_id'])
                effective = {**{k: v for k, v in environment.items() if k in schema.get('properties', {})},
                             **{k: v['default'] for k, v in schema.get('properties', {}).items() if 'default' in v}, **inputs}
                self.writes.provide_run_inputs(run_id, dumps(effective), dumps(redact(effective)),
                    dumps(request), uid(), dumps({'operation': 'prefills.save', 'keys': list(inputs)}), now())
                return {'run_id': run_id, 'status': run['status']}
            return self._receipt(command_id, run_id,
                {'operation': 'prefills.save', 'inputs': inputs, 'step_inputs': step_inputs}, apply)

    def provide_inputs(self, run_id, command_id, inputs, step_inputs=None, *, expected_input_id=None):
        with self.lock:
            def apply():
                run = self.queries.run(run_id)
                request = json.loads(run['request_json'])
                waiting = request.get('waiting_input')
                if run['status'] != 'PAUSED' or not waiting or self.executing():
                    raise TaskError('RUN_STATE_INVALID')
                if expected_input_id is not None and waiting.get('id') != expected_input_id:
                    raise TaskError('INPUT_REQUEST_STALE', '补参请求已变化，请重新打开补参窗口')
                if set(inputs) - set(waiting['schema'].get('properties', {})):
                    raise TaskError('INPUT_INVALID', '仅能填写当前请求的参数')
                values = {**waiting['values'], **inputs}
                if self.missing_inputs(waiting['schema'], values):
                    raise TaskError('INPUT_REQUIRED', '请填写必填参数')
                validate(values, {**waiting['schema'], 'additionalProperties': True})
                if waiting['scope'] == 'task':
                    request.setdefault('provided_task_inputs', {}).update(inputs)
                    task_values = {**json.loads(run['inputs_json']), **inputs}
                    task_inputs_json = dumps(task_values)
                    input_summary_json = dumps(redact(task_values))
                else:
                    if waiting.get('execution_path'):
                        request.setdefault('instance_inputs', {}).setdefault(waiting['execution_path'], {}).update(inputs)
                    else:
                        request.setdefault('step_inputs', {}).setdefault(waiting['step_id'], {}).update(inputs)
                    task_inputs_json = input_summary_json = None
                if step_inputs is not None:
                    if waiting['scope'] != 'task' or set(step_inputs) != {waiting['step_id']}:
                        raise TaskError('INPUT_INVALID')
                    normalized = self.writes.normalize_step_inputs(run['task_id'], step_inputs)
                    for sid, supplied in normalized.items():
                        request.setdefault('step_inputs', {}).setdefault(sid, {}).update(supplied)
                request.pop('waiting_input', None)
                self.writes.provide_run_inputs(
                    run_id, task_inputs_json, input_summary_json, dumps(request),
                    uid(), dumps({'scope': waiting['scope'], 'step_id': waiting['step_id'], 'keys': list(inputs)}), now(),
                )
                return {'run_id': run_id, 'status': 'PAUSED'}
            return self._receipt(command_id, run_id, {'operation': 'inputs', 'inputs': inputs,
                **({'step_inputs': step_inputs} if step_inputs is not None else {}),
                **({'expected_input_id': expected_input_id} if expected_input_id is not None else {})}, apply)

    def _drive_scene(self, run_id, mode, target):
        try:
            self._drive(run_id, mode, target)
        finally:
            self.transport.release()
            self._finished_thread = threading.current_thread()
            self._signal_available(run_id)

    def _drive(self, run_id, mode, target):
        try:
            run = self.queries.run(run_id)
            frozen_flow = json.loads(run["definition_json"])["flow"]
            if (self.flow_runs is not None and not is_linear_flow(frozen_flow)
                    and (run["mode"] != "TRIAL" or json.loads(run["request_json"]).get("flow_trial"))):
                from taskweave.infrastructure.flow_runner import FlowRunner
                FlowRunner(self).drive(run_id, mode, target)
                return
            steps = self.steps.steps(run["task_id"])
            if run["trial_step_id"]:
                if json.loads(run['request_json']).get('flow_trial'):
                    steps = steps[:next(i for i, s in enumerate(steps) if s['step_id'] == run['trial_step_id']) + 1]
                else:
                    steps = [s for s in steps if s["step_id"] == run["trial_step_id"]]
            start_step_id = json.loads(run['request_json']).get('last_command', {}).get('from')
            if start_step_id:
                ids = [step['step_id'] for step in steps]
                if start_step_id not in ids:
                    raise TaskError('TARGET_INVALID')
                steps = steps[ids.index(start_step_id):]
            task_schema = json.loads(self.tasks.task(run['task_id'])['input_schema_json'])
            task_values = json.loads(run['inputs_json'])
            missing = self.missing_inputs(task_schema, task_values)
            if missing and (run['mode'] == 'EXECUTION' or json.loads(run['request_json']).get('flow_trial') or steps[0]['position'] == 0):
                self.wait_for_inputs(run, 'task', steps[0], task_schema, task_values, missing)
                return
            completed_step = False
            for position, step in enumerate(steps):
                latest = self.queries.latest_attempt(run_id, step["step_id"])
                if latest and latest["status"] == "SUCCEEDED":
                    if mode == "UNTIL" and step["step_id"] == target:
                        break
                    continue
                if self.cancel.is_set():
                    self._done(run_id, "CANCELLED")
                    return
                if (
                    position
                    and (run["mode"] != "TRIAL" or json.loads(run["request_json"]).get("flow_trial"))
                    and not self._wait_interval(run_id, step, steps[position - 1], after_step=completed_step)
                ):
                    return
                if self.cancel.is_set() or (position and self.pause_requested.is_set()) or (
                    completed_step and self.single_step_enabled(run_id)
                ):
                    self._done(
                        run_id, "CANCELLED" if self.cancel.is_set() else "PAUSED"
                    )
                    return
                run = self.queries.run(run_id)
                try:
                    effective = self.effective_inputs(run, step)
                except TaskError:
                    effective = None  # Let the normal attempt report invalid dependencies.
                missing = [key for key in self.missing_inputs(step['input_schema'], effective) if key not in step['bindings']] if effective is not None else []
                if missing:
                    self.wait_for_inputs(run, 'step', step, step['input_schema'], effective, missing)
                    return
                if not self._attempt(run, step, after_step=completed_step):
                    return
                completed_step = True
                if self.cancel.is_set():
                    self._done(run_id, "CANCELLED")
                    return
                if (
                    self.pause_requested.is_set()
                    or mode == "NEXT"
                    or self.single_step_enabled(run_id)
                    or (mode == "UNTIL" and step["step_id"] == target)
                ):
                    break
            complete = all(
                self.queries.has_successful_attempt(run_id, s["step_id"])
                for s in steps
            )
            self._done(run_id, "SUCCEEDED" if complete else "PAUSED")
        except Exception as exc:
            self.events.event(
                run_id,
                "CoordinatorError",
                {"code": getattr(exc, "code", type(exc).__name__)},
            )
            for a in self.queries.attempts_with_status(run_id, "RUNNING"):
                refs = self.results.receipt(a)
                if refs is not None:
                    try:
                        self.writes.finish_attempt(a["attempt_id"], refs)
                        continue
                    except Exception:
                        pass  # Leave durable RUNNING evidence for restart reconciliation.
                else:
                    self.writes.mark_attempt_unknown(a["attempt_id"], "COORDINATOR_ERROR", None)
            self._done(run_id, "INTERRUPTED")
            self._stop_worker(force=True)

    def _wait_interval(self, run_id, step, previous, *, after_step=False):
        seconds = step.get("delay_after_previous_seconds", 0)
        if not seconds:
            self.writes.clear_waiting_step(run_id)
            return True
        attempt = self.queries.latest_attempt(run_id, previous["step_id"])
        if attempt is None:
            raise TaskError("NOT_FOUND")
        if attempt["status"] != "SUCCEEDED" or not attempt["finished_at"]:
            raise TaskError("PREVIOUS_STEP_NOT_SUCCEEDED")
        deadline = datetime.fromisoformat(attempt["finished_at"]) + timedelta(
            seconds=seconds
        )
        self.writes.set_waiting_step(run_id, step["step_id"], deadline.isoformat())
        heartbeat = 0
        while datetime.now(timezone.utc) < deadline:
            if self.cancel.is_set():
                self._done(run_id, "CANCELLED")
                return False
            if self.pause_requested.is_set() or self.closing or (after_step and self.single_step_enabled(run_id)):
                self._done(run_id, "PAUSED")
                return False
            if time.monotonic() >= heartbeat:
                self.leases.heartbeat(run_id, now())
                heartbeat = time.monotonic() + 1
            self.cancel.wait(0.05)
        self.writes.clear_waiting_step(run_id)
        return True

    def _attempt(self, run, step, execution_path=None, input_resolver=None, *, execution_slot_reserved=False, after_step=False):
        capacity = self.execution_capacity
        if capacity is not None and not execution_slot_reserved:
            while not capacity.try_acquire():
                if (
                    self.cancel.is_set() or self.pause_requested.is_set() or self.closing
                    or (after_step and self.single_step_enabled(run["run_id"]))
                ):
                    self._done(run["run_id"], "CANCELLED" if self.cancel.is_set() else "PAUSED")
                    return False
                self.leases.heartbeat(run["run_id"], now())
                self.cancel.wait(0.05)
        try:
            if after_step and self.single_step_enabled(run["run_id"]):
                self._done(run["run_id"], "CANCELLED" if self.cancel.is_set() else "PAUSED")
                return False
            return self._execute_attempt(run, step, execution_path, input_resolver)
        finally:
            if capacity is not None:
                capacity.release()

    def _execute_attempt(self, run, step, execution_path=None, input_resolver=None):
        run_id = run["run_id"]
        attempt_id = uid()
        self.writes.create_attempt(attempt_id, run["task_id"], run_id, step["step_id"], step["content_hash"], now(), execution_path=execution_path)
        try:
            self.registry.check(step)
            environment, secret_refs = self.environments.environment(run["environment_id"])
            inputs = (input_resolver(self.queries.run(run_id), step)
                      if input_resolver is not None else self.effective_inputs(self.queries.run(run_id), step))
            validate(inputs, step["input_schema"])
        except TaskError as exc:
            self._fail(attempt_id, run_id, exc.code, "resolve", "NOT_STARTED", str(exc))
            return False
        self.writes.set_attempt_input_summary(attempt_id, dumps(redact(inputs)))
        # First writers otherwise race on an existing, not-yet-initialized SQLite file.
        # Prepare the shared task store before any independently spawned worker can write.
        with _RESULT_INITIALIZATION_LOCK:
            initialize(self.task_data_root / valid_id(run["task_id"]) / "data.db", "task-data")
        self._worker()
        if execution_path is not None:
            self.context_paths[step["step_id"]] = execution_path
            self.context_step_id = step["step_id"]
        task_schema = json.loads(self.tasks.task(run['task_id'])['input_schema_json'])
        task_parameters = {key: spec['default'] for key, spec in task_schema.get('properties', {}).items() if 'default' in spec}
        task_parameters.update({key: value for key, value in json.loads(run['inputs_json']).items()
                                if key in task_schema.get('properties', {})})
        self.transport.send(
            {
            "kind": "execute",
            "scope": {
                "task_id": run["task_id"],
                "run_id": run_id,
                "step_id": step["step_id"],
                "attempt_id": attempt_id,
                "execution_path": execution_path,
            },
            "step": step,
            "inputs": inputs,
            "environment": environment,
            "secret_refs": secret_refs,
            "task_parameters": task_parameters,
        }
        )
        deadline = time.monotonic() + step["timeout_ms"] / 1000
        last_heartbeat = time.monotonic()
        timed_out = False
        while True:
            if self.transport.poll(0.05):
                try:
                    event = self.transport.receive()
                except (EOFError, OSError):
                    break
                if event["attempt_id"] != attempt_id:
                    continue
                last_heartbeat = time.monotonic()
                kind, payload = event["kind"], event["payload"]
                if kind == "Heartbeat":
                    self.leases.heartbeat(run_id, now())
                    continue
                self.events.event(run_id, kind, payload, attempt_id, event["event_id"])
                if kind == "AttemptCompleted":
                    self.writes.finish_attempt(attempt_id, payload["refs"])
                    return True
                if kind == "AttemptFailed":
                    self.writes.register_refs(attempt_id, payload.get("refs", []))
                    if (
                        payload["code"] == "CANCELLED"
                        and payload["effect_state"] == "NOT_STARTED"
                    ):
                        self.writes.mark_attempt_cancelled(attempt_id, now())
                        self._done(run_id, "CANCELLED")
                        return False
                    self._fail(
                        attempt_id,
                        run_id,
                        payload["code"],
                        payload["phase"],
                        payload["effect_state"],
                        payload["message"],
                    )
                    return False
            if not self.process.is_alive():
                break
            if time.monotonic() > deadline or time.monotonic() - last_heartbeat > 10:
                if not timed_out:
                    self.cancel.set()
                    deadline = time.monotonic() + 1
                    last_heartbeat = time.monotonic()
                    timed_out = True
                else:
                    break
        self._stop_worker(force=True)
        a = self.queries.attempt(attempt_id)
        refs = self.results.receipt(a)
        if refs is not None:
            self.writes.finish_attempt(attempt_id, refs)
            self._done(run_id, "INTERRUPTED")
        else:
            self.writes.mark_attempt_unknown(
                attempt_id, "WORKER_TIMEOUT" if timed_out else "WORKER_LOST", "execute", now()
            )
            self._done(run_id, "INTERRUPTED")
        return False

    def _fail(self, attempt_id, run_id, code, phase, effect, message):
        self.writes.mark_attempt_failed(attempt_id, effect, code, phase, message[:4096], now())
        self._done(run_id, "FAILED")

    def describe_run(self, run_id):
        with self.lock:
            run = self.queries.run_details(run_id)
            retained = self.session_run_id == run_id and self.process is not None and self.process.is_alive()
            leased = bool(self.leases.runtime_lease(run_id))
            run['can_end'] = run['status'] != 'CANCELLED' and (retained or leased)
            return run

    def _retained_branch_contexts(self, run_id):
        """Bind a live owner to each step's current occurrence, including its next pending action."""
        from taskweave.core.flow_machine import action_cursor, pending_actions
        retained = {owner: (worker, dict(worker.context_paths))
                    for owner, worker in list(self.branch_workers.items())
                    if worker.session_run_id == run_id and worker.process and worker.process.is_alive()
                    and worker.context_session_id == worker.transport.session_id}
        cursor = self.flow_runs.cursor(run_id) if self.flow_runs is not None else None
        if cursor is not None:
            for action in pending_actions(cursor):
                owner = action_cursor(cursor, action["execution_path"]).get("resource_path", "/")
                if owner in retained:
                    retained[owner][1][action["step_id"]] = action["execution_path"]
        return retained

    def _branch_context_owner(self, run_id, step_id, execution_path, expected_session_id):
        candidates = [(worker, paths[step_id]) for worker, paths in self._retained_branch_contexts(run_id).values()
                      if step_id in paths]
        if expected_session_id:
            candidates = [(worker, path) for worker, path in candidates if worker.context_session_id == expected_session_id]
            if not candidates:
                raise TaskError("CONTEXT_SESSION_CHANGED", "资源实例已结束或变化，请刷新后重新选择")
        if execution_path is None:
            paths = {attempt["execution_path"] for attempt in self.queries.run_details(run_id)["attempts"]
                     if attempt["step_id"] == step_id and attempt["valid"]}
            paths.update(path for _, path in candidates)
            if len(paths) > 1:
                raise TaskError("FLOW_INSTANCE_REQUIRED", "请选择当前步骤的具体执行路径")
        if execution_path is not None:
            candidates = [(worker, path) for worker, path in candidates if path == execution_path]
        if not candidates:
            code = "CONTEXT_SESSION_CHANGED" if expected_session_id or execution_path is not None else "SESSION_NOT_AVAILABLE"
            raise TaskError(code, "采集路径或资源实例已结束或变化，请刷新后重新选择")
        if len(candidates) != 1:
            raise TaskError("FLOW_INSTANCE_REQUIRED", "请选择当前步骤的具体执行路径")
        return candidates[0]

    def context_sessions(self, task_id):
        with self.lock:
            if not self.session_run_id:
                return []
            run = self.queries.run(self.session_run_id)
            if run['task_id'] != task_id or run['status'] not in {'PAUSED', 'FAILED', 'INTERRUPTED', 'SUCCEEDED'} or self.executing():
                return []
            if self.branch_workers:
                details = self.queries.run_details(run['run_id'])
                return [{**details, "session_id": worker.context_session_id, "resource_path": owner,
                         "step_id": worker.context_step_id,
                         "execution_path": paths.get(worker.context_step_id),
                         "execution_paths": [{"step_id": sid, "execution_path": path} for sid, path in paths.items()]}
                        for owner, (worker, paths) in self._retained_branch_contexts(run['run_id']).items()]
            if (not self.process or not self.process.is_alive()
                    or self.context_session_id != self.transport.session_id):
                return []
            return [{**self.queries.run_details(run['run_id']), 'session_id': self.context_session_id,
                     'step_id': self.context_step_id,
                     'execution_paths': [{'step_id': sid, 'execution_path': path}
                                         for sid, path in self.context_paths.items()]}]

    def collect_context(self, run_id, step_id, provider_id, request=None, expected_session_id=None, include_view=True, execution_path=None):
        return self._observe_context(run_id, step_id, provider_id, request, expected_session_id=expected_session_id,
                                     include_view=include_view, execution_path=execution_path)

    def record_context(self, run_id, step_id, provider_id, operation, *, recording_id=None,
                       after=0, through=None, limit=100, request=None,
                       expected_session_id=None, include_view=True, execution_path=None):
        from taskweave.core.context_recording import recording_command
        command = recording_command(operation, recording_id=recording_id, after=after,
                                    through=through, limit=limit)
        if operation != 'start' and not expected_session_id:
            raise TaskError('CONTEXT_SESSION_CHANGED', '录制命令必须核对原运行实例')
        return self._observe_context(run_id, step_id, provider_id, request,
            expected_session_id=expected_session_id, include_view=include_view, recording=command,
            execution_path=execution_path)

    def context_targets(self, run_id, step_id, provider_id, request=None, execution_path=None, expected_session_id=None):
        return self._observe_context(run_id, step_id, provider_id, request, targets=True,
                                     execution_path=execution_path, expected_session_id=expected_session_id)

    def _observe_context(self, run_id, step_id, provider_id, request=None, targets=False, expected_session_id=None, include_view=True, recording=None, execution_path=None):
        if not self.lock.acquire(blocking=False):
            raise TaskError("CONTEXT_SESSION_BUSY", "该实例正在执行或采集上下文")
        claimed = False
        try:
            self.transport.claim('context:' + run_id)
            claimed = True
            run = self.queries.run(run_id)
            step = self.steps.step(step_id)
            if (
                run["status"] not in {"PAUSED", "FAILED", "INTERRUPTED", "SUCCEEDED"}
                or step["task_id"] != run["task_id"]
            ):
                raise TaskError("CONTEXT_RUN_STATE_INVALID")
            if self.executing():
                raise TaskError("RUN_BUSY")
            if self.branch_workers:
                worker, path = self._branch_context_owner(run_id, step_id, execution_path, expected_session_id)
                try:
                    result = worker._observe_context(run_id, step_id, provider_id, request,
                        targets=targets, expected_session_id=expected_session_id, include_view=include_view,
                        recording=recording, execution_path=path)
                except TaskError as exc:
                    if exc.code == "CONTEXT_TIMEOUT":
                        self._done(run_id, "INTERRUPTED")
                    raise
                return {**result, "session_id": worker.context_session_id,
                        "execution_path": path, "resource_path": worker.resource_path}
            retained = self.session_run_id == run_id and self.process is not None and self.process.is_alive()
            if expected_session_id and (not retained or self.context_session_id != expected_session_id
                                        or self.transport.session_id != expected_session_id):
                raise TaskError("CONTEXT_SESSION_CHANGED", "采集实例已结束或变化，请刷新后重新选择")
            if targets and not retained:
                return {"session_id": None, "targets": []}
            if self.session_run_id != run_id or not self.process or not self.process.is_alive():
                raise TaskError(
                    "SESSION_NOT_AVAILABLE",
                    "Browser resources were lost; restart in an explicit trial",
                )
            if recording is not None:
                key = (step_id, provider_id, recording.recording_id)
                if recording.operation == 'start' and len(self.context_recordings) >= 16:
                    raise TaskError('CONTEXT_RECORDING_PENDING')
                if (recording.operation != 'start' and key not in self.context_recordings
                        and not (recording.operation == 'ack' and key in self.context_recording_delivered)):
                    raise TaskError('CONTEXT_RECORDING_UNAVAILABLE')
                if recording.operation == 'ack' and recording.through > self.context_recording_delivered.get(key, 0):
                    raise TaskError('CONTEXT_RECORDING_REQUEST_INVALID', '不能确认未读取证据')
                if recording.operation != 'start':
                    # Only the already-owned recording keeps its original
                    # provider authority. New sessions use the edited step.
                    step = {**step, 'capabilities': self.context_recording_capabilities[key]}
            environment, secret_refs = self.environments.environment(run["environment_id"])
            request_id = uid()
            self.transport.send(
                {
                "kind": "context_record" if recording is not None else "context_targets" if targets else "context",
                **({"recording": asdict(recording)} if recording is not None else {}),
                "provider_id": provider_id,
                "request": request or {},
                "include_view": include_view,
                "scope": {
                    "task_id": run["task_id"],
                    "run_id": run_id,
                    "step_id": step_id,
                    "attempt_id": request_id,
                    "execution_path": execution_path,
                },
                "step": step,
                "inputs": {},
                "environment": environment,
                "secret_refs": secret_refs,
                "task_parameters": json.loads(run["inputs_json"]),
            }
            )
            deadline = time.monotonic() + (60 if recording is not None else 30)
            while time.monotonic() < deadline:
                if self.transport.poll(0.1):
                    event = self.transport.receive()
                    if event["attempt_id"] != request_id:
                        continue
                    if event['kind'] == 'ContextRecordingCompleted':
                        result = event['payload']
                        key = (step_id, provider_id, result['recording_id'])
                        if recording.operation == 'start':
                            self.context_recordings.add(key)
                            self.context_recording_delivered[key] = 0
                            self.context_recording_capabilities[key] = list(step['capabilities'])
                            for previous in list(self.context_recording_delivered):
                                if len(self.context_recording_delivered) <= 64: break
                                if previous not in self.context_recordings:
                                    del self.context_recording_delivered[previous]
                                    self.context_recording_capabilities.pop(previous, None)
                        elif recording.operation == 'read':
                            self.context_recording_delivered[key] = max(self.context_recording_delivered.get(key, 0), result['cursor'])
                        elif result['state'] == 'DISCARDED' or (recording.operation == 'ack'
                                and result['state'] == 'STOPPED' and result['available_after'] == result['cursor']):
                            self.context_recordings.discard(key)
                            if result['state'] == 'DISCARDED':
                                self.context_recording_delivered.pop(key, None)
                                self.context_recording_capabilities.pop(key, None)
                        return {**result, 'session_id': self.context_session_id}
                    if event["kind"] == "ContextCompleted":
                        return event["payload"]
                    if event["kind"] == "ContextTargetsCompleted":
                        return {"session_id": self.context_session_id, "targets": event["payload"]["targets"]}
                    if event["kind"] == "AttemptFailed":
                        raise TaskError(
                            event["payload"]["code"], event["payload"]["message"]
                        )
                if not self.process.is_alive():
                    break
            self._stop_worker(force=True)
            self._done(run_id, "INTERRUPTED")
            raise TaskError("CONTEXT_TIMEOUT")
        finally:
            if claimed:
                self.transport.release()
            self.lock.release()
            if claimed:
                self._signal_available(run_id)

    def wait(self, run_id, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.queries.run(run_id)["status"] != "RUNNING":
                if self.thread:
                    self.thread.join(3)
                return self.queries.run_details(run_id)
            time.sleep(0.02)
        raise TaskError("WAIT_TIMEOUT")

    def close(self, *, preserve_borrowed_scene=False):
        owned_run = self.session_run_id
        with self.lock:
            if preserve_borrowed_scene and self.borrowed_scene:
                self.transport = WorkerTransport(self.home, self.factory)
                self.cancel = self.transport.cancel
                self.context_recordings = set()
                self.context_recording_delivered = {}
                self.context_recording_capabilities = {}
            self.closing = True
            self.pause_requested.set()
            self.cancel.set()
            for worker in list(self.branch_workers.values()):
                worker.cancel.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(2)
            if self.thread.is_alive() and self.process and self.process.is_alive():
                self.transport.terminate()
                self.thread.join(5)
        self._stop_worker()
        if not (self.thread and self.thread.is_alive()):
            if owned_run:
                self.leases.release_lease(owned_run)
