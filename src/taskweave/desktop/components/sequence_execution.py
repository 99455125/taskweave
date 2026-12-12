"""Shared combination detail and lifecycle controls for execution and debugging."""
import json
from uuid import uuid4
from nicegui import ui
from taskweave.core.validation import TaskError
from taskweave.infrastructure.privacy import redact
from taskweave.core.task_flow import is_linear_flow
from taskweave.desktop.components.execution_details import (
    STATUS, local_run_time, render_execution_canvas, round_label, short_run_id,
)
from taskweave.desktop.components.flow_tree import FlowTree
from taskweave.desktop.components.result_viewer import ResultViewer, document_text
from taskweave.desktop.display import step_names
from taskweave.presentation.execution_paths import ExecutionPaths

LABELS = {"READY": "就绪", "RUNNING": "执行中", "WAITING_INPUT": "等待输入",
          "WAITING_CONFIRMATION": "待确认任务", "PAUSED": "已暂停", "BLOCKED": "需要处理", "SUCCEEDED": "成功",
          "CANCELLED": "已取消", "DELETING": "清理中", "PENDING": "待执行"}


class SequenceExecution:
    def __init__(self, controller, button, refresh, *, identity, tasks=None, environments=None,
                 trial=False, on_deleted=None, path_scopes=None, replay=None, edit_mapping=None, open_task=None):
        self.controller, self.button, self.refresh_progress = controller, button, refresh
        self.identity = identity
        self.origin = identity()
        self.tasks, self.environments = tasks or [], environments or []
        self.trial, self.on_deleted = trial, on_deleted
        self.path_scopes = {} if path_scopes is None else path_scopes
        self.replay, self.edit_mapping, self.open_task = replay, edit_mapping, open_task
        self.call_labels = {}

    def _task_name(self, task_id):
        return next((task['name'] for task in self.tasks if task['task_id'] == task_id), '已删除任务')

    async def render(self, run):
        with ui.column().classes('tw-panel tw-sequence-execution-detail w-full gap-4'):
            ui.label(run['snapshot']['name']).classes('text-xl font-semibold')
            label = "逐任务调试" if run["snapshot"].get("guided") else ("组合调试" if self.trial else "组合执行")
            ui.label(f'{label} · #{short_run_id(run["sequence_run_id"])}').classes("text-sm text-gray-500")
            ui.label('状态：' + LABELS.get(run['status'], run['status']))
            if run.get('error_code'):
                ui.label('原因：' + run['error_code']).classes('text-red-700')
            await self._run_controls(run)
            if run["snapshot"].get("guided"):
                visits = [dict(member, step_id=member["node_id"], valid=True)
                          for member in run["nodes"] if member["status"] != "PENDING"]
                self.call_labels = ExecutionPaths(run["snapshot"]["flow"], dict(run, attempts=visits)).call_labels
                self.render_trial_handoffs(run)
            self.render_progress(run)
            for label, icon, field in [('组合输入', 'input', 'inputs'), ('执行时编排快照', 'code', 'snapshot')]:
                with ui.expansion(label, icon=icon).classes('w-full') as expansion:
                    host = ui.column().classes('w-full')
                async def reveal(event, container=host, key=field):
                    if not event.value or container.is_deleted or container.default_slot.children:
                        return
                    value = await self.controller.call('sequence.run.get',
                        sequence_run_id=run['sequence_run_id'], projection=key)
                    if self.identity() == self.origin and not container.is_deleted and not container.default_slot.children:
                        with container:
                            ui.code(document_text(redact(value[key])), language='json').classes('w-full')
                expansion.on_value_change(reveal)

    def render_trial_handoffs(self, run):
        waiting = [member for member in run["nodes"] if member["status"] == "WAITING_CONFIRMATION"]
        failed = [member for member in run["nodes"] if member["status"] == "BLOCKED" and not member["run_id"]]
        if waiting and run["status"] not in {"SUCCEEDED", "CANCELLED", "DELETING"} and not run.get("stop_intent"):
            with ui.card().classes("tw-run-progress-card w-full gap-2"):
                ui.label("确认下一批任务").classes("text-lg font-semibold")
                for member in waiting:
                    ui.label(f'{self._task_name(member["task_id"])} · {self._path_label(member)}')
                self.button("检查输入并继续", lambda: self.show_handoffs(run, waiting), primary=True)
        for member in failed:
            self.button(f'检查 {self._task_name(member["task_id"])} 的输入交接',
                        lambda item=member: self.show_handoffs(run, [item]), flat=True)
        if self.replay is not None:
            self.button("用当前版本重新调试", lambda: self.replay(run["sequence_run_id"]), flat=True)

    def _path_label(self, member):
        path = member["execution_path"]
        return self.call_labels.get(path, round_label(path))

    def _source_label(self, run, source):
        kind = source.get("kind")
        labels = {"literal": "固定值", "manual": "启动时填写", "sequence": "组合启动输入",
                  "loop": "循环变量", "branch": "分支公共输出"}
        name = labels.get(kind, "任务默认值或环境")
        if kind == "output":
            node = next((item for item in run["snapshot"]["nodes"] if item["node_id"] == source["node_id"]), None)
            name = self._task_name(node["task_id"]) if node else "上游任务"
            name += f' · 输出 {source["output"]}'
        return " · ".join(part for part in (name, source.get("field"), source.get("pointer"),
                                            source.get("item_pointer")) if part)

    def _handoff_fields(self, run, values, mappings):
        for field, value in values.items():
            with ui.row().classes("w-full items-center justify-between"):
                ui.label(field).classes("font-medium")
                ui.label(self._source_label(run, mappings.get(field, {}))).classes("text-sm text-gray-500")
            ui.code(document_text(value), language="json").classes("w-full max-h-36 overflow-auto")

    async def show_handoffs(self, run, members):
        owner = run["sequence_run_id"]
        evidence = []
        for member in members:
            detail = await self.controller.call("sequence.run.get", sequence_run_id=owner,
                                                projection="handoff", execution_path=member["execution_path"])
            if self.identity() != self.origin:
                return
            evidence.append((member, detail))
        pending = [member["execution_path"] for member, detail in evidence
                   if detail["status"] == "WAITING_CONFIRMATION"]
        can_approve = pending and not run.get("stop_intent") and run["status"] not in {"CANCELLED", "DELETING", "SUCCEEDED"}
        with ui.dialog() as dialog, ui.card().classes("tw-panel w-full max-w-3xl gap-4"):
            ui.label("任务输入交接").classes("text-xl font-semibold")
            with ui.scroll_area().classes("w-full").style("height:min(58vh, 500px)"):
                for member, detail in evidence:
                    environment = next((item["name"] for item in self.environments
                                        if item["environment_id"] == detail["environment_id"]), None)
                    environment = environment or ("默认环境" if detail["environment_id"] is None else "环境已变更")
                    with ui.column().classes("w-full gap-2 py-3"):
                        ui.label(self._task_name(member["task_id"])).classes("font-semibold")
                        ui.label(f'{self._path_label(member)} · {environment} · 版本 {detail["revision"]}') \
                            .classes("text-sm text-gray-500")
                        issue = detail["error"]
                        if issue:
                            field = issue["field"]
                            sources = detail["step_mappings"].get(issue["step_id"], {}) if issue["step_id"] else detail["mappings"]
                            ui.label(f'{field} · {self._source_label(run, sources.get(field, {}))} · 取值失败') \
                                .classes("text-red-700")
                        elif detail["error_code"]:
                            ui.label(detail["error_code"]).classes("text-red-700")
                        if detail["inputs"]:
                            self._handoff_fields(run, detail["inputs"], detail["mappings"])
                        elif detail["run_id"]:
                            ui.label("本次未预填任务输入。").classes("text-sm text-gray-500")
                        if any(detail["step_inputs"].values()):
                            with ui.expansion("步骤预填 · 其他输入在任务运行时确定").classes("w-full"):
                                for step_id, values in detail["step_inputs"].items():
                                    if values:
                                        ui.label(detail["step_names"].get(step_id, "预填步骤")).classes("font-medium")
                                        self._handoff_fields(run, values, detail["step_mappings"][step_id])
                        if issue and self.edit_mapping is not None:
                            async def edit(item=member):
                                dialog.close()
                                await self.edit_mapping(item["node_id"])
                            self.button("前往修改输入映射", edit, flat=True)
                        if detail["run_id"] and detail["status"] != "WAITING_CONFIRMATION":
                            async def view(child=detail["run_id"]):
                                dialog.close()
                                await self.show_child(child)
                            self.button("查看本次执行结果", view, flat=True)
                        task = next((item for item in self.tasks if item["task_id"] == member["task_id"]), None)
                        if task is not None and self.open_task is not None and member["status"] == "BLOCKED":
                            async def original(item=task):
                                dialog.close()
                                await self.open_task(item)
                            self.button("打开原任务", original, flat=True)
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("关闭", on_click=dialog.close).props("flat")
                if can_approve:
                    command_id = str(uuid4())

                    async def approve():
                        if self.identity() != self.origin:
                            dialog.close()
                            return
                        await self.controller.call("sequence.trial.approve", sequence_run_id=owner,
                                                   execution_paths=pending, command_id=command_id)
                        dialog.close()
                        await self.refresh_progress({owner})
                    self.button(f"运行本批 {len(pending)} 个任务" if len(pending) > 1 else "运行此任务",
                                approve, primary=True)
        dialog.open()

    def render_progress(self, run):
        snapshot = run['snapshot']
        flow = snapshot['flow']
        nodes = [{'step_id': node['node_id'], 'name': self._task_name(node['task_id'])}
                 for node in snapshot['nodes']]
        controlled = not is_linear_flow(flow)
        # Linear runs preallocate pending calls. Only entered instances are path evidence.
        visits = [dict(member, step_id=member['node_id'], valid=True)
                  for member in run['nodes'] if member['status'] != 'PENDING']
        projection = dict(run, run_id=run['sequence_run_id'], attempts=visits)
        completed = sum(member['status'] == 'SUCCEEDED' for member in visits)

        def paint(paths, _scope):
            async def open_node(node_id):
                if self.identity() != self.origin:
                    return
                members = paths.attempts(node_id)
                if len(members) == 1 and run['snapshot'].get('guided'):
                    await self.show_handoffs(run, members)
                elif len(members) == 1 and members[0]['run_id']:
                    await self.show_child(members[0]['run_id'])
                elif members:
                    self.show_members(run, members, paths.scopes)
                else:
                    ui.notify(self._path_status(paths, node_id))

            def render_action(node, card):
                node_id = node['step_id']
                members = paths.attempts(node_id)
                status = members[-1]['status'] if members else None
                label = LABELS[status] if status else self._path_status(paths, node_id)
                if members and members[-1].get('pending_start'):
                    label = '已确认 · 等待启动'
                if len(members) > 1:
                    label = f"最近一次：{label} · {len(members)} 次调用"
                self._render_node_status(card, status, label)
                if len(members) == 1:
                    self.render_member_actions(run, members[0])
                elif members:
                    self.button('查看各次调用', lambda: open_node(node_id), flat=True)

            FlowTree(nodes, None, open_node, None, None, None, read_only=True,
                     render_action=render_action, paths=paths, action_label='子任务').render(flow)

        with ui.card().classes('tw-run-progress-card w-full'):
            with ui.row().classes('w-full justify-between items-center flex-wrap gap-2'):
                ui.label('任务进度').classes('text-lg font-semibold')
                ui.label(f'已完成 {completed} 次任务调用' if controlled else
                         f'{completed} / {len(nodes)} 已完成').classes('text-sm text-gray-500')
            if not controlled and nodes:
                ui.linear_progress(completed / len(nodes), show_value=False).props(
                    'rounded size=7px color=primary')
            render_execution_canvas(flow, projection, self.path_scopes, paint)

    @staticmethod
    def _path_status(paths, node_id):
        return {'skipped': '未命中', 'not-entered': '未进入循环'}.get(
            paths.step_marks[node_id].state, '尚未执行')

    @staticmethod
    def _render_node_status(card, status, label):
        color = {'SUCCEEDED': 'succeeded', 'RUNNING': 'running', 'FAILED': 'failed',
                 'BLOCKED': 'failed', 'UNKNOWN': 'unknown', 'WAITING_INPUT': 'unknown',
                 'WAITING_CONFIRMATION': 'awaiting'}.get(status, 'pending')
        card.classes('tw-run-flow-node is-' + color)
        ui.label(label).classes('tw-flow-node-meta')

    def render_member_actions(self, run, member):
        if run['snapshot'].get('guided'):
            self.button('查看输入交接', lambda: self.show_handoffs(run, [member]), flat=True)
        if not member['run_id'] or member['status'] == 'WAITING_CONFIRMATION':
            return
        self.button('查看执行', lambda: self.show_child(member['run_id']), flat=True)
        if run['status'] in {'SUCCEEDED', 'CANCELLED', 'DELETING'} or run.get('stop_intent'):
            return
        if member['status'] == 'WAITING_INPUT':
            self.button('补充输入', lambda: self._inputs_dialog(run, member), flat=True)
        elif member['status'] == 'BLOCKED':
            self.button('重试步骤', lambda: self._retry_dialog(run, member), flat=True)
            self.button('核对不确定结果', lambda: self._reconcile_dialog(run, member), flat=True)

    def show_members(self, run, members, scopes):
        with ui.dialog() as dialog, ui.card().classes('w-full max-w-2xl'):
            ui.label(self._task_name(members[0]['task_id'])).classes('text-lg font-semibold')
            for member in members:
                with ui.column().classes('w-full gap-1'):
                    scope = member['execution_path'].rpartition('/')[0]
                    while scope and scope not in scopes:
                        scope = scope.rpartition('/')[0]
                    ui.label(f"{scopes.get(scope, '主流程')} · {LABELS[member['status']]}")
                    with ui.row().classes('gap-2 flex-wrap'):
                        self.render_member_actions(run, member)
            ui.button('关闭', on_click=dialog.close).props('outline')
        dialog.open()

    def render_child_canvas(self, child, definition, open_attempt, show_result):
        steps, flow = definition['steps'], definition['flow']
        controlled = not is_linear_flow(flow)
        valid = [item for item in child['attempts'] if item['valid']]
        completed = sum(item['status'] == 'SUCCEEDED' for item in (
            valid if controlled else {item['step_id']: item for item in valid}.values()))

        def paint(paths, scope):
            def latest(step_id):
                if scope:
                    matches = paths.attempts(step_id)
                else:
                    matches = [item for item in valid if item['step_id'] == step_id]
                return matches[-1] if matches else None

            def open_step(step_id):
                attempt = latest(step_id)
                if attempt:
                    open_attempt(attempt)
                else:
                    ui.notify(self._path_status(paths, step_id))

            def render_action(step, card):
                attempt = latest(step['step_id'])
                status = attempt['status'] if attempt else None
                label = STATUS.get(status, status) if status else self._path_status(paths, step['step_id'])
                self._render_node_status(card, status, label)
                if status == 'SUCCEEDED':
                    self.button('查看结果', lambda: show_result(step, attempt['attempt_id']), flat=True)
                elif status in {'FAILED', 'UNKNOWN'}:
                    self.button('查看错误', lambda: open_attempt(attempt), flat=True)

            FlowTree(steps, None, open_step, None, None, None, read_only=True,
                     render_action=render_action, paths=paths).render(flow)

        with ui.card().classes('tw-run-progress-card w-full'):
            with ui.row().classes('w-full justify-between items-center flex-wrap gap-2'):
                ui.label('步骤进度').classes('text-lg font-semibold')
                ui.label(f'已完成 {completed} 次动作' if controlled else
                         f'{completed} / {len(steps)} 已完成').classes('text-sm text-gray-500')
            if not controlled and steps:
                ui.linear_progress(completed / len(steps), show_value=False).props(
                    'rounded size=7px color=primary')
            render_execution_canvas(flow, child, {}, paint)

    async def show_child(self, run_id):
        origin = self.origin
        if self.identity() != origin:
            return
        try:
            child = await self.controller.call("run.get", run_id=run_id, projection="progress")
        except TaskError as error:
            if error.code != 'NOT_FOUND':
                raise
            if self.identity() == origin:
                ui.notify('子任务执行记录已删除', type='warning')
            return
        if self.identity() != origin:
            return
        definition = json.loads(child["definition_json"])
        if definition.get('flow') is None:
            ui.notify('子任务执行快照需要离线数据维护', type='warning')
            return
        title = definition["task"]["name"]
        names = step_names(child)
        attempts = child.get("attempts", [])
        results = child.get("results", [])
        viewer = ResultViewer(self.controller, self.button)
        with ui.dialog() as dialog, ui.card().classes("tw-panel w-full max-w-6xl gap-4").style("min-width: min(90vw, 70rem)"):
            history = {}

            def open_attempt(attempt):
                target = history[attempt['attempt_id']]
                target.set_value(True)
                ui.run_javascript(
                    f'requestAnimationFrame(() => document.getElementById("c{target.id}")?.scrollIntoView({{block: "nearest"}}))')

            async def show_result(step, attempt_id):
                await viewer.step_result_dialog(child, step, attempt_id,
                    is_current=lambda: self.identity() == origin and dialog.value and not dialog.is_deleted)

            with ui.row().classes("w-full items-start justify-between gap-3"):
                with ui.column().classes("grow min-w-0 gap-1"):
                    ui.label("任务执行").classes("text-sm text-gray-500")
                    ui.label(title).classes("text-xl font-semibold break-words")
                ui.label(STATUS.get(child["status"], child["status"])).classes(
                    "tw-status tw-status-" + child["status"].lower())
            environment = next((item["name"] for item in self.environments
                                if item["environment_id"] == child.get("environment_id")), None)
            if environment is None:
                environment = (json.loads(child.get("request_json") or "{}").get("deleted_environment_name")
                               or ("已删除环境" if child.get("environment_id") else "默认环境"))
            ui.label(f"#{short_run_id(child['run_id'])} · {environment}").classes("text-sm text-gray-500")
            with ui.row().classes("w-full gap-x-6 gap-y-1 text-sm text-gray-500"):
                ui.label("开始：" + local_run_time(child.get("started_at")))
                ui.label("结束：" + (local_run_time(child["finished_at"]) if child.get("finished_at") else "—"))
            self.render_child_canvas(child, definition, open_attempt, show_result)
            with ui.expansion("任务输入", icon="input").classes("w-full"):
                ui.code(child.get("input_summary_json") or "{}", language="json").classes("w-full")
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("步骤尝试").classes("font-semibold")
                ui.label(f"{len(attempts)} 次").classes("tw-badge")
            if not attempts:
                ui.label("尚无步骤尝试").classes("text-sm text-gray-500")
            for attempt in attempts:
                valid_label = "当前有效" if attempt.get("valid") else "已失效"
                attempt_title = (f"{names.get(attempt['step_id'], attempt['step_id'])} · "
                    f"{round_label(attempt.get('execution_path'))} · 尝试 {attempt['attempt_no']} · "
                    f"{STATUS.get(attempt['status'], attempt['status'])} · {valid_label}")
                with ui.expansion(attempt_title, icon="history",
                        value=bool(attempt.get("valid") and attempt["status"] in {"FAILED", "UNKNOWN"}))\
                        .classes("tw-history-attempt w-full") as attempt_view:
                    history[attempt["attempt_id"]] = attempt_view
                    ui.label(f"开始：{local_run_time(attempt.get('started_at'))} · 结束：" + (
                        local_run_time(attempt["finished_at"]) if attempt.get("finished_at") else "—"))\
                        .classes("text-xs text-gray-500")
                    if attempt.get("error_code") or attempt.get("error_summary"):
                        ui.label(attempt.get("error_code") or "执行失败").classes("text-sm text-red-700")
                        if attempt.get("error_summary"):
                            ui.label(attempt["error_summary"]).classes("text-sm whitespace-pre-wrap break-words")
                        effect = {"NOT_STARTED": "未开始", "SUCCEEDED": "已完成", "FAILED": "失败", "UNKNOWN": "待核对"}
                        ui.label("外部动作状态：" + effect.get(attempt.get("effect_state"), attempt.get("effect_state") or "—"))\
                            .classes("text-xs text-gray-500")
                    ui.label("本次输入").classes("font-medium text-sm mt-2")
                    ui.code(attempt.get("input_summary_json") or "{}", language="json").classes("w-full")
                    ui.label("保存结果").classes("font-medium text-sm mt-2")
                    attempt_results = [ref for ref in results if ref.get("attempt_id") == attempt["attempt_id"]]
                    if not attempt_results:
                        ui.label("无保存结果").classes("text-sm text-gray-500")
                    for ref in attempt_results:
                        with ui.row().classes("w-full items-center justify-between gap-2"):
                            kind = {"json": "JSON 数据", "table": "表格", "file": "文件"}.get(ref["kind"], ref["kind"])
                            total = ref.get('total', 1)
                            count = f' · {total} 个' if total > 1 else ''
                            ui.label(f"{kind} · {ref['media_type']}{count}").classes("text-sm")
                            if ref.get("state") == "AVAILABLE":
                                frozen_step = next((step for step in definition.get("steps", [])
                                                    if step["step_id"] == attempt["step_id"]),
                                                   {"step_id": attempt["step_id"], "name": names.get(attempt["step_id"], "步骤")})
                                self.button("查看结果", lambda st=frozen_step, aid=attempt["attempt_id"]:
                                            show_result(st, aid), flat=True)
                            else:
                                ui.label({"UNAVAILABLE": "结果不可用", "DELETING": "清理中"}.get(
                                    ref.get("state"), ref.get("state") or "结果不可用")).classes("text-sm text-gray-500")
            with ui.expansion("执行日志", icon="article").classes("w-full"):
                logs = ui.column().classes("w-full")
                async def load_logs():
                    events = await self.controller.call("run.events", run_id=run_id)
                    if self.identity() != origin or logs.is_deleted:
                        return
                    logs.clear()
                    with logs:
                        from taskweave.desktop.components.run_logs import render_log_text
                        from taskweave.desktop.display import readable_metadata
                        render_log_text(self.controller, self.button, document_text(readable_metadata(events, names)))
                self.button("加载日志", load_logs, flat=True)
            with ui.expansion("原始数据", icon="data_object").classes("w-full") as raw:
                raw_host = ui.column().classes('w-full')
            async def load_raw(event):
                if not event.value or raw_host.is_deleted or raw_host.default_slot.children:
                    return
                value = await self.controller.call('run.get', run_id=run_id)
                if self.identity() == origin and not raw_host.is_deleted and not raw_host.default_slot.children:
                    with raw_host:
                        ui.code(document_text(value), language="json").classes("w-full max-h-96 overflow-auto")
            raw.on_value_change(load_raw)
            with ui.row().classes("w-full justify-end"):
                ui.button("关闭", on_click=dialog.close).props("outline no-caps")
        dialog.open()

    async def _run_controls(self, run):
        sequence_run_id = run["sequence_run_id"]
        status = run["status"]
        with ui.row().classes("gap-2 flex-wrap"):
            if not self.trial:
                self.button('查看验收', lambda: self.controller.open_review('sequence', sequence_run_id))
            if status in {"READY", "RUNNING"}:
                self.button("暂停", lambda: self._control("sequence.pause", sequence_run_id))
            if status not in {"SUCCEEDED", "CANCELLED", "DELETING"}:
                self.button("取消", lambda: self._control("sequence.cancel", sequence_run_id))
            if status == "PAUSED" or (status == "BLOCKED" and run["error_code"] in {
                "SEQUENCE_CHILD_INTERRUPTED", "RUN_CONFIG_CHANGED", "ENVIRONMENT_CHANGED", "PLUGIN_VERSION_MISMATCH"}):
                self.button("继续", lambda: self._control("sequence.continue", sequence_run_id), primary=True)
            if status == "WAITING_INPUT":
                self.button("补充输入", lambda: self._inputs_dialog(run), primary=True)
            if status == "BLOCKED" and run["current_node_id"]:
                member = next((item for item in run["nodes"] if
                              (item.get('execution_path') == run.get('current_execution_path') if run.get('current_execution_path')
                               else item["node_id"] == run["current_node_id"])), None)
                if member is not None and member["run_id"]:
                    self.button("重试步骤", lambda: self._retry_dialog(run, member))
                    self.button("核对不确定结果", lambda: self._reconcile_dialog(run, member))
                elif member is None and not run["snapshot"].get("guided"):
                    ui.label('控制配置或取值失败，请修改组合后新建执行。').classes('text-sm text-gray-500')
            if status not in {"READY", "RUNNING"}:
                label = "重试删除" if status == "DELETING" else ("删除调试记录" if self.trial else "删除执行")
                self.button(label, lambda: self._delete_run(
                    sequence_run_id, run.get("snapshot", {}).get("name", "")), flat=True).classes("tw-danger")

    async def _control(self, operation, sequence_run_id):
        if self.identity() != self.origin:
            return
        await self.controller.call(operation, sequence_run_id=sequence_run_id, command_id=str(uuid4()))
        await self.refresh_progress()

    async def _inputs_dialog(self, run, member=None):
        origin = self.origin
        if self.identity() != origin:
            return
        if member is None:
            member = next(item for item in run["nodes"] if
                          (item.get('execution_path') == run.get('current_execution_path') if run.get('current_execution_path')
                           else item["node_id"] == run["current_node_id"]))
        request = await self.controller.run_request(member["run_id"])
        if self.identity() != origin:
            return
        waiting = request.get("waiting_input")
        if not waiting:
            raise TaskError("INPUT_REQUEST_STALE", "补参请求已变化，请刷新")
        with ui.dialog() as dialog, ui.card().classes("tw-confirm-dialog").style("width:640px"):
            ui.label("补充当前任务输入").classes("tw-confirm-title")
            ui.label("必填：" + "、".join(waiting["missing"])).classes("tw-confirm-description")
            values = ui.textarea("JSON 输入", value=json.dumps(waiting["values"], ensure_ascii=False, indent=2))\
                .props("outlined autogrow").classes("w-full")
            async def submit():
                if self.identity() != origin:
                    dialog.close()
                    return
                supplied = json.loads(values.value)
                await self.controller.call("sequence.run.inputs", sequence_run_id=run["sequence_run_id"],
                    command_id=str(uuid4()), inputs=supplied, expected_input_id=waiting["id"],
                    **({'execution_path': member['execution_path']} if member.get('execution_path') else {}))
                dialog.close()
                await self.refresh_progress()
            with ui.row().classes("tw-confirm-actions"):
                ui.button("取消", on_click=dialog.close).props("outline").classes("tw-confirm-cancel")
                self.button("提交并继续", submit, primary=True)
        dialog.open()

    async def _retry_dialog(self, run, member):
        origin = self.origin
        if self.identity() != origin:
            return
        child = await self.controller.call("run.get", run_id=member["run_id"])
        if self.identity() != origin:
            return
        steps = json.loads(child["definition_json"])["steps"]
        controlled = not is_linear_flow(json.loads(child["definition_json"])["flow"])
        with ui.dialog() as dialog, ui.card().classes("tw-confirm-dialog"):
            ui.label("重试失败动作" if controlled else "从指定步骤重试").classes("tw-confirm-title")
            if controlled:
                names = {step["step_id"]: step["name"] for step in steps}
                failures = {attempt["execution_path"]: (
                    names.get(attempt["step_id"], attempt["step_id"]) + " · " +
                    " / ".join(f"第 {int(part)+1} 轮" for part in attempt["execution_path"].split('/') if part.isdigit()))
                    for attempt in child["attempts"] if attempt["valid"] and attempt["status"] == "FAILED"}
                if not failures:
                    ui.label("控制条件或循环上限失败，请修改流程后新建执行。")
            else:
                failures = {step["step_id"]: step["name"] for step in steps}
            selected = next(reversed(failures), None)
            if not controlled:
                selected = next((item['step_id'] for item in reversed(child['attempts'])
                    if item.get('valid') and item['status'] == 'FAILED' and item['step_id'] in failures), selected)
            choice = ui.select(failures, value=selected,
                               label="失败实例" if controlled else "重试步骤").classes("w-full")
            async def submit():
                if self.identity() != origin:
                    dialog.close()
                    return
                await self.controller.call("sequence.run.retry", sequence_run_id=run["sequence_run_id"],
                    command_id=str(uuid4()),
                    **({'execution_path': member['execution_path']} if member.get('execution_path') else {}),
                    **({"retry_execution_path": choice.value} if controlled else {"retry_step_id": choice.value}))
                dialog.close()
                await self.refresh_progress()
            with ui.row().classes("tw-confirm-actions"):
                ui.button("取消", on_click=dialog.close).props("outline").classes("tw-confirm-cancel")
                if failures:
                    self.button("重试", submit, primary=True)
        dialog.open()

    async def _reconcile_dialog(self, run, member):
        origin = self.origin
        if self.identity() != origin:
            return
        child = await self.controller.call("run.get", run_id=member["run_id"])
        if self.identity() != origin:
            return
        attempts = [item for item in child.get("attempts", []) if item.get("valid") and (
                    item["status"] == "UNKNOWN"
                    or (item["status"] == "FAILED" and item.get("effect_state") in {"SUCCEEDED", "UNKNOWN"}))]
        if not attempts:
            raise TaskError("RECONCILIATION_INVALID", "当前没有待核对的步骤")
        names = step_names(child)
        with ui.dialog() as dialog, ui.card().classes("tw-confirm-dialog").style("width:560px"):
            ui.label("核对外部执行结果").classes("tw-confirm-title")
            choice = ui.select({item["attempt_id"]: f"{names.get(item['step_id'], item['step_id'])} · 尝试 {item.get('attempt_no', 1)}" for item in attempts},
                               value=attempts[0]["attempt_id"], label="步骤尝试").classes("w-full")
            decision = ui.select({"completed": "已完成", "not_completed": "未完成"},
                                 value="completed", label="核对结论").classes("w-full")
            evidence = ui.textarea("核对依据（文字）").props("rows=3").classes("w-full")
            async def submit():
                if self.identity() != origin:
                    dialog.close()
                    return
                await self.controller.call("sequence.run.reconcile", sequence_run_id=run["sequence_run_id"],
                    attempt_id=choice.value, decision=decision.value,
                    evidence={"note": evidence.value or ""}, command_id=str(uuid4()),
                    **({'execution_path': member['execution_path']} if member.get('execution_path') else {}))
                dialog.close()
                await self.refresh_progress()
            with ui.row().classes("tw-confirm-actions"):
                ui.button("取消", on_click=dialog.close).props("outline").classes("tw-confirm-cancel")
                self.button("保存核对", submit, primary=True)
        dialog.open()

    async def _delete_run(self, sequence_run_id, name=""):
        with ui.dialog() as dialog, ui.card().classes("tw-confirm-dialog"):
            ui.label("删除这次组合调试？" if self.trial else "删除这次组合执行？").classes("tw-confirm-title")
            ui.label(f"{name} · #{short_run_id(sequence_run_id)}" if name else
                     f"#{short_run_id(sequence_run_id)}").classes("tw-confirm-description break-words")
            ui.label("删除本次运行及其子执行记录与结果。").classes("tw-confirm-description")
            with ui.row().classes("tw-confirm-actions"):
                ui.button("取消", on_click=lambda: dialog.submit(False)).props("outline").classes("tw-confirm-cancel")
                ui.button("确认删除调试记录" if self.trial else "确认删除执行", on_click=lambda: dialog.submit(True))\
                    .props("outline color=negative").classes("tw-confirm-danger")
        if not await dialog:
            return
        await self.controller.call("sequence.run.delete", sequence_run_id=sequence_run_id)
        if self.on_deleted is not None:
            await self.on_deleted(sequence_run_id)
        await self.refresh_progress()
