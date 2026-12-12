"""RunPage owns execution creation and its page-specific change subscription."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from taskweave.desktop.pages.executions import RunPage
from taskweave.desktop.state import ExecutionPageState


class RunPageTests(unittest.TestCase):
    def test_run_page_renders_list_and_owns_initial_refresh(self):
        async def scenario():
            controller = SimpleNamespace(call=AsyncMock(return_value=[]))
            details = SimpleNamespace(start_reading=AsyncMock(), start_watching=MagicMock())
            page = RunPage(controller, ExecutionPageState(), MagicMock(), AsyncMock(), AsyncMock(), AsyncMock(), details, lambda: "run", lambda: 1)
            ui = MagicMock()
            with patch("taskweave.desktop.pages.executions.ui", ui):
                await page.render()
            ui.label.assert_any_call("执行列表")
            details.start_watching.assert_called_once_with()
            details.start_reading.assert_awaited_once_with()

        asyncio.run(scenario())

    def test_real_dialog_submits_plain_selection_and_input_state(self):
        self._exercise_dialog(standalone=False)

    def test_standalone_dialog_selects_task_then_calls_completion(self):
        self._exercise_dialog(standalone=True)

    def test_create_only_stays_ready_until_started_from_details(self):
        import tempfile
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page as nicegui_page
        from taskweave.application.service import Application
        from taskweave.desktop.components.execution_details import ExecutionDetails
        from taskweave.desktop.controller import DesktopController

        async def scenario(app, task_id, second_id, *, task_page):
            controller = DesktopController(app)
            state = ExecutionPageState(statuses=['SUCCEEDED'], search_query='上一条执行',
                                       execution_rows=ui.column(), execution_list_area=ui.column())
            actions = {}

            def button(label, action, **kwargs):
                control = ui.button(label, on_click=action)
                actions[label] = (control, action)
                return control

            async def environment_select():
                return ui.select({}, value=None)

            details = ExecutionDetails(controller, state, button, lambda: 'executions', lambda: 1,
                                       *[AsyncMock() for _ in range(6)])
            page = RunPage(controller, state, button, AsyncMock(), environment_select,
                           AsyncMock(), details, lambda: 'executions', lambda: 1)

            try:
                if task_page:
                    await page.open_create(task_id)
                else:
                    await page.render()
                    await actions['新建执行'][1]()

                dialog = next(el for el in client.elements.values() if isinstance(el, ui.dialog) and el.value)
                choice = next((el for el in dialog.descendants() if isinstance(el, ui.checkbox)
                               and el.text == '创建后立即执行'), None)
                self.assertIsNotNone(choice)
                self.assertTrue(choice.value)
                submit, save = actions['创建并执行']
                start = next(el for el in dialog.descendants() if isinstance(el, ui.select)
                             and el.label == '开始步骤')
                start.value = second_id
                count = next(el for el in dialog.descendants() if isinstance(el, ui.number))
                count.value = 7
                choice.value = False
                self.assertEqual(submit.text, '仅创建')
                choice.value = True
                self.assertEqual(submit.text, '创建并执行')
                choice.value = False
                await save()

                run_id = state.run_id
                run = app.runs.get(run_id)
                self.assertEqual(run['status'], 'READY')
                self.assertEqual(run['attempts'], [])
                self.assertEqual(app.runs.request(run_id)['initial_inputs'], {'count': 7})
                self.assertEqual(len(app.runs.list(task_id)), 1)

                await details.refresh()
                await actions['开始执行'][1]()
                app.runs.wait(run_id)
                run = app.runs.get(run_id)
                self.assertEqual(run['status'], 'SUCCEEDED')
                self.assertEqual([attempt['step_id'] for attempt in run['attempts']], [second_id])
            finally:
                details.dispose()

        for task_page in (False, True):
            with self.subTest(task_page=task_page), tempfile.TemporaryDirectory() as home, Application(home) as app:
                task_id = app.tasks.create('两步任务', {'type': 'object',
                    'properties': {'count': {'type': 'integer'}}})['task_id']
                for name in ('第一步', '第二步'):
                    step = app.steps.save(task_id, {'name': name,
                        'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=None)'})
                    app.steps.confirm_manual(step['step_id'], step['content_hash'])
                second_id = step['step_id']
                client = Client(nicegui_page('/run-create-only'))
                try:
                    async def mounted():
                        with client:
                            await scenario(app, task_id, second_id, task_page=task_page)
                    asyncio.run(mounted())
                finally:
                    client.delete()

    def _exercise_dialog(self, *, standalone):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page as nicegui_page
        from tests.presentation.test_run_creation import Application

        async def scenario():
            app = Application()
            actions = {}
            def button(label, action, **kwargs):
                actions[label] = action
                return ui.button(label)
            environment = ui.select({'env': 'Environment'}, value='env')
            details = SimpleNamespace(start_reading=AsyncMock(), start_watching=MagicMock())
            run_page = RunPage(app, ExecutionPageState(), button, AsyncMock(),
                AsyncMock(return_value=environment), AsyncMock(), details, lambda: 'run', lambda: 1)
            completed = AsyncMock()
            if standalone:
                await run_page.open_create(on_created=completed)
                details.start_reading.assert_not_awaited()
                selects = [element for element in client.elements.values()
                           if isinstance(element, ui.select) and element.label == '选择任务']
                task_select = selects[-1]
                # Exercise the real task-change event and dependent start selector.
                task_select._props['model-value'] = 'b'
                await task_select._change_handlers[-1](SimpleNamespace(value='b'))
            else:
                await run_page.render()
                await actions['新建执行']()
            forms = [element for element in client.elements.values() if isinstance(element, ui.number) and 'count' in str(element.props.get('label', ''))]
            forms[-1].value = 7
            # Delete render handles: submitting must still consume ordinary state.
            forms[-1].delete()
            await actions['创建并执行']()
            create = app.calls[-2]
            self.assertEqual(create[1]['task_id'], 'b' if standalone else 'a')
            self.assertEqual(create[1]['inputs'], {'count': 7})
            self.assertEqual(create[1]['environment_id'], 'env')
            self.assertEqual(run_page.state.run_id, 'created')
            if standalone:
                completed.assert_awaited_once()
                run_page.paint.assert_not_awaited()
            else:
                run_page.paint.assert_awaited_once()

        client = Client(nicegui_page('/run-creation-state-owner'))
        try:
            async def mounted():
                with client:
                    await scenario()
            asyncio.run(mounted())
        finally:
            client.delete()


if __name__ == "__main__":
    unittest.main()
