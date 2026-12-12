"""Navigation routes render their owning page and retain multi-select filters."""

import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from taskweave.core.validation import TaskError
from taskweave.desktop.pages.executions import ExecutionsPage
from taskweave.desktop.state import ExecutionPageState, StepEditorState
from taskweave.desktop.workbench import MAIN_NAV_ITEMS, Workbench


class NavigationTests(unittest.TestCase):
    def test_new_execution_submits_step_before_navigation_and_drops_cancelled_request(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task_id = app.tasks.create('Launch from editor')['task_id']
            step = app.steps.save(task_id, {'name': 'original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)'})
            app.confirm_step_manual(step['step_id'], step['content_hash'])
            client = Client(page('/launch-from-editor'))
            async def scenario():
                with client:
                    bench = Workbench(DesktopController(app))
                    await bench.navigate('editor', task_id=task_id, step_id=step['step_id'])
                    async def refuse_navigation(_page):
                        self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'edited')
                        self.assertEqual(app.repositories.steps.step(step['step_id'])['validation_state'], 'DRAFT')
                        return False
                    bench.navigate = AsyncMock(side_effect=refuse_navigation)
                    bench.edit_controls['name'].value = 'edited'
                    await bench.open_task_execution(task_id)
                    self.assertEqual(bench.run_page.creation.consume_pending(), (False, None))
                    bench.save_editor = AsyncMock(side_effect=TaskError('EDIT_CONFLICT'))
                    bench.navigate.reset_mock()
                    with self.assertRaises(TaskError):
                        await bench.open_task_execution(task_id)
                    bench.navigate.assert_not_awaited()
                    self.assertEqual(bench.run_page.creation.consume_pending(), (False, None))
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_result_dialog_guard_tracks_source_selection_and_attempt_requests(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page

        client = Client(page('/result-source-guard'))
        async def scenario():
            with client:
                bench = Workbench(MagicMock())
                bench.page, bench.page_generation = 'executions', 3
                bench.task_id, bench.step_id, bench.run_id = 'task', 'editor-step', 'run'
                bench.execution_state.selected_step_run_id = 'run'
                bench.execution_state.selected_step_id = 'step'
                guards = []
                async def capture(run, step, attempt, **kwargs):
                    guard = kwargs.get('is_current')
                    self.assertTrue(callable(guard), 'Workbench must forward a source identity predicate')
                    self.assertTrue(guard())
                    guards.append(guard)
                bench.result_viewer.step_result_dialog = capture
                run, step = {'run_id': 'run'}, {'step_id': 'step', 'name': 'Step'}
                async def open_result(attempt='attempt-1'):
                    await bench.step_result_dialog(run, step, attempt)
                    return guards[-1]
                for owner, field, replacement in (
                    (bench, 'page_generation', 4), (bench, 'page', 'home'),
                    (bench, 'task_id', 'other-task'), (bench, 'run_id', 'other-run'),
                    (bench, 'step_id', 'other-editor-step'),
                    (bench.step_state, 'generation', 10),
                    (bench.execution_state, 'selected_step_run_id', 'other-run'),
                    (bench.execution_state, 'selected_step_id', 'other-step'),
                    (bench.tasks_page, 'workspace_tab', 'debug_history'),
                    (bench.tasks_page, 'workspace_switch_generation', 10),
                ):
                    previous = getattr(owner, field)
                    guard = await open_result()
                    setattr(owner, field, replacement)
                    self.assertFalse(guard(), field)
                    setattr(owner, field, previous)
                first = await open_result('attempt-1')
                latest = await open_result('attempt-2')
                self.assertFalse(first())
                self.assertTrue(latest())
                bench.trials[bench.step_id] = 'trial-1'
                guard = await open_result()
                bench.trials[bench.step_id] = 'trial-2'
                self.assertFalse(guard())
                guard = await open_result()
                bench.step_editor.active_section = ('task', 'editor-step', 'code')
                self.assertFalse(guard())
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_result_dialog_guard_expires_when_source_dialog_closes_or_element_is_deleted(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page

        client = Client(page('/result-source-close'))
        async def scenario():
            with client:
                bench = Workbench(MagicMock())
                bench.result_viewer.step_result_dialog = AsyncMock()
                with ui.dialog() as dialog:
                    source = ui.column()
                dialog.open()
                with source:
                    await bench.step_result_dialog({'run_id': 'run'}, {'step_id': 'step'}, 'attempt')
                guard = bench.result_viewer.step_result_dialog.call_args.kwargs.get('is_current')
                self.assertTrue(callable(guard), 'source dialog must participate in the guard')
                self.assertTrue(guard())
                dialog.close()
                self.assertFalse(guard())
                dialog.open()
                with source:
                    await bench.step_result_dialog({'run_id': 'run'}, {'step_id': 'step'}, 'attempt')
                guard = bench.result_viewer.step_result_dialog.call_args.kwargs['is_current']
                self.assertTrue(guard())
                source.delete()
                self.assertFalse(guard())
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_execution_filter_refresh_does_not_remount_toolbar_or_timer(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            client = Client(page('/execution-filter-wiring'))
            async def scenario():
                with client:
                    bench = Workbench(DesktopController(app))
                    await bench.navigate('executions')
                    toolbar = next(e for e in client.elements.values() if 'tw-executions-toolbar' in e._classes)
                    self.assertFalse(any(isinstance(e, ui.timer) for e in client.elements.values()))
                    search = next(e for e in client.elements.values() if isinstance(e, ui.input)
                                  and e.label == '搜索任务、组合或运行')
                    try:
                        for query in ('任务', ''):
                            for handler in search._change_handlers:
                                result = handler(SimpleNamespace(value=query))
                                if hasattr(result, '__await__'):
                                    await result
                        self.assertFalse(toolbar.is_deleted)
                        self.assertEqual([e for e in client.elements.values()
                                          if 'tw-executions-toolbar' in e._classes], [toolbar])
                        self.assertFalse(any(isinstance(e, ui.timer) for e in client.elements.values()))
                    finally:
                        bench._dispose_page(bench.page)
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_cross_task_navigation_resets_workspace_after_leave_guard_before_paint(self):
        async def scenario():
            workbench = object.__new__(Workbench)
            workbench.page = "tasks"
            workbench.page_generation = 3
            workbench.step_state = StepEditorState(task_id="old", step_id=None, generation=0)
            workbench.task_id = "old"
            workbench.step_id = None
            workbench.run_id = None
            workbench.contexts = []
            workbench.context_entries = []
            workbench.edit_controls = None
            workbench.tasks_page = SimpleNamespace(workspace_tab="steps")
            workbench.planning_page = SimpleNamespace(state=SimpleNamespace(save_callback=None))
            workbench.prepare_step_editor_leave = AsyncMock(return_value="save")
            workbench._step_editor_is_dirty = lambda: False
            workbench._dispose_page = MagicMock()
            painted = []
            async def paint():
                painted.append(workbench.tasks_page.workspace_tab)
            workbench.paint = AsyncMock(side_effect=paint)

            navigated = await workbench.navigate("tasks", task_id="new")

            self.assertTrue(navigated)
            workbench.prepare_step_editor_leave.assert_awaited_once_with()
            self.assertEqual(painted, ["overview"])

        asyncio.run(scenario())

    def test_leave_waits_for_inflight_manual_save_before_checking_dirty_state(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task("leave during autosave")
            step = app.repositories.steps.save_step(task['task_id'], {
                'name': 'original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n',
            })
            client = Client(page('/ui2-autosave-leave-wait'))
            async def scenario():
                with client:
                    workbench = Workbench(DesktopController(app))
                    await workbench.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    entered, release = asyncio.Event(), asyncio.Event()
                    original_save = workbench.controller.save_draft
                    async def delayed_save(*args):
                        entered.set()
                        await release.wait()
                        return await original_save(*args)
                    workbench.controller.save_draft = delayed_save
                    workbench.edit_controls['name'].value = 'saved before leave'
                    autosaving = asyncio.create_task(workbench.save_editor())
                    await entered.wait()
                    workbench.paint = AsyncMock()
                    with patch('taskweave.desktop.workbench.ui') as fake_ui:
                        fake_ui.dialog.side_effect = AssertionError('clean autosaved form must not prompt')
                        leaving = asyncio.create_task(workbench.navigate('home'))
                        await asyncio.sleep(0)
                        self.assertTrue(workbench.step_state.autosave_paused)
                        self.assertFalse(leaving.done())
                        release.set()
                        await asyncio.gather(autosaving, leaving)
                    self.assertEqual(workbench.page, 'home')
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'saved before leave')
                    self.assertFalse(workbench.step_state.autosave_paused)
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_discard_leaves_only_changes_not_explicitly_saved(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        class ChoiceDialog:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def __await__(self):
                async def result(): return "discard"
                return result().__await__()

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task("autosave then discard")
            step = app.repositories.steps.save_step(task['task_id'], {
                'name': 'original', 'step_description': 'stored description',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n',
            })
            client = Client(page('/ui2-autosave-discard'))
            async def scenario():
                with client:
                    workbench = Workbench(DesktopController(app))
                    await workbench.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    original_save = workbench.controller.save_draft
                    workbench.controller.save_draft = AsyncMock(wraps=original_save)
                    workbench.edit_controls['name'].value = 'autosaved-name'
                    await workbench.save_editor()
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'autosaved-name')
                    workbench.edit_controls['step_description'].value = 'unsaved description'
                    workbench.paint = AsyncMock()
                    with patch('taskweave.desktop.workbench.ui') as fake_ui:
                        fake_ui.dialog.return_value = ChoiceDialog()
                        self.assertTrue(await workbench.navigate('home'))
                    saved = app.repositories.steps.step(step['step_id'])
                    self.assertEqual(saved['name'], 'autosaved-name')
                    self.assertEqual(saved['step_description'], 'stored description')
                    workbench.controller.save_draft.assert_awaited_once()
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_failed_step_save_blocks_task_workspace_switch(self):
        class ChoiceDialog:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def __await__(self):
                async def result(): return "save"
                return result().__await__()

        async def scenario():
            workbench = object.__new__(Workbench)
            workbench.page, workbench.page_generation = "editor", 5
            workbench.step_state = StepEditorState(task_id="task-a", step_id="step-a", generation=2)
            workbench.edit_controls = {"name": object()}
            workbench.old_step = {"name": "saved"}
            workbench.document = lambda: {"name": "draft"}
            workbench.save_editor = AsyncMock(side_effect=TaskError("EDIT_CONFLICT"))
            workbench.planning_page = SimpleNamespace(state=SimpleNamespace(save_callback=None))
            workbench._dispose_page = MagicMock()
            with patch("taskweave.desktop.workbench.ui") as fake_ui:
                fake_ui.dialog.return_value = ChoiceDialog()
                self.assertFalse(await workbench.navigate("tasks"))
            self.assertEqual(workbench.page, "editor")
            self.assertEqual(workbench.page_generation, 5)
            workbench.save_editor.assert_awaited_once_with()
            workbench._dispose_page.assert_not_called()
            fake_ui.notify.assert_called_once()
        asyncio.run(scenario())

    def test_dirty_editor_cancel_leave_keeps_draft_and_page(self):
        class ChoiceDialog:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def __await__(self):
                async def result(): return "stay"
                return result().__await__()

        async def scenario():
            workbench = object.__new__(Workbench)
            workbench.page, workbench.page_generation = "editor", 5
            workbench.step_state = StepEditorState(task_id="task-a", step_id="step-a", generation=2)
            workbench.edit_controls = {"name": object()}
            workbench.old_step = {"name": "saved"}
            workbench.document = lambda: {"name": "draft"}
            workbench.save_editor = AsyncMock()
            workbench.planning_page = SimpleNamespace(state=SimpleNamespace(save_callback=None))
            workbench._dispose_page = MagicMock()
            workbench.paint = AsyncMock()
            with patch("taskweave.desktop.workbench.normalize_step", side_effect=lambda value: value), \
                    patch("taskweave.desktop.workbench.ui") as fake_ui:
                fake_ui.dialog.return_value = ChoiceDialog()
                navigated = await workbench.navigate("home")
            self.assertFalse(navigated)
            self.assertEqual(workbench.page, "editor")
            self.assertEqual(workbench.page_generation, 5)
            workbench.save_editor.assert_not_awaited()
            workbench._dispose_page.assert_not_called()
            workbench.paint.assert_not_awaited()

        asyncio.run(scenario())

    def test_dirty_editor_discard_leaves_without_saving(self):
        class ChoiceDialog:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def __await__(self):
                async def result(): return "discard"
                return result().__await__()

        async def scenario():
            workbench = object.__new__(Workbench)
            workbench.page, workbench.page_generation = "editor", 5
            workbench.step_state = StepEditorState(task_id="task-a", step_id="step-a", generation=2)
            workbench.edit_controls = {"name": object()}
            workbench.old_step = {"name": "saved"}
            workbench.document = lambda: {"name": "draft"}
            workbench.save_editor = AsyncMock()
            workbench.planning_page = SimpleNamespace(state=SimpleNamespace(save_callback=None))
            workbench._dispose_page = MagicMock()
            workbench.paint = AsyncMock()
            with patch("taskweave.desktop.workbench.normalize_step", side_effect=lambda value: value), \
                    patch("taskweave.desktop.workbench.ui") as fake_ui:
                fake_ui.dialog.return_value = ChoiceDialog()
                navigated = await workbench.navigate("home")
            self.assertTrue(navigated)
            self.assertEqual(workbench.page, "home")
            workbench.save_editor.assert_not_awaited()
            workbench.paint.assert_awaited_once_with()

        asyncio.run(scenario())

    def test_dirty_editor_explicit_save_failure_blocks_navigation(self):
        class ChoiceDialog:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def __await__(self):
                async def result(): return "save"
                return result().__await__()

        async def scenario():
            workbench = object.__new__(Workbench)
            workbench.page, workbench.page_generation = "editor", 5
            workbench.step_state = StepEditorState(task_id="task-a", step_id="step-a", generation=2)
            workbench.edit_controls = {"name": object()}
            workbench.old_step = {"name": "saved"}
            workbench.document = lambda: {"name": "draft"}
            workbench.save_editor = AsyncMock(side_effect=TaskError("EDIT_CONFLICT"))
            workbench.planning_page = SimpleNamespace(state=SimpleNamespace(save_callback=None))
            workbench._dispose_page = MagicMock()
            workbench.paint = AsyncMock()
            with patch("taskweave.desktop.workbench.normalize_step", side_effect=lambda value: value), \
                    patch("taskweave.desktop.workbench.ui") as fake_ui:
                fake_ui.dialog.return_value = ChoiceDialog()
                navigated = await workbench.navigate("home")
            self.assertFalse(navigated)
            self.assertEqual(workbench.page, "editor")
            self.assertEqual(workbench.page_generation, 5)
            workbench.save_editor.assert_awaited_once_with()
            workbench._dispose_page.assert_not_called()
            workbench.paint.assert_not_awaited()
            fake_ui.notify.assert_called_once()

        asyncio.run(scenario())

    def test_late_home_list_does_not_append_home_to_new_page(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page

        async def scenario():
            started, release = asyncio.Event(), asyncio.Event()

            async def call(operation, **kwargs):
                if operation == "task.list":
                    started.set()
                    await release.wait()
                    return []
                if operation == "sequence.run.list": return []
                if operation == "run.list":
                    return []
                return []

            workbench = Workbench.__new__(Workbench)
            workbench.controller = SimpleNamespace(call=call)
            workbench.page = "home"
            workbench.page_generation = 1
            workbench.tasks_page = SimpleNamespace(task_dialog=AsyncMock())
            workbench.button = lambda title, callback, **kwargs: ui.button(title, on_click=callback)
            workbench.navigate = AsyncMock()

            with ui.column() as content:
                async def render_home():
                    with content:
                        await workbench.workbench_home()

                pending = asyncio.create_task(render_home())
                await started.wait()
                workbench.page = "tasks"
                workbench.page_generation += 1
                content.clear()
                ui.label("NEW TASK PAGE")
                release.set()
                await pending

            labels = [getattr(element, "text", None) for element in content.descendants()]
            self.assertIn("NEW TASK PAGE", labels)
            self.assertNotIn("工作台", labels)
            self.assertNotIn("最近任务", labels)

        client = Client(page("/workbench-home-race"))
        try:
            async def within_client():
                with client:
                    await scenario()
            asyncio.run(within_client())
        finally:
            client.delete()

    def test_dirty_editor_explicit_save_before_leaving_task_workspace(self):
        async def scenario():
            workbench = object.__new__(Workbench)
            workbench.page, workbench.page_generation = "editor", 1
            workbench.step_state = StepEditorState(task_id="task", step_id="step", generation=3)
            workbench.edit_controls = {"name": object()}
            workbench.old_step = {"name":"old"}
            workbench.document = lambda:{"name":"new"}
            workbench.planning_page = SimpleNamespace(state=SimpleNamespace(save_callback=None))
            workbench._dispose_page = MagicMock()
            workbench.save_editor = AsyncMock(return_value={"step_id":"step"})
            workbench.paint = AsyncMock()
            class ChoiceDialog:
                def __enter__(self): return self
                def __exit__(self, *_args): return False
                def __await__(self):
                    async def result(): return "save"
                    return result().__await__()
            with patch("taskweave.desktop.workbench.normalize_step", side_effect=lambda value:value), \
                    patch("taskweave.desktop.workbench.ui") as fake_ui:
                fake_ui.dialog.return_value = ChoiceDialog()
                allowed = await workbench.navigate("tasks")
            self.assertTrue(allowed)
            self.assertEqual(workbench.page, "tasks")
            self.assertEqual(workbench.page_generation, 2)
            workbench.save_editor.assert_awaited_once_with()
            workbench._dispose_page.assert_called_once_with("editor")
            workbench.paint.assert_awaited_once_with()

        asyncio.run(scenario())

    def test_planning_save_failure_keeps_route_callback_and_page_resources(self):
        async def scenario():
            workbench = object.__new__(Workbench)
            callback = AsyncMock(side_effect=RuntimeError("save failed"))
            workbench.page, workbench.page_generation = "planning", 3
            workbench.planning_page = SimpleNamespace(state=SimpleNamespace(save_callback=callback))
            workbench.edit_controls, workbench.old_step = {}, None
            workbench.task_id, workbench.step_id = None, None
            workbench._dispose_page = MagicMock()
            with self.assertRaisesRegex(RuntimeError, "save failed"):
                await workbench.navigate("tasks")
            self.assertEqual(workbench.page, "planning")
            self.assertEqual(workbench.page_generation, 3)
            self.assertIs(workbench.planning_page.state.save_callback, callback)
            workbench._dispose_page.assert_not_called()

        asyncio.run(scenario())

    def test_marketplace_remains_in_primary_navigation_and_paint_dispatches_to_page(self):
        async def scenario():
            self.assertIn(("marketplace", "集市"), MAIN_NAV_ITEMS)
            workbench = object.__new__(Workbench)
            workbench.page = "marketplace"
            workbench.page_generation = 0
            workbench.content = MagicMock()
            workbench.step_state = MagicMock()
            workbench.step_editor = MagicMock()
            workbench.execution_details = MagicMock()
            for name in ("planning_page", "tasks_page", "sequences_page", "executions_page", "run_page", "history_page", "plugins_page", "marketplace_page", "environment_page", "settings_page"):
                page = MagicMock()
                page.render = AsyncMock()
                setattr(workbench, name, page)
            workbench.planning_page.state.save_callback = None
            with patch("taskweave.desktop.workbench.ui"):
                await workbench.paint()
            workbench.marketplace_page.render.assert_awaited_once_with()
            workbench.marketplace_page.dispose.assert_called_once_with()

        asyncio.run(scenario())

    def test_execution_task_filter_accepts_multiple_searchable_tasks(self):
        async def scenario():
            controller = AsyncMock()
            controller.call.side_effect = [[{"task_id": "a", "name": "Alpha"}, {"task_id": "b", "name": "Beta"}], []]
            selects = [MagicMock(), MagicMock()]
            for select in selects:
                select.props.return_value = select
                select.classes.return_value = select
            ui = MagicMock()
            ui.select.side_effect = selects
            page = ExecutionsPage(controller, ExecutionPageState(), MagicMock(), AsyncMock(), refresh_runs=AsyncMock())
            with patch("taskweave.desktop.pages.executions.ui", ui):
                await page.render()
            self.assertEqual(ui.select.call_args_list[0].kwargs["multiple"], True)
            self.assertEqual(ui.select.call_args_list[0].kwargs["label"], "任务或任务组合（可多选）")
            self.assertIn("use-input", selects[0].props.call_args.args[0])

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
