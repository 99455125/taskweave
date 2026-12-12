"""Task sequence editor and durable execution progress page."""

import asyncio
import json
import inspect
from copy import deepcopy
from uuid import uuid4

from nicegui import ui

from taskweave.core.validation import TaskError
from taskweave.desktop.components.sequence_execution import LABELS
from taskweave.desktop.display import step_names
from taskweave.desktop.pages.base import Page
from taskweave.presentation.sequences import SequenceDraft
from taskweave.core.task_flow import conditional_branches
from taskweave.desktop.components.sequence_flow_editor import SequenceFlowEditor
from taskweave.desktop.components.startup_inputs import StartupInputs
from taskweave.presentation.debug import InputScopeDraft
from taskweave.presentation.startup_inputs import StartupInputDraft, reusable_startup_values


class SequencesPage(Page):
    def __init__(self, controller, button, repaint, *, identity, execution=False, open_task=None):
        self.controller, self.button, self.repaint = controller, button, repaint
        self.identity = identity
        self.open_task = open_task
        self.execution = execution
        self.on_started = repaint if execution else None
        self.draft = SequenceDraft()
        self.flow_editor = SequenceFlowEditor(self)
        self.tasks = []
        self.steps = {}
        self.flows = {}
        self.environments = []
        self.definitions = []
        self.progress_area = None
        self.progress_snapshot = None
        self._progress_runs = {}
        self._progress_path_scopes = {}
        self._progress_select = self._progress_empty = self._progress_detail = None
        self._progress_lock = asyncio.Lock()
        self.invalid_literals = set()
        self.literal_text = {}
        self.selected_node_id = None
        self.active_section = "flow"
        self.node_section = "task"
        self.startup_drafts = {}
        self.startup_views = {}
        self.sidebar = self.detail_area = self.header_area = None
        self.flow_area = self.node_area = self.tabs = None
        self.definition_rows = {}
        self.empty_definitions = None
        self._generation = 0
        self._disposed = False

    def dispose(self):
        self._disposed = True
        self._generation += 1
        self.flow_editor.dispose()
        self.progress_area = None
        self.progress_snapshot = None

    def _origin(self):
        return self._generation, self.identity()

    def _current(self, origin):
        return not self._disposed and self._origin() == origin

    def _guard(self, handler):
        """Ignore late events from a replaced detail or field group."""
        origin, owner = self._origin(), ui.context.slot.parent
        if inspect.iscoroutinefunction(handler):
            async def async_handler(event):
                if self._current(origin) and not owner.is_deleted:
                    await handler(event)
            return async_handler
        def sync_handler(event):
            if self._current(origin) and not owner.is_deleted:
                return handler(event)
        return sync_handler

    async def _load(self):
        self.tasks = await self.controller.call("task.list")
        self.environments = await self.controller.call("environment.list")
        self.definitions = await self.controller.call("sequence.list")
        self.steps = {task["task_id"]: await self.controller.call("step.list", task_id=task["task_id"])
                      for task in self.tasks}
        descriptions = {task['task_id']: await self.controller.call('task.flow.describe', task_id=task['task_id'])
                        for task in self.tasks}
        self.flows = {key: item['flow'] for key, item in descriptions.items()}

    def _task_name(self, task_id):
        return next((task["name"] for task in self.tasks if task["task_id"] == task_id), "已删除任务")

    def _task_status(self, task_id):
        steps = self.steps.get(task_id, [])
        confirmed = bool(steps) and all(step['validation_state'] == 'VALIDATED' for step in steps)
        return '任务已确认' if confirmed else '任务待确认'

    async def render(self):
        self._disposed = False
        await self._load()
        with ui.row().classes("w-full justify-between items-center"):
            ui.label("任务组合").classes("text-xl font-semibold")
            self.button("新建组合", self.new, primary=True, icon="add")
        with ui.element("div").classes("tw-sequence-layout w-full"):
            with ui.column().classes("tw-panel tw-sequence-sidebar gap-2") as self.sidebar:
                ui.label("已保存组合").classes("font-semibold mb-2")
                self.empty_definitions = ui.label("暂无组合").classes("text-gray-500")
            self.definition_rows = {}
            self._sync_definitions()
            with ui.column().classes("tw-sequence-workspace w-full gap-4") as self.detail_area:
                await self._render_editor()
                await self.refresh_progress()

    def _sync_definitions(self):
        if self.sidebar is None or self.sidebar.is_deleted:
            return
        ids = {item['sequence_id'] for item in self.definitions}
        for identity in list(self.definition_rows):
            if identity not in ids:
                self.definition_rows.pop(identity)[0].delete()
        for definition in self.definitions:
            identity = definition['sequence_id']
            if identity not in self.definition_rows:
                async def open_saved(sequence_id=identity):
                    item = next(item for item in self.definitions if item['sequence_id'] == sequence_id)
                    await self.open_definition(item)
                with self.sidebar, ui.column().classes('tw-sequence-definition w-full gap-1') as row:
                    button = self.button(definition['name'], open_saved, flat=True).classes('w-full text-left')
                    count = ui.label().classes('text-xs text-gray-500 px-3 pb-2')
                self.definition_rows[identity] = row, button, count
            row, button, count = self.definition_rows[identity]
            button.set_text(definition['name'])
            count.set_text(f"{len(definition['nodes'])} 个任务")
            selected = identity == self.draft.sequence_id
            row.classes(add='is-selected' if selected else '', remove='' if selected else 'is-selected')
        self.empty_definitions.set_visibility(not self.definitions)

    async def _replace_detail(self):
        self._generation += 1
        self.flow_editor.dispose()
        self._sync_definitions()
        if self.detail_area is None or self.detail_area.is_deleted:
            return
        self.detail_area.clear()
        with self.detail_area:
            await self._render_editor()
        await self.refresh_progress()

    async def refresh_structure(self):
        if self.flow_area is not None and not self.flow_area.is_deleted:
            self.flow_editor.refresh()
        await self.refresh_node_editor()

    async def refresh_node_editor(self):
        if self.node_area is not None and not self.node_area.is_deleted:
            self.node_area.clear()
            with self.node_area:
                await self._render_node_editor()

    async def new(self):
        self.flow_editor.reset()
        self.flow_editor.views.pop('new', None)
        self.draft.reset()
        self.startup_drafts.clear()
        self.startup_views.clear()
        self.invalid_literals.clear()
        self.literal_text.clear()
        self.selected_node_id = None
        self.active_section = "flow"
        self.node_section = "task"
        await self._replace_detail()

    async def open_definition(self, definition):
        if definition['sequence_id'] == self.draft.sequence_id:
            return
        self.draft.load(definition)
        self.flow_editor.reset()
        self.startup_drafts.clear()
        self.startup_views.clear()
        self.invalid_literals.clear()
        self.literal_text.clear()
        self.selected_node_id = None
        self.active_section = "flow"
        self.node_section = "task"
        await self._replace_detail()

    async def _render_editor(self):
        draft = self.draft
        ids = {node["node_id"] for node in draft.nodes}
        if self.selected_node_id not in ids:
            self.selected_node_id = draft.nodes[0]["node_id"] if draft.nodes else None
        with ui.row().classes("tw-sequence-header w-full items-center justify-between") as self.header_area:
            with ui.column().classes('gap-1 grow min-w-0'):
                self.title = ui.label(draft.name or "新建组合").classes("text-xl font-semibold")
                self.revision_label = ui.label().classes('tw-badge')
            with ui.row().classes("items-center gap-2 flex-wrap"):
                self.clear_runs_button = self.button("清理运行", self.confirm_clear_runs, flat=True)
                self.delete_button = self.button("删除定义", self.confirm_delete_definition, flat=True).classes("tw-danger")
                self.button("保存组合", self.save, icon="save")
                self.button("调试组合", self.launch_dialog, primary=True, icon="bug_report")
        self._update_header()
        with ui.tabs(value=self.active_section).classes('tw-sequence-tabs tw-step-workspace-tabs w-full') as tabs:
            self.tabs = tabs
            ui.tab('flow', label='任务编排')
            ui.tab('basic', label='基础配置')
            ui.tab('debug', label='调试')
        def select_section(event):
            if self.active_section == event.value:
                return
            self.active_section = event.value
            if event.value == 'debug':
                return self.refresh_progress()
        tabs.on_value_change(self._guard(select_section))
        self.progress_snapshot = None
        self._progress_runs.clear()
        self._progress_select = self._progress_empty = self._progress_detail = None
        with ui.tab_panels(tabs, value=self.active_section).classes('tw-sequence-outer-panels w-full'):
            with ui.tab_panel('flow').classes('tw-sequence-flow w-full gap-4'):
                with ui.column().classes('w-full') as self.flow_area:
                    await self._render_flow()
                with ui.column().classes('w-full') as self.node_area:
                    await self._render_node_editor()
            with ui.tab_panel('basic').classes('tw-panel tw-editor-body'):
                ui.input("组合名称", value=draft.name,
                    on_change=self._guard(lambda event: setattr(draft, "name", event.value or ""))).classes("w-full")
                ui.textarea("说明", value=draft.description,
                    on_change=self._guard(lambda event: setattr(draft, "description", event.value or "")))\
                    .props("outlined autogrow").classes("w-full")
                with ui.expansion("组合启动输入 Schema", icon="data_object").classes("w-full"):
                    ui.textarea("Schema（JSON）", value=draft.input_schema_text,
                        on_change=self._guard(lambda event: setattr(draft, "input_schema_text", event.value or "")))\
                        .props("outlined autogrow").classes("w-full")
            with ui.tab_panel('debug').classes('tw-sequence-history w-full'):
                self.progress_area = ui.column().classes('tw-panel w-full gap-3')

    def _update_header(self):
        if self.header_area is None or self.header_area.is_deleted:
            return
        self.title.set_text(self.draft.name or '新建组合')
        self.revision_label.set_text(f'v{self.draft.revision}')
        self.revision_label.set_visibility(self.draft.revision is not None)
        self.delete_button.set_visibility(bool(self.draft.sequence_id))
        self.clear_runs_button.set_visibility(bool(self.draft.sequence_id))

    async def _render_flow(self):
        self.flow_editor.render()

    async def _render_node_editor(self):
        if self.flow_editor.selected:
            with ui.column().classes("tw-panel tw-editor-panel w-full tw-editor-body"):
                self.flow_editor.render_configuration()
            return
        draft = self.draft
        with ui.column().classes("tw-panel tw-editor-panel w-full"):
            selected = next(((i, node) for i, node in enumerate(draft.nodes)
                             if node["node_id"] == self.selected_node_id), None)
            if selected:
                index, node = selected
                with ui.row().classes('tw-step-config-heading w-full items-center gap-3'):
                    ui.label(f"{index + 1:02d}").classes('tw-step-number')
                    ui.label(self._task_name(node['task_id'])).classes('text-lg font-semibold grow min-w-0')
                    ui.label(self._task_status(node['task_id'])).classes('tw-badge')
            with ui.tabs(value=self.node_section).classes("tw-sequence-node-tabs tw-step-workspace-tabs w-full") as tabs:
                ui.tab("task", label="任务配置")
                ui.tab("mapping", label="输入映射")
            tabs.on_value_change(self._guard(lambda event: setattr(self, "node_section", event.value)))
            with ui.tab_panels(tabs, value=self.node_section).classes("w-full tw-sequence-panels"):
                with ui.tab_panel("task").classes("tw-editor-body"):
                    if selected:
                        index, node = selected
                        with ui.row().classes("w-full items-center justify-between"):
                            ui.label(f"引用任务 · {len(self.steps.get(node['task_id'], []))} 个步骤").classes('text-sm text-gray-500')
                        task = next((item for item in self.tasks if item['task_id'] == node['task_id']), None)
                        if task and task.get('description'):
                            ui.label(task['description']).classes('text-sm whitespace-pre-wrap')
                        environment_options = {"": "默认环境"} | {
                            item["environment_id"]: item["name"] for item in self.environments}
                        ui.select(environment_options, value=node["environment_id"] or "", label="执行环境",
                            on_change=self._guard(lambda event, current=node: current.__setitem__("environment_id", event.value or None)))\
                            .classes("w-full")
                        with ui.row().classes("items-center gap-2"):
                            if draft.can_move(index, -1):
                                self.button("向前移动", lambda i=index: self.move_node(i, -1), flat=True, icon="arrow_back")
                            if draft.can_move(index, 1):
                                self.button("向后移动", lambda i=index: self.move_node(i, 1), flat=True, icon="arrow_forward")
                            self.button("移除任务", lambda i=index: self.remove_node(i), flat=True, icon="remove_circle_outline")
                    else:
                        ui.label("请选择或添加任务").classes("text-gray-500")
                with ui.tab_panel("mapping").classes("tw-editor-body"):
                    if selected:
                        index, node = selected
                        await self._node_mappings(index, node)
                    else:
                        ui.label("请选择或添加任务").classes("text-gray-500")

    async def launch_dialog(self, *, replay=None):
        origin = self._origin()
        views = {}
        drafts = {} if replay is not None else self.startup_drafts
        with ui.dialog() as dialog, ui.card().classes('tw-panel w-full max-w-3xl gap-4'):
            ui.label('执行组合' if self.execution else '调试组合').classes('text-lg font-semibold')
            ui.label(self.draft.name or '新建组合').classes('text-sm text-gray-500')
            mode = None
            if not self.execution:
                mode = ui.select({"auto": "整组试跑", "guided": "逐任务调试"},
                                 value="guided" if replay else "auto", label="调试方式").classes("w-full")
                ui.label("逐任务调试在每次任务调用前等待确认，并展示输入交接。").classes("text-sm text-gray-500")
            if replay is not None:
                ui.label("已带入上次的启动输入。新调试将从头执行，外部操作可能再次发生。") \
                    .classes("text-sm text-gray-500")
            launch_text = self.draft.launch_inputs_text if replay is None else json.dumps(
                replay["inputs"], ensure_ascii=False, indent=2)
            input_editor = ui.textarea('启动输入（JSON 对象）', value=launch_text) \
                .props('outlined autogrow').classes('w-full')
            if replay is None:
                input_editor.on_value_change(self._guard(
                    lambda event: setattr(self.draft, 'launch_inputs_text', event.value or '')))
                self.startup_views = views
            for index, node in enumerate(self.draft.nodes):
                task = next((item for item in self.tasks if item['task_id'] == node['task_id']), None)
                if task is None:
                    continue
                schema = json.loads(task['input_schema_json'])
                manual_schema = deepcopy(schema)
                for name, source in node['inputs'].items():
                    if source['kind'] == 'literal':
                        if name in manual_schema.get('properties', {}):
                            manual_schema['properties'][name]['default'] = source['value']
                    else:
                        manual_schema.get('properties', {}).pop(name, None)
                manual_schema['required'] = [name for name in schema.get('required', [])
                                             if name in manual_schema.get('properties', {})]
                steps = deepcopy(self.steps.get(node['task_id'], []))
                for step in steps:
                    bindings = step.setdefault('bindings', {})
                    for name, source in node['step_inputs'].get(step['step_id'], {}).items():
                        if source['kind'] == 'literal':
                            if name in step['input_schema'].get('properties', {}):
                                step['input_schema']['properties'][name]['default'] = source['value']
                        else:
                            bindings[name] = {'literal': None}
                    for name in schema.get('properties', {}):
                        if (name not in manual_schema.get('properties', {})
                                and 'default' not in step['input_schema'].get('properties', {}).get(name, {})):
                            bindings.setdefault(name, {'literal': None})
                environment_name = next((env["name"] for env in self.environments
                                         if env["environment_id"] == node["environment_id"]), "默认环境")
                title = f'{index + 1}. {task["name"]} · {environment_name}'
                with ui.expansion(title, value=False).classes('w-full border rounded'):
                    environment = ui.select({node['environment_id'] or '': '执行环境'},
                                            value=node['environment_id'] or '').classes('hidden')
                    draft = drafts.setdefault(node['node_id'], StartupInputDraft())
                    if replay is not None:
                        old_inputs = replay["snapshot"]["node_inputs"].get(node["node_id"], {})
                        task_values, omitted = reusable_startup_values(manual_schema, old_inputs)
                        draft.task.replace_edits(task_values)
                        omitted_fields = [f"任务输入 · {field}" for field in omitted]
                        old_steps = replay["snapshot"]["node_step_inputs"].get(node["node_id"], {})
                        for step in steps:
                            step_id = step["step_id"]
                            scope = draft.steps.setdefault(step_id, InputScopeDraft())
                            values, omitted = reusable_startup_values(
                                step["input_schema"], old_steps.get(step_id, {}), step["bindings"])
                            scope.replace_edits(values)
                            omitted_fields.extend(f'{step["name"]} · {field}' for field in omitted)
                        if omitted_fields:
                            ui.label("以下历史输入与当前配置不匹配，请核对：" + "、".join(omitted_fields)) \
                                .classes("text-sm text-amber-800")
                    view = StartupInputs(self.controller)
                    await view.render(steps, environment, task_schema=manual_schema, draft=draft,
                                      environments=self.environments)
                    if not self._current(origin):
                        dialog.close()
                        return
                    views[node['node_id']] = view
            async def launch():
                if not self._current(origin):
                    dialog.close()
                    return
                if replay is not None:
                    await self.start(guided=mode.value == "guided", launch_text=input_editor.value or "",
                                     startup_views=views)
                elif mode is not None and mode.value == "guided":
                    await self.start(guided=True)
                else:
                    await self.start()
                if not dialog.is_deleted:
                    dialog.close()
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('取消', on_click=dialog.close).props('flat no-caps')
                self.button('执行整个组合' if self.execution else '开始调试', launch, primary=True, icon='play_arrow')
        dialog.open()

    async def _node_mappings(self, index, node):
        task = next((item for item in self.tasks if item["task_id"] == node["task_id"]), None)
        fields = False
        if task:
            schema = json.loads(task["input_schema_json"])
            if schema.get("properties"):
                fields = True
                await self._target_fields(index, node, node["inputs"], schema, "任务输入", None)
        for step in self.steps.get(node["task_id"], []):
            available = {key: spec for key, spec in step["input_schema"].get("properties", {}).items()
                         if key not in step["bindings"]}
            if available:
                fields = True
                sources = node["step_inputs"].setdefault(step["step_id"], {})
                schema = {**step["input_schema"], "properties": available}
                await self._target_fields(index, node, sources, schema, f"步骤输入 · {step['name']}", step["step_id"])
        if not fields:
            ui.label("该任务没有需要配置的输入").classes("text-gray-500")

    async def select_node(self, node_id):
        if node_id == self.selected_node_id and not self.flow_editor.selected:
            return
        self.flow_editor.flush()
        self.flow_editor.reset()
        self.selected_node_id = node_id
        self.active_section = "flow"
        self.flow_editor.select_in_canvas()
        await self.refresh_node_editor()

    async def add_dialog(self, parent_id="root", index=None):
        origin = self._origin()
        try:
            self.flow_editor.flush()
        except TaskError as exc:
            self.flow_editor.feedback("插入失败：" + str(exc))
            return
        with ui.dialog() as dialog, ui.card().classes("tw-panel w-full max-w-lg gap-4"):
            ui.label("添加任务").classes("text-lg font-semibold")
            chooser = ui.select({task["task_id"]: task["name"] for task in self.tasks},
                                label="选择任务", with_input=True).classes("w-full")
            summary = ui.column().classes('tw-sequence-task-summary w-full gap-2')
            def show_summary(event):
                summary.clear()
                task = next((item for item in self.tasks if item['task_id'] == event.value), None)
                if task is None: return
                with summary:
                    ui.label(task['name']).classes('font-semibold')
                    if task.get('description'):
                        ui.label(task['description']).classes('text-sm whitespace-pre-wrap')
                    ui.label(f"{len(self.steps.get(task['task_id'], []))} 个步骤 · {self._task_status(task['task_id'])}").classes('text-sm text-gray-500')
            chooser.on_value_change(show_summary)
            async def add():
                if not self._current(origin):
                    dialog.close()
                    return
                try:
                    self.flow_editor.flush()
                    identity = self.draft.add(chooser.value, parent_id, index)
                except TaskError as exc:
                    error.set_text("插入失败：" + str(exc))
                    return
                self.flow_editor.reset()
                self.selected_node_id = identity
                self.active_section = "flow"
                self.node_section = "task"
                # Remove the backdrop before exposing the updated canvas to drag gestures.
                dialog.delete()
                await self.refresh_structure()
            error = ui.label("").classes("text-negative whitespace-pre-wrap")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=dialog.close).props("flat no-caps")
                self.button("添加到末尾" if index is None else "添加到此处", add, primary=True, icon="add")
        dialog.open()

    async def confirm_clear_runs(self):
        sequence_id = self.draft.sequence_id
        if not sequence_id:
            return
        origin = self._origin()
        with ui.dialog() as dialog, ui.card().classes("tw-confirm-dialog"):
            ui.label(f"清理组合“{self.draft.name}”的运行？").classes("tw-confirm-title")
            ui.label("删除本组合的执行、调试和子执行记录，以及对应日志和结果。组合定义会保留。删除后无法恢复。").classes("tw-confirm-description")
            with ui.row().classes("tw-confirm-actions"):
                ui.button("取消", on_click=lambda: dialog.submit(False)).props("outline").classes("tw-confirm-cancel")
                ui.button("确认清理", on_click=lambda: dialog.submit(True)).props("outline color=negative").classes("tw-confirm-danger")
        if not await dialog or not self._current(origin):
            return
        result = await self.controller.call("sequence.clear_runs", sequence_id=sequence_id)
        if self._current(origin):
            await self.refresh_progress()
            ui.notify(f"已清理 {result['deleted_runs']} 条组合运行记录", type="positive")

    async def confirm_delete_definition(self):
        origin = self._origin()
        with ui.dialog() as dialog, ui.card().classes("tw-panel w-full max-w-md gap-4"):
            ui.label("删除组合定义？").classes("text-lg font-semibold")
            ui.label(self.draft.name)
            async def delete():
                dialog.close()
                if not self._current(origin):
                    return
                await self.delete_definition()
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=dialog.close).props("flat no-caps")
                self.button("删除", delete).props("outline color=negative").classes("tw-confirm-danger")
        dialog.open()

    async def _target_fields(self, index, node, sources, schema, title, step_id):
        ui.label(title).classes("font-medium text-sm")
        required = set(schema.get("required", []))
        for key, spec in schema.get("properties", {}).items():
            with ui.column().classes("tw-sequence-mapping w-full gap-3"):
                caption = f"{key}{' *' if key in required else ''}"
                if isinstance(spec, dict) and spec.get("description"):
                    caption += f" · {spec['description']}"
                ui.label(caption).classes("text-sm")
                token = (node["node_id"], step_id, key)
                source = sources.get(key)
                kind = source["kind"] if source else ""
                options = {"": "执行时填写", "literal": "固定值", "sequence": "组合启动输入", "output": "前序任务输出", "loop": "当前循环变量", "branch": "分支公共输出"}
                choice = ui.select(options, value=kind, label="取值方式").classes("w-full")
                body = ui.column().classes('w-full gap-3')
                async def render_source(area=body, mapping=sources, field=key, marker=token):
                    await self._refresh_source_fields(area, node, mapping, field, marker)
                async def change_kind(event, mapping=sources, field=key, marker=token, refresh=render_source):
                    self.invalid_literals.discard(marker)
                    self.literal_text.pop(marker, None)
                    selected = event.value
                    if selected == "literal":
                        mapping[field] = {"kind": "literal", "value": None}
                    elif selected == "sequence":
                        mapping[field] = {"kind": "sequence", "pointer": ""}
                    elif selected == "loop":
                        mapping[field] = {"kind": "loop", "node_id": "", "field": "item", "pointer": ""}
                    elif selected == "branch":
                        mapping[field] = {"kind": "branch", "node_id": "", "output": "", "pointer": ""}
                    elif selected == "output":
                        mapping[field] = {"kind": "output", "node_id": "", "step_id": "",
                                          "output": "data", "pointer": ""}
                    else:
                        mapping.pop(field, None)
                    await refresh()
                choice.on_value_change(self._guard(change_kind))
                await render_source()

    async def _refresh_source_fields(self, area, node, sources, key, token):
        area.clear()
        with area, ui.column().classes('w-full gap-3'):
            await self._source_fields(node, sources, key, token,
                lambda: self._refresh_source_fields(area, node, sources, key, token))

    async def _source_fields(self, node, sources, key, token, refresh):
        source = sources.get(key)
        kind = source['kind'] if source else ''
        if kind == "literal":
            def literal_changed(event, mapping=sources, field=key, marker=token):
                self.literal_text[marker] = event.value
                try:
                    mapping[field]["value"] = json.loads(event.value)
                    self.invalid_literals.discard(marker)
                except (ValueError, TypeError):
                    self.invalid_literals.add(marker)
            ui.input("JSON 值", value=self.literal_text.get(token, json.dumps(source["value"], ensure_ascii=False)),
                     on_change=self._guard(literal_changed)).classes("w-full")
        elif kind == "sequence":
            ui.input("启动输入路径，例如 /customer/id", value=source["pointer"],
                     on_change=self._guard(lambda event, item=source: item.__setitem__("pointer", event.value or "")))\
                .classes("w-full")
        elif kind in {"loop", "branch"}:
            scope = self.draft.scope(node["node_id"])
            allowed = scope["loops" if kind == "loop" else "branches"]
            labels = {key: value for key, value in self.flow_editor.controls().items() if key in allowed}
            ui.select(labels, value=source["node_id"] if source["node_id"] in labels else None,
                      label="所属控制块", on_change=self._guard(lambda event, item=source: item.__setitem__("node_id", event.value or ""))).classes("w-full")
            if kind == "loop":
                ui.select({"item": "当前项", "index": "当前索引（从 0 开始）", "state": "循环状态"}, value=source["field"],
                          label="循环变量", on_change=self._guard(lambda event, item=source: item.__setitem__("field", event.value))).classes("w-full")
            else:
                ui.input("公共输出名称", value=source["output"],
                         on_change=self._guard(lambda event, item=source: item.__setitem__("output", event.value or ""))).classes("w-full")
            ui.input("JSON 路径（留空表示整体）", value=source["pointer"],
                     on_change=self._guard(lambda event, item=source: item.__setitem__("pointer", event.value or ""))).classes("w-full")
        elif kind == "output":
            predecessors = {}
            for position, preceding in enumerate([item for item in self.draft.nodes if item["node_id"] in self.draft.scope(node["node_id"])["nodes"]], 1):
                for prior_step in self.steps.get(preceding["task_id"], []):
                    predecessors[preceding["node_id"] + "|" + prior_step["step_id"]] = (
                        f"{position:02d} · {self._task_name(preceding['task_id'])} · {prior_step['name']}")
            selected = source["node_id"] + "|" + source["step_id"]
            async def choose_output(event, item=source):
                if event.value:
                    item["node_id"], item["step_id"] = event.value.split("|", 1)
            ui.select(predecessors, value=selected if selected in predecessors else None,
                      label="来源任务和步骤", on_change=self._guard(choose_output)).classes("w-full")
            with ui.row().classes("w-full gap-2"):
                ui.input("输出名", value=source["output"],
                         on_change=self._guard(lambda event, item=source: item.__setitem__("output", event.value or "")))\
                    .classes("w-36")
                ui.input("JSON 路径（留空表示整体）", value=source["pointer"],
                         on_change=self._guard(lambda event, item=source: item.__setitem__("pointer", event.value or "")))\
                    .classes("grow")
            loop_options = {'combination:' + key: '组合 · ' + self.flow_editor.controls()[key] for key in self.draft.scope(node["node_id"])["aggregates"]}
            def collect_loops(flow_node, task_name):
                if flow_node["kind"] in {"foreach", "loop"}:
                    loop_options['task:' + flow_node["id"]] = f"{task_name} · {flow_node['name']}"
                children = (flow_node["children"] if flow_node["kind"] == "sequence" else
                            [body for _, body in conditional_branches(flow_node)] if flow_node["kind"] == "if" else
                            [flow_node["body"]] if flow_node["kind"] in {"foreach", "loop"} else [])
                for child in children:
                    collect_loops(child, task_name)
            for preceding in self.draft.nodes:
                if preceding["node_id"] not in self.draft.scope(node["node_id"])["nodes"]:
                    continue
                flow = self.flows.get(preceding["task_id"])
                if flow:
                    collect_loops(flow["root"], self._task_name(preceding["task_id"]))
            if loop_options:
                async def choose_projection_loop(event, item=source):
                    if event.value:
                        projection_scope, loop_id = event.value.split(':', 1)
                        item.update(loop_node_id=loop_id, projection_scope=projection_scope, item_pointer=item.get("item_pointer", ""), pointer="")
                    else:
                        item.pop("loop_node_id", None)
                        item.pop("item_pointer", None)
                        item.pop('projection_scope', None)
                    await refresh()
                inferred_scope = source.get('projection_scope') or ('combination' if source.get('loop_node_id') in self.draft.scope(node['node_id'])['aggregates'] else 'task')
                projection = inferred_scope + ':' + source['loop_node_id'] if source.get('loop_node_id') else ''
                ui.select({"": "使用完整结果"} | loop_options,
                          value=projection if projection in loop_options or not projection else None, label="逐轮投影所属循环",
                          on_change=self._guard(choose_projection_loop))\
                    .classes("w-full")
                if projection and projection not in loop_options:
                    ui.label('原投影循环不可用，请重新选择。').classes('text-sm text-red-700')
                if source.get("loop_node_id"):
                    ui.input("每轮结果字段（例如 /id）", value=source.get("item_pointer", ""),
                             on_change=self._guard(lambda event, item=source: item.__setitem__("item_pointer", event.value or "")))\
                        .classes("w-full")

    async def add_node(self, task_id):
        self.flow_editor.flush()
        self.flow_editor.reset()
        self.draft.add(task_id)
        self.selected_node_id = self.draft.nodes[-1]["node_id"]
        self.active_section = "flow"
        self.node_section = "task"
        await self.refresh_structure()

    async def move_node(self, index, direction):
        try:
            self.flow_editor.flush()
            self.draft.move(index, direction)
        except TaskError as exc:
            self.flow_editor.feedback("无法移动：" + str(exc))
            return
        await self.refresh_structure()

    async def remove_node(self, index):
        removed = self.draft.nodes[index]["node_id"]
        try:
            self.flow_editor.flush()
            self.draft.remove(index)
        except TaskError as exc:
            self.flow_editor.feedback("无法移除：" + str(exc))
            return
        self.invalid_literals = {token for token in self.invalid_literals if token[0] != removed}
        self.literal_text = {token: text for token, text in self.literal_text.items() if token[0] != removed}
        self.startup_drafts.pop(removed, None)
        self.startup_views.pop(removed, None)
        if self.selected_node_id == removed:
            self.selected_node_id = (self.draft.nodes[min(index, len(self.draft.nodes) - 1)]["node_id"]
                                     if self.draft.nodes else None)
        await self.refresh_structure()

    async def save(self):
        self.flow_editor.flush()
        if self.invalid_literals:
            raise TaskError("INPUT_INVALID", "请填写有效的 JSON 固定值")
        origin = self._origin()
        submitted = self.draft.payload()
        saved = await self.controller.call("sequence.save", **submitted)
        if not self._disposed and self.identity() == origin[1]:
            self.definitions = [saved, *(item for item in self.definitions if item['sequence_id'] != saved['sequence_id'])]
            self._sync_definitions()
        if not self._current(origin):
            return
        view = self.flow_editor.views.get(self.draft.sequence_id or 'new')
        if view is not None:
            self.flow_editor.views[saved['sequence_id']] = view
            if submitted['sequence_id'] is None:
                self.flow_editor.views.pop('new', None)
        self.draft.acknowledge_save(saved, submitted)
        self._sync_definitions()
        self._update_header()
        self.flow_editor.update_status()
        ui.notify("组合已保存", type="positive")

    async def delete_definition(self):
        origin = self._origin()
        sequence_id = self.draft.sequence_id
        await self.controller.call("sequence.delete", sequence_id=self.draft.sequence_id,
                                   expected_revision=self.draft.revision)
        if not self._disposed and self.identity() == origin[1]:
            self.definitions = [item for item in self.definitions if item['sequence_id'] != sequence_id]
            self._sync_definitions()
        if not self._current(origin):
            return
        self.flow_editor.reset()
        selected_run = self.draft.selected_run_id
        self.draft.reset()
        self.draft.selected_run_id = selected_run
        self.startup_drafts.clear()
        self.startup_views.clear()
        self.invalid_literals.clear()
        self.literal_text.clear()
        self.selected_node_id = None
        self.active_section = "flow"
        self.node_section = "task"
        await self._replace_detail()

    async def start(self, *, guided=False, launch_text=None, startup_views=None):
        origin = self._origin()
        self.flow_editor.flush()
        if self.invalid_literals:
            raise TaskError("INPUT_INVALID", "请填写有效的 JSON 固定值")
        if self.draft.needs_save():
            await self.save()
        if not self._current(origin):
            return
        views = self.startup_views if startup_views is None else startup_views
        trial_options = {} if self.execution else {"guided": guided, "expected_revision": self.draft.revision}
        run = await self.controller.call("sequence.start" if self.execution else "sequence.trial", sequence_id=self.draft.sequence_id,
                                         request_id=str(uuid4()), inputs=self.draft.launch_inputs(launch_text),
                                         node_inputs={nid: view.task_values() for nid, view in views.items()
                                                      if view.task_values()},
                                         node_step_inputs={nid: view.step_values() for nid, view in views.items()
                                                           if view.step_values()}, **trial_options)
        if not self._current(origin):
            return
        self.draft.selected_run_id = run["sequence_run_id"]
        if self.on_started is not None:
            await self.on_started()
            return
        self.active_section = "debug"
        if self.tabs is not None and not self.tabs.is_deleted:
            self.tabs.set_value('debug')
        await self.refresh_progress()

    async def replay_trial(self, run_id):
        origin = self._origin()
        run = await self.controller.call("sequence.run.get", sequence_run_id=run_id)
        if self._current(origin) and run["sequence_id"] == self.draft.sequence_id:
            await self.launch_dialog(replay=run)

    async def edit_handoff_mapping(self, node_id):
        if not any(node["node_id"] == node_id for node in self.draft.nodes):
            ui.notify("当前组合已移除此任务节点", type="warning")
            return
        self.node_section = "mapping"
        self.tabs.set_value("flow")
        if node_id != self.selected_node_id or self.flow_editor.selected:
            await self.select_node(node_id)
        else:
            await self.refresh_node_editor()

    async def on_changes(self, changes):
        if any(kind == 'resync' for kind, _ in changes):
            await self.refresh_progress()
        else:
            changed = {key for kind, key in changes if kind == 'sequence'}
            if changed:
                await self.refresh_progress(changed)

    def _progress_visible(self):
        return (not self._disposed and self.active_section == 'debug' and
                self.progress_area is not None and not self.progress_area.is_deleted)

    async def refresh_progress(self, changed=None):
        if not self._progress_visible():
            return
        origin, area = self._origin(), self.progress_area
        def current():
            return self._current(origin) and self._progress_visible() and self.progress_area is area
        async with self._progress_lock:
            if not current():
                return
            owner = self.draft.sequence_id
            params = {'run_ids': sorted(changed)} if changed is not None else {}
            rows = await self.controller.call('sequence.run.list', sequence_id=owner,
                        summaries=True, **params)
            if not current() or self.draft.sequence_id != owner:
                return
            updates = {row['sequence_run_id']: row for row in rows
                       if row['sequence_id'] == owner and row['snapshot'].get('mode') == 'TRIAL'}
            if changed is None:
                self._progress_runs.clear()
            else:
                if (self._progress_select is not None and self.draft.selected_run_id not in changed
                        and all(self._progress_runs.get(key) == updates.get(key) for key in changed)):
                    return
                for key in changed - updates.keys():
                    self._progress_runs.pop(key, None)
            self._progress_runs.update(updates)
            runs = sorted(self._progress_runs.values(), key=lambda run: (run['created_at'], run['sequence_run_id']), reverse=True)
            options = {run['sequence_run_id']: LABELS.get(run['status'], run['status']) + ' · ' + run['created_at'][:19]
                       for run in runs}
            selected = self.draft.selected_run_id
            if selected not in options:
                selected = next(iter(options), None)
                self.draft.selected_run_id = selected
            if self._progress_select is None:
                with area:
                    ui.label('组合调试').classes('text-lg font-semibold')
                    async def select(event):
                        if event.value in self._progress_runs and event.value != self.draft.selected_run_id:
                            self.draft.selected_run_id = event.value
                            await self.refresh_progress({event.value})
                    self._progress_select = ui.select(options, value=selected, label='调试记录',
                                                      on_change=self._guard(select)).classes('w-full')
                    self._progress_empty = ui.label('当前组合暂无调试记录').classes('text-sm text-gray-500')
                    self._progress_detail = ui.column().classes('w-full')
            elif self._progress_select.options != options or self._progress_select.value != selected:
                self._progress_select.set_options(options, value=selected)
            self._progress_select.set_visibility(bool(runs))
            self._progress_empty.set_visibility(not runs)
            if not selected:
                if self.progress_snapshot is not None:
                    self._progress_detail.clear()
                    self.progress_snapshot = None
                return
            if changed is not None and selected not in changed and self.progress_snapshot and self.progress_snapshot[0] == selected:
                return
            try:
                run = await self.controller.call('sequence.run.get', sequence_run_id=selected, projection='progress')
            except TaskError as error:
                if error.code == 'SEQUENCE_RUN_NOT_FOUND':
                    # The committed deletion also queues a change which removes the row.
                    return
                raise
            if not current() or self.draft.selected_run_id != selected or self.progress_snapshot == (selected, run):
                return
            async def deleted(run_id):
                if current() and self.draft.selected_run_id == run_id:
                    self.draft.selected_run_id = None
            from taskweave.desktop.components.sequence_execution import SequenceExecution
            detail = self._progress_detail
            detail.clear()
            with detail:
                view = SequenceExecution(self.controller, self.button, self.refresh_progress,
                    identity=lambda: (self._origin(), self.draft.selected_run_id), tasks=self.tasks,
                    environments=self.environments, trial=True, on_deleted=deleted,
                    path_scopes=self._progress_path_scopes, replay=self.replay_trial,
                    edit_mapping=self.edit_handoff_mapping, open_task=self.open_task)
                await view.render(run)
            if current() and self.draft.selected_run_id == selected:
                self.progress_snapshot = (selected, run)
