"""Execution run list and detail refresh component."""

from datetime import datetime, timezone
import asyncio
import json
from nicegui import ui
from taskweave.presentation.execution import ExecutionInteraction, round_label, run_progress
from taskweave.presentation.execution_paths import ExecutionPaths
from taskweave.presentation.history import HistoryLoadState
from taskweave.desktop.controller import command_id
from taskweave.desktop.display import readable_metadata, step_names
from taskweave.desktop.components.run_logs import LiveRunLogs, render_log_text
from taskweave.desktop.components.execution_batch_delete import ExecutionBatchDelete
from taskweave.core.task_flow import conditional_branches
from taskweave.core.validation import TaskError
from taskweave.desktop.components.flow_tree import FlowTree

STATUS = {"READY": "就绪", "RUNNING": "执行中", "PAUSED": "已暂停", "FAILED": "失败", "INTERRUPTED": "中断 / 待核对", "SUCCEEDED": "成功", "CANCELLED": "已结束", "UNKNOWN": "结果待核对"}

def document_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)

def result_reference_summary(reference):
    state = reference.get('state', 'UNKNOWN')
    label = {'AVAILABLE': '可查看', 'UNAVAILABLE': '不可用', 'DELETING': '删除中'}.get(state, state)
    total = reference.get('total', 1)
    count = f' · {total} 个' if total > 1 else ''
    return f"{reference.get('kind', '结果')} · {label} · {reference.get('media_type', '未知类型')}{count}"


def short_run_id(value):
    return str(value or "")[:8]

def local_run_time(value):
    if not value: return "尚未开始"
    try: return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OSError): return str(value)[:16]

def flow_limits(flow):
    from taskweave.core.task_flow import DEFAULT_FOREACH_ITEMS, DEFAULT_LOOP_ITERATIONS
    limits = {}
    def visit(node):
        kind = node['kind']
        if kind == 'foreach':
            limits[node['id']] = node.get('max_items', DEFAULT_FOREACH_ITEMS)
            visit(node['body'])
        elif kind == 'loop':
            limits[node['id']] = node.get('max_iterations', DEFAULT_LOOP_ITERATIONS)
            visit(node['body'])
        elif kind == 'if':
            for _, body in conditional_branches(node):
                visit(body)
        elif kind == 'sequence':
            for child in node['children']:
                visit(child)
    visit(flow['root'])
    return limits

def render_execution_canvas(flow, run, scopes, paint):
    """Share the execution legend, round selection and path projection across canvases."""
    overview = ExecutionPaths(flow, run)
    run_id = run['run_id']
    scope = scopes.get(run_id, '')
    if scope not in overview.scopes:
        scope = ''
        scopes.pop(run_id, None)
    with ui.row().classes('tw-flow-legend w-full items-center gap-4 flex-wrap'):
        ui.label('已走过').classes('tw-path-legend-taken')
        ui.label('未命中 / 未进入').classes('tw-path-legend-skipped')
        ui.label('尚未执行 / 尚未判定').classes('tw-path-legend-pending')
        if overview.scopes:
            scope_select = ui.select({'': '全部轮次（汇总）', **overview.scopes},
                                     value=scope, label='路径轮次').props('dense outlined options-dense')
    if overview.scopes:
        ui.label('选择轮次查看对应路径和节点，其他节点显示汇总。').classes('text-xs text-gray-500')
    host = ui.column().classes('w-full min-w-0')

    def render(selected_scope):
        if host.is_deleted:
            return
        host.clear()
        with host:
            paths = ExecutionPaths(flow, run, scope=selected_scope) if selected_scope else overview
            paint(paths, selected_scope)

    render(scope)
    if overview.scopes:
        def select_scope(event):
            if not host.is_deleted:
                scopes[run_id] = event.value
                render(event.value)
        scope_select.on_value_change(select_scope)


