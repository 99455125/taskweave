"""Compact explicit resource scene and optional result-sample selection."""
from copy import deepcopy
from nicegui import ui
from taskweave.core.validation import TaskError


class DebugSources:
    def __init__(self, controller, state, step, environment_id, current):
        self.controller, self.state, self.step = controller, state, step
        self.environment_id, self.current = environment_id, current
        self.scene = self.results = None
        self.rows = {}
        self.result_generation = 0
        self.input_values = lambda: {}

    async def refresh(self):
        rows = await self.controller.call('step.trial.sessions', step_id=self.step['step_id'],
                                          environment_id=self.environment_id())
        await self.show_scenes(rows)

    async def show_scenes(self, rows):
        if not self.current() or self.scene.is_deleted:
            return
        self.rows = {row['session_id']: row for row in rows}
        options = {'new': '新建现场', **{key: f"{row['task_name']} · {row['step_name']} · {key[:8]}"
                                       for key, row in self.rows.items()}}
        selected = (self.state.scene or {}).get('session_id', 'new')
        if selected not in options:
            options[selected] = '所选现场已结束 · 请重新选择'
        self.scene.set_options(options, value=selected)
        if self.results is not None:
            await self.render_results()

    async def render(self):
        with ui.row().classes('w-full items-center gap-2 flex-nowrap'):
            self.scene = ui.select({'new': '新建现场'}, value='new', label='调试现场').props(
                'dense outlined options-dense').classes('min-w-0 flex-1')
            ui.button(icon='refresh', on_click=self.refresh).props('flat round dense').tooltip('刷新现场')
        if self.state.scene is None:
            self.state.scene = {}
        await self.refresh()
        self.scene.on_value_change(self._select_scene)
        return self

    async def _select_scene(self, event):
        if not self.current():
            return
        if event.value == 'new':
            self.state.scene = {}
        elif event.value in self.rows:
            row = self.rows[event.value]
            self.state.scene = {'run_id': row['run_id'], 'session_id': row['session_id']}
        self.state.result_sources.clear()
        await self.render_results()

    async def render_results(self):
        self.result_generation += 1
        generation = self.result_generation
        if self.results is None:
            self.results = ui.column().classes('w-full')
        scene, environment_id = deepcopy(self.state.scene), self.environment_id()
        try:
            inputs = self.input_values()
        except TaskError as exc:
            if exc.code in {'FORM_INVALID', 'SCHEMA_MISMATCH'}:
                return  # Keep the incomplete input draft until submit-time validation.
            raise
        unresolved = {key: binding for key, binding in self.step.get('bindings', {}).items() if key not in inputs}
        sources = await self.controller.dependency_sources({**self.step, 'bindings': unresolved}, environment_id, scene)
        if (generation != self.result_generation or not self.current() or self.results.is_deleted
                or scene != self.state.scene or environment_id != self.environment_id()):
            return
        self.results.clear()
        with self.results:
            for step_id, source in sources.items():
                candidates = source['candidates']
                selected = self.state.result_sources.get(step_id)
                index = next((i for i, candidate in enumerate(candidates)
                              if selected and candidate['run_id'] == selected.get('run_id')
                              and candidate['execution_path'] == selected.get('execution_path')), None)
                if index is None:
                    self.state.result_sources.pop(step_id, None)
                if len(candidates) == 1:
                    ui.label(source['name'] + '：自动使用前序成功结果').classes('text-sm text-gray-500')
                elif not candidates:
                    ui.label(source['name'] + '：尚无可用结果，请先调试该步骤或填写依赖值').classes('text-sm text-warning')
                else:
                    control = ui.select({i: c['label'] for i, c in enumerate(candidates)}, value=index,
                                        label=source['name'] + '：请选择结果').props('dense outlined').classes('w-full')
                    def choose(event, sid=step_id, choices=candidates):
                        if (self.current() and generation == self.result_generation
                                and scene == self.state.scene and environment_id == self.environment_id()):
                            if event.value is None:
                                self.state.result_sources.pop(sid, None)
                            else:
                                self.state.result_sources[sid] = choices[event.value]
                    control.on_value_change(choose)