class ExecutionDetails:
    def __init__(self, controller, state, button, page, page_generation, pending_inputs, choose_run_step, confirm_end, step_error_dialog, step_result_dialog, reconcile_dialog):
        self.controller, self.state, self.button = controller, state, button
        self.page, self.page_generation = page, page_generation
        self.pending_inputs, self.choose_run_step, self.confirm_end = pending_inputs, choose_run_step, confirm_end
        self.step_error_dialog, self.step_result_dialog, self.reconcile_dialog = step_error_dialog, step_result_dialog, reconcile_dialog
        self._unsubscribe = None
        self._queued_changes = set()
        self._watch_ready = False
        self._document_visible = True
        self._watch_generation = 0
        self._list_selected = None
        self.interaction = ExecutionInteraction(state.interaction)
        self.batch = ExecutionBatchDelete(lambda operation, **params: self.controller.call(operation, **params),
                                          self._refresh_after_batch_delete)

        self._logs_host = None
        self._logs_key = None
        self._live_logs = None
        self._run_details_visible = False
        self._selected_tabs = {}
        self._path_scopes = {}
        self._list_signature = None
        self._list_host = None
        self._list_cards = {}
        self._list_controls = {}
        self._list_empty = self._more_button = None
        self._detail_key = None
        self._detail_generation = 0
        self._detail_host = None
        self._sections = {}
        self._section_signatures = {}
        self._flow_tree = None
        self._step_cards = {}
        self._history_rows = {}
        self._history_card = None

    @property
    def visible(self): return self._document_visible

    @property
    def _current_runs(self): return self.interaction.current_runs

    def set_visible(self, visible):
        self._document_visible = visible

    def start_watching(self):
        generation = self._watch_generation
        async def changes_received(changes):
            if generation != self._watch_generation or self.page() not in {'run', 'executions'}:
                return
            self._queued_changes.update(changes)
            if self._watch_ready and self.visible:
                await self._flush_changes()
        self._unsubscribe = self.controller.watch_run_changes(changes_received)

    async def start_reading(self):
        generation = self._watch_generation
        await self.refresh()
        if generation != self._watch_generation:
            return
        self._watch_ready = True
        if self._queued_changes and self.visible:
            await self._flush_changes()

    async def _flush_changes(self):
        changes = frozenset(self._queued_changes)
        if any(kind == 'resync' or (kind == 'result' and uid == self.run_id) for kind, uid in changes):
            self._section_signatures.pop('results', None)
        self._queued_changes.clear()
        if any(kind in {'run', 'sequence', 'resync'} or
               (kind == 'result' and uid == self.run_id) for kind, uid in changes):
            generation = self._watch_generation
            while True:
                expected = self.interaction.render_sequence + 1
                await self.refresh(changes=changes)
                if generation != self._watch_generation:
                    return
                if self.interaction.render_sequence <= expected:
                    break
                # A filter or selection superseded this query while it was in flight.
                # Replay the committed IDs against the current view.
                if not self.visible:
                    self._queued_changes.update(changes)
                    return
        if self._selected_tabs.get(self.run_id) == 'results' and 'results' not in self._section_signatures:
            run = self.interaction.active_run
            if run and self._sections.get('results') is not None:
                await self._show_results(run, json.loads(run.get('definition_json') or '{}').get('steps', []))
        if self._live_logs and any(kind == 'resync' or
                (kind in {'run', 'log'} and uid == self.run_id) for kind, uid in changes):
            await self._live_logs.on_change()

    def invalidate_render(self):
        self.interaction.invalidate_render()

    def dispose(self):
        self.invalidate_render()
        self.batch.dispose()
        self._watch_generation += 1
        self._watch_ready = False
        self._queued_changes.clear()
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if self._live_logs is not None:
            self._live_logs.dispose()
        if self._logs_host is not None and not self._logs_host.is_deleted:
            self._logs_host.delete()
        self._logs_host = self._logs_key = self._live_logs = None
        self.interaction.dispose()
        self._detail_generation += 1
        self._list_signature = self._detail_key = None
        self._list_host = self._detail_host = None
        self._list_cards.clear()
        self._list_controls.clear()
        self._list_empty = None
        self._sections.clear()
        self._section_signatures.clear()
        self._history_rows.clear()
        self._history_card = self._flow_tree = None
        self._step_cards.clear()

    @property
    def run_id(self): return self.state.run_id
    @run_id.setter
    def run_id(self, value): self.state.run_id = value
    @property
    def run_signature(self): return self.state.run_signature
    @run_signature.setter
    def run_signature(self, value): self.state.run_signature = value
    @property
    def execution_signature(self): return self.state.signature
    @execution_signature.setter
    def execution_signature(self, value): self.state.signature = value
    @property
    def execution_task_ids(self): return self.state.task_ids
    @property
    def execution_statuses(self): return self.state.statuses
    @property
    def execution_rows(self): return self.state.execution_rows
    @execution_rows.setter
    def execution_rows(self, value): self.state.execution_rows = value
    @property
    def execution_list_area(self): return self.state.execution_list_area
    @property
    def run_area(self): return self.state.run_area
    @run_area.setter
    def run_area(self, value): self.state.run_area = value
    @property
    def countdown_label(self): return self.state.countdown_label
    @countdown_label.setter
    def countdown_label(self, value): self.state.countdown_label = value

    def default_step_id(self, run, steps):
        return self.interaction.default_step_id(run, steps)

    def selected_step(self, run, steps):
        return self.interaction.selected_step(run, steps)

    async def select_step(self, run_id, step_id):
        self.invalidate_render()
        self.interaction.select_step(run_id, step_id)
        await self.refresh(changes=frozenset())

    async def select_run(self, run_id):
        self.invalidate_render()
        self.interaction.select_run(run_id)
        await self.refresh(changes=frozenset())

    async def render_rows(self, *, force=True, changes=None, more=False):
        result = await self.interaction.load_rows(
            self.controller.call, lambda: (self.page_generation(), self.page()), force=force, changes=changes, more=more)
        if result is None:
            return
        if self.execution_list_area is not None:
            if (self._list_host is not self.execution_list_area or
                    self._list_signature != result.list_signature):
                self._sync_list(result)
                self._list_signature = result.list_signature
            if self._list_selected != self.run_id and self._list_selected in self._list_cards:
                self._list_cards[self._list_selected].classes(remove='tw-selected')
            if self.run_id in self._list_cards:
                self._list_cards[self.run_id].classes(add='tw-selected')
            self._list_selected = self.run_id
            self.batch.sync(result.details, result.tasks, self._list_controls)

        run, definition = result.active_run, result.definition_steps or []
        key = (self.page_generation(), self.page(), run['run_id'] if run else None,
               run.get('execution_kind') if run else None)
        mounted = self._detail_host is self.execution_rows and key == self._detail_key
        if mounted and changes and not any(kind == 'resync' or uid == self.run_id for kind, uid in changes):
            return False
        if not mounted:
            self._detail_generation += 1
            self.execution_rows.clear()
            self.run_area = None
            self.run_signature = None
            self.countdown_label = None
            self._sections.clear()
            self._section_signatures.clear()
            self._history_rows.clear()
            self._history_card = self._flow_tree = None
            self._detail_key, self._detail_host = key, self.execution_rows
            self._run_details_visible = False
            if self._logs_host is not None and not self._logs_host.is_deleted:
                self._logs_host.set_visibility(False)
            if run is None:
                with self.execution_rows:
                    ui.label("当前筛选下没有选中的执行。请调整筛选条件或选择其他执行。").classes("tw-panel w-full text-gray-500")
            elif run.get('execution_kind') != 'sequence':
                with self.execution_rows:
                    self._mount_run_layout(run)
        if run is None:
            return
        if run.get('execution_kind') == 'sequence':
            signature = document_text([run, result.tasks, result.environments])
            if self._section_signatures.get('sequence') == signature:
                return
            self.execution_rows.clear()
            with self.execution_rows:
                from taskweave.desktop.components.sequence_execution import SequenceExecution
                async def deleted(run_id):
                    if self.run_id == run_id:
                        self.run_id = None
                        self.state.selected_step_id = self.state.selected_step_run_id = None
                    self.state.signature = None
                view = SequenceExecution(self.controller, self.button, self.refresh,
                    identity=lambda: (self.page_generation(), self.page(), self.run_id),
                    tasks=[dict(item, task_id=key) for key, item in result.tasks.items()],
                    environments=[{"environment_id": key, "name": name} for key, name in result.environments.items()],
                    on_deleted=deleted, path_scopes=self._path_scopes)
                await view.render(run)
            if self._detail_key == key and self._detail_host is self.execution_rows:
                self._section_signatures['sequence'] = signature
            return

        task = result.tasks.get(run['task_id'], {'name': '已删除任务'})
        attempts, refs = run.get('attempts', []), run.get('results', [])
        sections = {
            'summary': ([task['name'], run['status'], run.get('can_end'), run.get('started_at'),
                         run.get('single_step'), run.get('waiting_input_header'), run.get('request_json'),
                         run.get('environment_id'), result.environments.get(run.get('environment_id'))],
                        lambda: self.render_summary(run, task, result.environments)),
            'progress': ([definition, run.get('definition_json'), run.get('has_snapshot'), attempts,
                          run.get('flow_instances'), run.get('flow_cursor_json'), run.get('waiting_step_id'),
                          run.get('waiting_input_header'), run.get('request_json'), run['status']],
                         lambda: self.render_progress(run, definition)),
            'history': ([definition, attempts, refs], lambda: self.render_history(run, definition)),
            'inputs': ([definition, run.get('input_summary_json'),
                        [(a['attempt_id'], a['step_id'], a.get('valid'), a.get('attempt_no'),
                          a.get('execution_path'), a.get('input_summary_json')) for a in attempts]],
                       lambda: self.render_inputs(run, definition)),
        }
        for name, (data, render) in sections.items():
            signature = document_text(data)
            if self._section_signatures.get(name) == signature:
                continue
            host = self._sections[name]
            if name != 'history':
                host.clear()
            with host:
                render()
            self._section_signatures[name] = signature
        if self._selected_tabs.get(run['run_id']) == 'results':
            await self._show_results(run, definition)
        if self._selected_tabs.get(run['run_id']) == 'snapshot':
            await self._show_snapshot(run)
        if self._flow_tree is not None:
            # Flow node IDs may differ from step IDs; update action cards in place.
            for step_id, cards in self._step_cards.items():
                for card in cards:
                    selected = step_id == self.state.selected_step_id
                    card.classes(add='is-selected' if selected else '', remove='' if selected else 'is-selected')

    async def _show_results(self, run, definition):
        host = self._sections.get('results')
        if host is None or host.is_deleted:
            return
        revision = document_text([run.get('results'), run.get('attempts'), definition])
        if self._section_signatures.get('results') == revision:
            return
        self._section_signatures['results'] = revision
        try:
            data = await self.controller.call('run.get', run_id=run['run_id'], projection='results')
        except Exception:
            if self._sections.get('results') is host:
                self._section_signatures.pop('results', None)
            raise
        if not host.is_deleted and self._section_signatures.get('results') == revision:
            host.clear()
            with host:
                self.render_results(dict(run, results=data['results']), definition)

    async def _show_snapshot(self, run):
        host = self._sections.get('snapshot')
        if host is None or host.is_deleted:
            return
        key = (run['run_id'], run.get('definition_hash'), run.get('has_snapshot'))
        if self._section_signatures.get('snapshot') == key:
            return
        self._section_signatures['snapshot'] = key
        try:
            snapshot = await self.controller.call('run.get', run_id=run['run_id'], projection='snapshot')
        except Exception:
            if self._sections.get('snapshot') is host:
                self._section_signatures.pop('snapshot', None)
            raise
        if not host.is_deleted and self._sections.get('snapshot') is host:
            host.clear()
            with host:
                self.render_snapshot(snapshot)

    def _sync_list(self, result):
        host = self.execution_list_area
        if self._list_host is not host:
            self._list_cards.clear()
            self._list_controls.clear()
            self._list_empty = None
            self._list_host = host
        retained = {run['run_id'] for run in result.details}
        for run_id in list(self._list_cards):
            if run_id not in retained:
                self._list_cards.pop(run_id).delete()
                self._list_controls.pop(run_id)
        if self._more_button is not None and not self._more_button.is_deleted:
            self._more_button.set_visibility(self.interaction.has_more)
        if not result.details:
            if self._list_empty is None or self._list_empty.is_deleted:
                with host:
                    self._list_empty = ui.label('暂无执行').classes('text-sm text-gray-500')
            return
        if self._list_empty is not None and not self._list_empty.is_deleted:
            self._list_empty.delete()
        self._list_empty = None
        for index, run in enumerate(result.details):
            run_id = run['run_id']
            if run_id not in self._list_cards:
                with host:
                    self._create_list_row(run_id)
            card = self._list_cards[run_id]
            controls = self._list_controls[run_id]
            summary = self.interaction.list_summary(run, result.tasks, result.environments)
            if controls['signature'] != summary:
                _, name, status, started, kind, environment, total, controlled, completed = summary
                controls['name'].set_text(name)
                status_class = 'tw-status-' + status.lower()
                controls['status'].set_text(STATUS.get(status, status))
                controls['status'].classes(remove=controls['status_class'], add=status_class)
                controls['status_class'] = status_class
                controls['metadata'].set_text(f'#{short_run_id(run_id)} · {environment} · {local_run_time(started)}')
                linear = kind != 'sequence' and bool(total) and not controlled
                controls['progress'].set_visibility(linear)
                controls['progress'].set_value(min(1, completed / total) if linear else 0)
                count = (f'任务组合 · 已完成 {completed} 次任务调用' if kind == 'sequence' else
                         f'已完成 {completed} 次动作' if total and controlled else
                         f'{completed}/{total} 步' if total else '')
                controls['count'].set_text(count)
                controls['count'].set_visibility(bool(count))
                controls['signature'] = summary
            # Retain keys and controls during sorting; unchanged order sends no move.
            if host.default_slot.children[index] is not card:
                card.move(host, index)

        if self.interaction.has_more:
            if self._more_button is None or self._more_button.is_deleted:
                with host:
                    self._more_button = self.button('查看更多执行',
                        lambda: self.refresh(changes=frozenset(), more=True), flat=True)
            self._more_button.move(host)

    def _create_list_row(self, run_id):
        async def inspect_history():
            await self.select_run(run_id)
        with ui.column().classes('tw-run-card gap-2') as card:
            with ui.row().classes('w-full items-start justify-between gap-2 flex-nowrap'):
                batch_checkbox = self.batch.checkbox(run_id)
                name = self.button('', inspect_history, flat=True).classes('tw-run-name grow min-w-0 justify-start text-left')
                status = ui.label().classes('tw-run-status tw-status')
            metadata = ui.label().classes('text-xs text-gray-500')
            progress = ui.linear_progress(0, show_value=False).props('rounded size=5px color=primary')
            count = ui.label().classes('text-xs text-gray-500')
            batch_note = ui.label().classes('text-xs text-gray-600 break-words')
            batch_note.set_visibility(False)
        self._list_cards[run_id] = card
        self._list_controls[run_id] = {'name': name, 'status': status, 'metadata': metadata,
            'progress': progress, 'count': count, 'signature': None, 'status_class': '',
            'batch_checkbox': batch_checkbox, 'batch_note': batch_note}

    def render_summary(self, run, task, environments):
        status = run['status']
        single_step = bool(run.get('single_step'))
        can_toggle = run.get('mode') == 'EXECUTION' and status in {
            'READY', 'RUNNING', 'PAUSED', 'FAILED', 'INTERRUPTED',
        }
        waiting = bool(run.get('waiting_input_header'))

        async def start():
            request = json.loads(run.get('request_json') or '{}')
            start_step_id = (request.get('initial_start_step_id') if status == 'READY'
                             else request.get('last_command', {}).get('from'))
            await self.controller.call("run.start", run_id=run["run_id"],
                                       command_id=command_id(), mode="ALL", start_step_id=start_step_id)
            await self.refresh()

        with ui.card().classes("tw-run-summary-card w-full"):
            with ui.row().classes("w-full justify-between items-center flex-wrap gap-2"):
                with ui.column().classes("gap-0"):
                    ui.label(task["name"]).classes("text-lg font-medium")
                    ui.label(STATUS.get(run["status"], run["status"])).classes("text-sm text-gray-500")
                with ui.row().classes("items-center gap-2"):
                    if can_toggle:
                        async def toggle(event):
                            if event.value == single_step or checkbox.is_deleted or not checkbox.enabled:
                                return
                            checkbox.disable()
                            try:
                                await self.controller.call("run.control", run_id=run["run_id"],
                                                           command_id=command_id(), operation="set_single_step",
                                                           enabled=event.value)
                                await self.refresh()
                            except TaskError as exc:
                                ui.notify(str(exc), type='negative')
                            finally:
                                if not checkbox.is_deleted:
                                    checkbox.set_value(single_step)
                                    checkbox.enable()

                        checkbox = ui.checkbox("单步模式", value=single_step, on_change=toggle)
                    if single_step and can_toggle:
                        next_button = self.button("下一步", start, primary=True)
                        next_button.set_enabled(status in {'READY', 'PAUSED'} and not waiting)
                    elif status == 'READY':
                        self.button("开始执行", start, primary=True)
                    elif status == 'PAUSED' and can_toggle and not waiting:
                        self.button("继续执行", start, primary=True)
                    self.button('查看验收', lambda rid=run['run_id']: self.controller.open_review('run', rid))
                    async def delete_selected(r=run):
                        with ui.dialog() as dialog, ui.card().classes('tw-confirm-dialog'):
                            ui.label('删除这次执行？').classes('tw-confirm-title')
                            ui.label('本次执行的日志和结果将一并删除。').classes('tw-confirm-description')
                            with ui.row().classes('tw-confirm-actions'):
                                ui.button("取消", on_click=lambda: dialog.submit(False)).props("outline").classes('tw-confirm-cancel')
                                ui.button("确认删除执行", on_click=lambda: dialog.submit(True)).props("outline color=negative").classes('tw-confirm-danger')
                        if await dialog:
                            await self.controller.call("run.delete", run_id=r["run_id"])
                            if self.run_id == r["run_id"]:
                                self.run_id = None
                                self.state.selected_step_run_id = None
                                self.state.selected_step_id = None
                            self.run_signature = self.execution_signature = None
                            await self.refresh()
                    async def end(r=run):
                        if not await self.confirm_end(r):
                            return
                        await self.controller.call("run.control", run_id=r["run_id"], command_id=command_id(), operation="cancel" if r["status"] == "RUNNING" else "abandon")
                        await self.refresh()
                    if run.get("can_end", False):
                        self.button("结束执行", end)
                    if run["status"] == "RUNNING":
                        async def pause(rid=run["run_id"]):
                            await self.controller.call("run.control", run_id=rid, command_id=command_id(), operation="pause")
                            await self.refresh()
                        self.button("暂停", pause)
                    self.button("删除执行", delete_selected, flat=True).props("icon=delete dense aria-label=删除执行").classes("tw-danger")
            ui.label(f"运行编号 #{short_run_id(run['run_id'])} · 环境 {environments.get(run['environment_id'], '默认环境')} · {local_run_time(run.get('started_at'))}").classes("text-xs text-gray-500 mt-2")

    def _mount_run_layout(self, run):
        self._sections['summary'] = ui.column().classes('w-full')
        selected_tab = self._selected_tabs.get(run['run_id'], 'progress')
        with ui.tabs(value=selected_tab).props("align=left").classes("tw-run-tabs w-full") as run_tabs:
            ui.tab('progress', label="执行进度")
            ui.tab('logs', label="日志")
            ui.tab('results', label="结果")
            ui.tab('inputs', label="输入")
            ui.tab('snapshot', label="执行快照")
        tab_identity = (self.page_generation(), self.page(), run['run_id'])

        def select_tab(event):
            if (run_tabs.is_deleted or tab_identity !=
                    (self.page_generation(), self.page(), self.run_id)):
                return
            self._selected_tabs[run['run_id']] = event.value
            self._run_details_visible = event.value == 'logs'
            if self._logs_host is not None and not self._logs_host.is_deleted:
                self._logs_host.set_visibility(self._run_details_visible)

            current = self.interaction.active_run
            if not current:
                return
            if event.value == 'results':
                definition = json.loads(current.get('definition_json') or '{}').get('steps', [])
                return self._show_results(current, definition)
            if event.value == 'snapshot':
                return self._show_snapshot(current)
            if event.value == 'logs' and self._live_logs:
                return self._live_logs.on_change()

        run_tabs.on_value_change(select_tab)
        self._run_details_visible = selected_tab == 'logs'
        if self._logs_host is not None and not self._logs_host.is_deleted:
            self._logs_host.set_visibility(self._run_details_visible)
        with ui.tab_panels(run_tabs, value=selected_tab).classes("tw-run-tab-panels w-full"):
            with ui.tab_panel('progress').classes('tw-run-progress-panel'):
                self._sections["progress"] = ui.column().classes("w-full")
                self.run_area = ui.column().classes("tw-run-step-detail tw-panel w-full gap-3")
                with ui.expansion('历史尝试', icon='history').classes('tw-run-history-expansion w-full'):
                    self._sections["history"] = ui.column().classes("w-full")
            with ui.tab_panel('logs').classes('tw-run-log-placeholder'):
                # The sibling log host retains its cursor across tab changes.
                pass
            with ui.tab_panel('results'):
                self._sections["results"] = ui.column().classes("w-full")
            with ui.tab_panel('inputs'):
                self._sections["inputs"] = ui.column().classes("w-full")
            with ui.tab_panel('snapshot'):
                self._sections["snapshot"] = ui.column().classes("w-full")


    def render_progress(self, run, definition):
        progress = run_progress(run)
        snapshot = json.loads(run.get('definition_json') or '{}')
        flow = snapshot.get('flow')
        controlled = flow is not None and progress.total is None
        with ui.card().classes("tw-run-progress-card w-full"):
            with ui.row().classes("w-full justify-between items-center flex-wrap gap-2"):
                with ui.row().classes('items-center gap-3'):
                    ui.label("步骤进度").classes("text-lg font-semibold")
                    if run.get('mode') == 'EXECUTION' and not run.get('sequence_run_id'):
                        self.button('预填参数', lambda r=run: self.edit_prefills(r))
                ui.label(progress.count_label).classes("text-sm text-gray-500")
            if progress.current_nodes:
                ui.label(progress.current_label).classes("text-sm text-gray-500")
            if progress.fraction is not None:
                ui.linear_progress(progress.fraction, show_value=False).props("rounded size=7px color=primary").classes("w-full")
            if flow is None:
                flow = {'version': 2, 'root': {'id': 'root', 'kind': 'sequence', 'children': [
                    {'id': step['step_id'], 'kind': 'action', 'step_id': step['step_id']}
                    for step in definition]}}
            selected_id = (self.state.selected_step_id
                           if self.state.selected_step_run_id == run['run_id']
                           else self.default_step_id(run, definition))

            def paint_paths(paths, selected_scope):
                self._step_cards = {}
                def render_action(step, card):
                    self._step_cards.setdefault(step["step_id"], []).append(card)
                    attempts = (paths.attempts(step['step_id']) if selected_scope else
                                [a for a in run['attempts'] if a['step_id'] == step['step_id'] and a['valid']])
                    status = attempts[-1]['status'] if attempts else None
                    status_class = {'SUCCEEDED': 'succeeded', 'FAILED': 'failed', 'UNKNOWN': 'unknown',
                                    'RUNNING': 'running'}.get(status, 'pending')
                    card.classes('tw-run-flow-node is-' + status_class)
                    mark = paths.step_marks[step['step_id']]
                    label = STATUS.get(status, {'skipped': '未命中', 'not-entered': '未进入循环'}.get(mark.state, '尚未执行'))
                    if controlled and attempts:
                        prefix = '当前视角' if selected_scope else '最近一次'
                        label = f'{prefix}：{label} · 有效尝试 {len(attempts)} 次'
                    ui.label(label).classes('tw-flow-node-meta')
                    if status == 'SUCCEEDED':
                        if selected_scope:
                            self.button('查看结果', lambda r=run, st=step, aid=attempts[-1]['attempt_id']:
                                        self.step_result_dialog(r, st, aid), flat=True)
                        else:
                            self.button('查看结果', lambda r=run, st=step: self.step_result_dialog(r, st), flat=True)
                    elif status in {'FAILED', 'UNKNOWN'}:
                        self.button('查看错误', lambda a=attempts[-1], st=step: self.step_error_dialog(a, st), flat=True)

                self._flow_tree = FlowTree(definition, self.state.selected_step_id or selected_id,
                             lambda sid: self.select_step(run['run_id'], sid), None, None, None,
                             read_only=True, render_action=render_action, paths=paths)
                self._flow_tree.render(flow)

            render_execution_canvas(flow, run, self._path_scopes, paint_paths)

        if controlled:
            with ui.card().classes("w-full tw-flow-history"):
                ui.label("流程路径与逐轮结果").classes("text-lg font-semibold")
                snapshot = json.loads(run['definition_json'])
                limits = flow_limits(snapshot['flow'])
                cursor = json.loads(run.get('flow_cursor_json') or '{}')
                ui.label(f"动作尝试 {len(run['attempts'])} / 100000 · 控制访问 {cursor.get('control_visits', 0)} / 1000000").classes("text-xs text-gray-500")
                for instance in run.get('flow_instances', []):
                    payload = json.loads(instance.get('payload_json') or '{}')
                    kind = instance['kind']
                    if kind == 'action':
                        step_name = next((item['name'] for item in definition if item['step_id'] == instance['node_id']), instance['node_id'])
                        title = f"{round_label(instance['execution_path'])} · {step_name} · {STATUS.get(instance['status'], instance['status'])}"
                    else:
                        detail = (f"选择 {payload['selected']}" if 'selected' in payload else
                                  f"{len(payload['items'])} 项" if 'items' in payload else
                                  f"已执行 {payload['completed']} 轮" if 'completed' in payload else '')
                        if kind in {'foreach', 'loop'}:
                            detail += f" / 上限 {limits.get(instance['node_id'], '?')}"
                        title = f"{round_label(instance['execution_path'])} · {kind} · {detail} · {STATUS.get(instance['status'], instance['status'])}"
                    with ui.row().classes("w-full items-center gap-2"):
                        ui.label(title).classes("text-sm")
                        if instance.get('error_code'):
                            ui.label('超出上限 · 需人工处理' if instance['error_code'] == 'LOOP_LIMIT_EXCEEDED'
                                     else instance['error_code']).classes("text-sm text-red-700")
                        if kind == 'action' and instance.get('attempt_id'):
                            step = next((item for item in definition if item['step_id'] == instance['node_id']), None)
                            if step and instance['status'] == 'SUCCEEDED':
                                self.button('查看本轮结果', lambda aid=instance['attempt_id'], st=step, r=run:
                                            self.step_result_dialog(r, st, aid), flat=True)

    def render_history(self, run, definition):
        if self._history_card is None or self._history_card.is_deleted:
            with ui.card().classes('tw-run-history w-full') as self._history_card:
                ui.label('历史尝试').classes('text-lg font-semibold')
                self._history_empty = ui.label('暂无步骤尝试记录。').classes('text-sm text-gray-500')
                self._history_items = ui.column().classes('w-full')
            self._history_rows.clear()
        attempts = run.get('attempts', [])
        self._history_empty.set_visibility(not attempts)
        retained = {attempt['attempt_id'] for attempt in attempts}
        for attempt_id in list(self._history_rows):
            if attempt_id not in retained:
                self._history_rows.pop(attempt_id)['expansion'].delete()
        for index, attempt in enumerate(reversed(attempts)):
            attempt_id = attempt['attempt_id']
            step_name = next((item['name'] for item in definition if item['step_id'] == attempt['step_id']), attempt['step_id'])
            valid_label = '当前有效' if attempt.get('valid') else '已失效'
            title = f"{round_label(attempt.get('execution_path'))} · 尝试 {attempt['attempt_no']} · {step_name} · {STATUS.get(attempt['status'], attempt['status'])} · {valid_label}"
            row = self._history_rows.get(attempt_id)
            if row is None:
                with self._history_items:
                    with ui.expansion(title, icon='history').classes('tw-history-attempt w-full') as expansion:
                        content = ui.column().classes('w-full')
                        self._render_attempt_logs(run, definition, attempt)
                row = self._history_rows[attempt_id] = {'expansion': expansion, 'content': content, 'signature': None}
            row['expansion'].set_text(title)
            row['expansion'].move(self._history_items, index)
            refs = [ref for ref in run.get('results', []) if ref.get('attempt_id') == attempt_id]
            signature = document_text([attempt, refs, definition])
            if row['signature'] != signature:
                row['content'].clear()
                with row['content']:
                    self._render_attempt(run, definition, attempt, valid_label)
                row['signature'] = signature

    def _render_attempt(self, run, definition, attempt, valid_label):
        ui.label(f"开始：{local_run_time(attempt.get('started_at'))} · 结束：{local_run_time(attempt.get('finished_at'))}").classes("text-xs text-gray-500")
        ui.label("有效状态：" + valid_label).classes("text-sm text-gray-600")
        ui.label("本次输入").classes("font-medium mt-2")
        ui.code(attempt.get("input_summary_json") or "{}", language="json").classes("w-full")
        attempt_refs = [ref for ref in run.get("results", []) if ref.get("attempt_id") == attempt["attempt_id"]]
        ui.label("输出与结果引用").classes("font-medium mt-2")
        if not attempt_refs:
            ui.label("此尝试没有保存输出引用。")
        for ref in attempt_refs:
            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                ui.label(result_reference_summary(ref))
                attempt_step = next((item for item in definition if item["step_id"] == attempt["step_id"]), None)
                if attempt_step and ref.get("state") == "AVAILABLE":
                    self.button("查看结果", lambda r=run, st=attempt_step, aid=attempt["attempt_id"]: self.step_result_dialog(r, st, aid))
        ui.label("错误").classes("font-medium mt-2")
        ui.label(attempt.get("error_code") or "无错误代码")
        ui.label(attempt.get("error_summary") or "无错误摘要").classes("whitespace-pre-wrap")

    def _render_attempt_logs(self, run, definition, attempt):
        ui.label('本次尝试日志').classes('font-medium mt-2')
        logs = ui.column().classes('w-full')
        history_identity = (self.page_generation(), self.page(), run["run_id"])
        load_state = HistoryLoadState(history_identity)
        async def load_attempt_logs(target=attempt, area=logs, source_run=run, request_state=load_state):
            def identity():
                return (self.page_generation(), self.page(), self.run_id)
            token = request_state.begin(identity(), visible=not area.is_deleted)
            if token is None:
                return
            try:
                area.clear()
                with area:
                    ui.label("正在读取本次尝试日志…").classes("text-sm text-gray-500")
                events = await self.controller.call("run.events", run_id=source_run["run_id"])
                if not request_state.accepts(token, identity(), visible=not area.is_deleted):
                    return
                selected_events = [event for event in events if event.get("attempt_id") == target["attempt_id"]]
                area.clear()
                with area:
                    self.render_log_text(document_text(readable_metadata(selected_events, step_names(source_run, definition))))
            finally:
                request_state.finish(token)
        ui.button("加载尝试日志", on_click=load_attempt_logs).props("flat dense")

    def render_results(self, run, definition):
        names = step_names(run, definition)
        attempts = [attempt for attempt in run.get('attempts', []) if attempt.get('valid')]
        with ui.column().classes('tw-panel tw-run-results-panel w-full gap-3'):
            ui.label('当前有效结果').classes('text-lg font-semibold')
            available = False
            for attempt in attempts:
                refs = [ref for ref in run.get('results', []) if ref['attempt_id'] == attempt['attempt_id']]
                if not refs:
                    continue
                available = True
                with ui.column().classes('tw-run-result-row w-full gap-2'):
                    with ui.row().classes('w-full items-center justify-between gap-2 flex-wrap'):
                        with ui.column().classes('gap-1 min-w-0'):
                            ui.label(names.get(attempt['step_id'], '步骤')).classes('font-medium')
                            ui.label(f"{round_label(attempt.get('execution_path'))} · 尝试 {attempt['attempt_no']}").classes('text-xs text-gray-500')
                        if any(ref.get('state') == 'AVAILABLE' for ref in refs):
                            step = next((item for item in definition if item['step_id'] == attempt['step_id']),
                                        {'step_id': attempt['step_id'], 'task_id': run['task_id'], 'name': names.get(attempt['step_id'], '步骤')})
                            self.button('查看结果', lambda r=run, st=step, aid=attempt['attempt_id']: self.step_result_dialog(r, st, aid))
                    for ref in refs:
                        ui.label(result_reference_summary(ref)).classes('text-sm text-gray-500')
            if not available:
                ui.label('当前尝试暂无已保存结果').classes('text-sm text-gray-500')

    async def edit_prefills(self, run):
        from taskweave.desktop.components.startup_inputs import StartupInputs
        from taskweave.presentation.startup_inputs import StartupInputDraft
        from taskweave.core.validation import TaskError
        from uuid import uuid4
        run_id = run['run_id']
        values = await self.controller.execution_prefills(run_id)
        frozen = await self.controller.call('run.get', run_id=run_id, projection='snapshot')
        snapshot = json.loads(frozen['definition_json'])
        draft = StartupInputDraft()
        draft.task.replace_edits(values['task'])
        for sid, supplied in values['steps'].items():
            from taskweave.presentation.debug import InputScopeDraft
            draft.steps[sid] = InputScopeDraft()
            draft.steps[sid].replace_edits(supplied)
        environment = type('FixedEnvironment', (), {'value': run['environment_id'], 'on_value_change': lambda *args: None})()
        # Keep the dialog attached when the progress card changes.
        with ui.context.client.layout:
            dialog = ui.dialog()
        with dialog, ui.card().classes('w-full max-w-2xl'):
            ui.label('预填参数').classes('text-lg font-semibold')
            ui.label('保存后用于后续执行和重跑；留空的必录项在执行时提示填写。').classes('text-sm text-gray-500')
            form = StartupInputs(self.controller)
            await form.render(snapshot['steps'], environment,
                task_schema=json.loads(snapshot['task']['input_schema_json']), draft=draft)
            hint = ui.label().classes('text-sm text-red-700')
            async def save():
                save_button.disable()
                try:
                    await self.controller.call('run.prefills.save', run_id=run_id, command_id=str(uuid4()),
                        inputs=form.task_values(), step_inputs=form.step_values())
                    dialog.close()
                    ui.notify('预填参数已保存')
                except (TaskError, ValueError, TypeError) as exc:
                    hint.set_text(str(exc))
                finally:
                    if not save_button.is_deleted:
                        save_button.enable()
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('取消', on_click=dialog.close).props('flat')
                save_button = ui.button('保存', on_click=save)
        dialog.open()

    def render_inputs(self, run, definition):
        names = step_names(run, definition)
        with ui.column().classes('tw-panel tw-run-inputs-panel w-full gap-3'):
            ui.label('本次运行输入').classes('text-lg font-semibold')
            # Use stored display summaries, never raw input or request values.
            ui.code(run.get('input_summary_json') or '{}', language='json').classes('w-full')
            for attempt in run.get('attempts', []):
                if not attempt.get('valid'):
                    continue
                with ui.expansion(f"{names.get(attempt['step_id'], '步骤')} · {round_label(attempt.get('execution_path'))} · 尝试 {attempt['attempt_no']}", icon='input').classes('w-full'):
                    ui.code(attempt.get('input_summary_json') or '{}', language='json').classes('w-full')

    def render_snapshot(self, run):
        with ui.column().classes('tw-panel tw-run-snapshot-panel w-full gap-3'):
            with ui.row().classes('w-full items-center justify-between gap-2'):
                ui.label('执行时快照').classes('text-lg font-semibold')
                ui.badge('只读').props('color=grey-2 text-color=grey-7')
            if run.get('definition_json'):
                snapshot = json.loads(run['definition_json'])
                task = snapshot.get('task', {})
                steps = snapshot.get('steps', [])
                with ui.column().classes('w-full gap-1'):
                    ui.label(task.get('name') or '任务定义').classes('font-semibold')
                    if task.get('description'):
                        ui.label(task['description']).classes('text-sm text-gray-500 whitespace-pre-wrap')
                with ui.row().classes('tw-run-snapshot-meta w-full gap-4 flex-wrap'):
                    ui.label(f'{len(steps)} 个步骤').classes('text-sm text-gray-500')
                    definition_hash = run.get('definition_hash') or ''
                    ui.label('定义版本：' + (definition_hash[:12] or '未记录')).classes('text-sm text-gray-500').tooltip(definition_hash)
                for index, step in enumerate(steps, 1):
                    with ui.expansion(f"{index:02d} · {step.get('name') or '步骤'}", icon='code').classes('tw-run-frozen-step w-full'):
                        if step.get('step_description'):
                            ui.label('步骤描述').classes('text-sm font-medium')
                            ui.label(step['step_description']).classes('text-sm whitespace-pre-wrap')
                        if step.get('step_notes'):
                            ui.label('步骤说明').classes('text-sm font-medium')
                            ui.label(step['step_notes']).classes('text-sm whitespace-pre-wrap')
                        ui.label('步骤代码').classes('text-sm font-medium')
                        ui.code(step.get('step_content') or '', language='python').classes('w-full')
                with ui.expansion('完整原始定义', icon='data_object').classes('w-full'):
                    ui.code(run['definition_json'], language='json').classes('w-full')
            else:
                ui.label('本次运行尚未生成定义快照').classes('text-sm text-gray-500')
            with ui.expansion('插件版本与环境指纹', icon='inventory_2').classes('w-full'):
                request = json.loads(run.get('request_json') or '{}')
                ui.code(document_text({
                    'plugin_versions': json.loads(run.get('plugin_versions_json') or '{}'),
                    'environment_id': run.get('environment_id'),
                    'environment_hash': request.get('environment_hash'),
                }), language='json').classes('w-full')

    async def _refresh_after_batch_delete(self, changes, deleted):
        if self.page() not in {'run', 'executions'}:
            return
        if self.run_id in deleted:
            self.interaction.select_run(None)
            self.execution_signature = None
        await self.refresh(changes=changes)

    async def refresh(self, *, force=True, changes=None, more=False):
        if self.page() not in {"run", "executions"}:
            return
        page_identity = lambda: (self.page_generation(), self.page())
        self.batch.set_scope((page_identity(), tuple(self.state.task_ids),
                              tuple(self.state.statuses), self.state.search_query))
        request = self.interaction.begin_refresh(page_identity())
        if await self.render_rows(force=force, changes=changes, more=more) is False:
            return
        if not self.interaction.accepts_refresh(request, page_identity()):
            return
        identity = self.interaction.detail_token(request, page_identity())
        def current_run_page():
            return self.interaction.accepts_detail(identity, page_identity())
        if not current_run_page():
            return
        if self.run_area is None:
            self.run_signature = None
            return
        selected = self._current_runs.get(self.run_id)
        if selected and selected.get("execution_kind") == "sequence":
            return
        run = self.interaction.active_run or (
            await self.controller.call("run.get", run_id=self.run_id, projection="progress")
            if self.run_id
            else None
        )
        if not current_run_page():
            return
        selected_id = self.state.selected_step_id
        attempts = [a for a in run.get('attempts', []) if a['step_id'] == selected_id] if run else []
        attempt_ids = {a['attempt_id'] for a in attempts}
        unsafe = any(a.get('valid') and (a['status'] == 'UNKNOWN' or
                     a['status'] == 'FAILED' and a.get('effect_state') in {'UNKNOWN', 'SUCCEEDED'})
                     for a in (run or {}).get('attempts', []))
        signature = document_text([
            {key: run.get(key) for key in ('run_id', 'status', 'wait_until', 'waiting_step_id',
                'definition_json', 'request_json', 'waiting_input_header', 'environment_id')} if run else None,
            self.state.selected_step_run_id, selected_id, attempts, unsafe,
            [ref for ref in (run or {}).get('results', []) if ref.get('attempt_id') in attempt_ids]])
        if signature == getattr(self, "run_signature", None):
            return
        area = self.run_area
        # Async input lookup may finish after a newer refresh. Keep its controls
        # outside the mounted step until the complete view is accepted.
        with ui.context.client.layout:
            content = ui.column().classes('w-full gap-3')
        content.set_visibility(False)
        countdown = None
        committed = False
        try:
            with content:
                if not self.run_id:
                    return
                await self.pending_inputs(run)
                if not current_run_page():
                    return
                with ui.row().classes('w-full justify-between items-center'):
                    ui.label('运行状态：' + STATUS[run['status']]).classes('text-lg font-medium')
                if run["waiting_step_id"] and run["wait_until"]:
                    deadline = datetime.fromisoformat(run['wait_until'])
                    remaining = max(0, int((deadline - datetime.now(timezone.utc)).total_seconds()) + 1)
                    suffix = "（已暂停，不会自动开始）" if run["status"] != "RUNNING" else ""
                    countdown = ui.label(f"等待步骤间隔 · 剩余 {remaining} 秒{suffix}").classes("text-amber-700")
                definition = (
                    json.loads(run["definition_json"])
                    if run["definition_json"]
                    else {
                        "steps": await self.controller.call(
                            "step.list", task_id=run["task_id"]
                        )
                    }
                )
                if not current_run_page():
                    return
                selected_id = self.selected_step(run, definition["steps"])
                identity = self.interaction.detail_token(request, page_identity())
                selected = next((step for step in definition["steps"] if step["step_id"] == selected_id), None)
                if selected is None:
                    ui.label("该执行没有可查看的步骤")
                else:
                    step = selected
                    attempts = [a for a in run["attempts"] if a["step_id"] == step["step_id"]]
                    latest = next((a for a in reversed(attempts) if a["valid"]), None)
                    step_status = STATUS.get(latest["status"], latest["status"]) if latest else "未执行"
                    with ui.card().classes("tw-selected-step-card w-full"):
                        with ui.row().classes("w-full items-center justify-between gap-3 flex-wrap"):
                            with ui.row().classes("items-center gap-3"):
                                ui.icon("article").classes("text-blue-600")
                                with ui.column().classes("gap-0"):
                                    ui.label(f"{definition['steps'].index(step) + 1:02d} · {step['name']}").classes("text-lg font-semibold")
                                    ui.label("所选步骤").classes("text-sm text-gray-500")
                            ui.label(step_status).classes("tw-status " + ("tw-status-" + latest["status"].lower() if latest else "tw-status-ready"))
                        with ui.row().classes("w-full items-center justify-between gap-3 flex-wrap mt-3"):
                            ui.label(f"前置间隔：{step.get('delay_after_previous_seconds', 0)} 秒").classes("text-sm text-gray-500")
                            with ui.row().classes("items-center gap-2 flex-wrap"):
                                unsafe = any(
                                    attempt["valid"] and (
                                        attempt["status"] == "UNKNOWN"
                                        or attempt["status"] == "FAILED" and attempt.get("effect_state") in {"UNKNOWN", "SUCCEEDED"}
                                    )
                                    for attempt in run["attempts"]
                                )
                                if run["status"] in {"READY", "PAUSED", "FAILED", "INTERRUPTED", "SUCCEEDED"} and not unsafe:
                                    self.button("执行到此步骤…", lambda r=run, st=step: self.choose_run_step(r, st), primary=True)
                                if latest and latest["status"] == "SUCCEEDED":
                                    self.button("查看结果", lambda r=run, st=step, aid=latest["attempt_id"]: self.step_result_dialog(r, st, aid))
                                elif latest and latest["status"] in {"FAILED", "UNKNOWN"}:
                                    self.button("查看错误", lambda a=latest, st=step: self.step_error_dialog(a, st))
                        if latest is None:
                            ui.label("此步骤尚未执行，因此还没有输入、输出或步骤日志。").classes("tw-empty-step-state mt-3")
                        else:
                            ui.label(f"尝试 {latest['attempt_no']} · {step_status}" + (" · 当前有效" if latest["valid"] else " · 已失效")).classes("text-sm text-gray-500 mt-3")
                            with ui.row().classes("tw-step-execution-info w-full gap-4 flex-wrap"):
                                ui.label(f"开始：{local_run_time(latest.get('started_at'))}").classes("text-sm text-gray-500")
                                ui.label(f"结束：{local_run_time(latest.get('finished_at'))}").classes("text-sm text-gray-500")
                                ui.label(f"结果引用：{sum(ref.get('total', 1) for ref in run.get('results', []) if ref.get('attempt_id') == latest['attempt_id'])}").classes("text-sm text-gray-500")
                            with ui.column().classes("tw-step-result-info w-full gap-2 mt-3"):
                                ui.label("错误 / 核对").classes("font-medium")
                                ui.label(latest["error_code"] or "无错误").classes("text-sm")
                                ui.label(latest["error_summary"] or "").classes("whitespace-pre-wrap text-sm")
                                if run["status"] in {"INTERRUPTED", "FAILED"} and latest["valid"] and (
                                    latest["status"] == "UNKNOWN"
                                    or latest["status"] == "FAILED" and latest["effect_state"] in {"UNKNOWN", "SUCCEEDED"}
                                ):
                                    self.button("核对外部业务结果", lambda a=latest: self.reconcile_dialog(a))
                        if len(attempts) > 1:
                            with ui.expansion(f"历史尝试 · {len(attempts)}", icon="history"):
                                for attempt in reversed(attempts[:-1]):
                                    ui.label(f"尝试 {attempt['attempt_no']} · {STATUS[attempt['status']]}" + (" · 已失效" if not attempt["valid"] else " · 当前有效"))
            if not current_run_page() or area is not self.run_area or area.is_deleted:
                return
            area.clear()
            content.move(area)
            content.set_visibility(True)
            self.countdown_label = countdown
            if countdown and remaining:
                # Use the browser clock until this label is unmounted or the deadline arrives.
                ui.run_javascript(f"""requestAnimationFrame(() => {{
                    const label = document.getElementById('c{countdown.id}');
                    if (!label) return;
                    const update = () => {{
                        if (!label.isConnected) return;
                        const seconds = Math.max(0, Math.ceil(({int(deadline.timestamp() * 1000)} - Date.now()) / 1000));
                        label.textContent = '等待步骤间隔 · 剩余 ' + seconds + ' 秒' + {json.dumps(suffix)};
                        if (seconds) setTimeout(update, 1000);
                    }};
                    update();
                }})""")
            self.run_signature = signature
            committed = True
        finally:
            if not committed and not content.is_deleted:
                content.delete()
        self.render_run_logs(run, definition)

    def render_run_logs(self, run, definition):
        key = (self.page_generation(), self.page(), run['run_id'])
        if self._logs_host is None or self._logs_host.is_deleted:
            # The log host keeps its cursor while the step detail changes.
            with self.execution_rows.parent_slot.parent:
                self._logs_host = ui.column().classes('tw-run-logs-host w-full')
        self._logs_host.set_visibility(self._run_details_visible)
        if key == self._logs_key:
            return
        if self._live_logs is not None:
            self._live_logs.dispose()
        self._logs_key = key
        self._logs_host.clear()
        host = self._logs_host
        def current():
            return not host.is_deleted and key == (self.page_generation(), self.page(), self.run_id)
        with host, ui.card().classes('tw-run-logs w-full mt-3') as logs_card:
            ui.label('运行日志').classes('font-semibold')
            names = step_names(run, definition['steps'])
            self._live_logs = LiveRunLogs(self.controller, run['run_id'], current,
                allowed=lambda: self.visible and self._run_details_visible,
                names=names)
            log_area = ui.column().classes('w-full')
            load_state = HistoryLoadState(key)
            async def load_logs(*, full=False):
                identity = lambda: (self.page_generation(), self.page(), self.run_id)
                generation = self._detail_generation
                def mounted():
                    return (current() and self.run_area is not None and not self.run_area.is_deleted
                            and generation == self._detail_generation)
                token = load_state.begin(identity(), visible=mounted())
                if token is None:
                    return
                load_button.disable()
                try:
                    events = await self.controller.call('run.events', run_id=run['run_id'])
                    text = await asyncio.to_thread(lambda: document_text(readable_metadata(events, names)))
                    if not load_state.accepts(token, identity(), visible=mounted() and not logs_card.is_deleted):
                        return
                    if full:
                        with ui.context.client.layout, ui.dialog() as dialog, ui.card().classes('w-full max-w-5xl'):
                            ui.label('完整运行日志').classes('text-lg font-semibold')
                            self.render_log_text(text)
                            ui.button('关闭', on_click=dialog.close).props('outline')
                        dialog.open()
                    else:
                        log_area.clear()
                        with log_area:
                            self.render_log_text(text)
                finally:
                    load_state.finish(token)
                    if not load_button.is_deleted:
                        load_button.enable()
            self.load_run_logs = load_logs
            with ui.row().classes('items-center gap-2 flex-wrap'):
                load_button = ui.button('查看 / 刷新日志', on_click=load_logs).props('flat')
                ui.button('查看完整日志', on_click=lambda: load_logs(full=True)).props('flat')

    def render_log_text(self, text):
        render_log_text(self.controller, self.button, text)
