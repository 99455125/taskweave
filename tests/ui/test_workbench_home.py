"""The workbench only renders current-page data and exposes real run actions."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call

from nicegui import ui

from taskweave.desktop.state import ExecutionPageState
from taskweave.desktop.workbench import Workbench


EMPTY_HISTORY = {'pending_count': 0, 'pending': [], 'today_count': 0, 'recent': []}


class WorkbenchHomeTests(unittest.TestCase):
    def test_home_run_actions_refresh_only_dynamic_regions(self):
        from nicegui.client import Client
        from nicegui.page import page
        from unittest.mock import MagicMock, patch

        client = Client(page('/home-local-refresh'))
        async def scenario():
            with client:
                run = {'run_id': 'paused', 'task_id': 'task-a', 'mode': 'EXECUTION',
                       'status': 'PAUSED', 'can_end': True, 'attempts': []}
                async def operation(name, **params):
                    if name == 'task.list': return [{'task_id': 'task-a', 'name': '任务 A'}]
                    if name in {'organization.category.list', 'environment.list', 'step.list'}: return []
                    if name == 'run.instances': return [dict(run)] if run['can_end'] else []
                    if name == 'run.start': run['status'] = 'RUNNING'; return {}
                    if name == 'run.control': run.update(status='CANCELLED', can_end=False); return {}
                    raise AssertionError(name)
                controller = MagicMock()
                controller.call = operation
                controller.home_run_summary = AsyncMock(side_effect=lambda active: {
                    **EMPTY_HISTORY, 'recent': [] if active else [dict(run, result_count=0)]})
                controller.run_request = AsyncMock(return_value={'last_command': {'mode': 'ALL'}})
                bench = Workbench(controller)
                bench.confirm_end = AsyncMock(return_value=True)
                await bench.paint()
                stable = [e for e in client.elements.values() if any(c in e._classes for c in
                          ('tw-home-heading', 'tw-home-stats', 'tw-home-task', 'tw-home-quick', 'tw-home-grid', 'tw-home-bottom'))]
                def texts():
                    return [getattr(e, 'text', None) for e in client.elements.values()]
                with patch.object(bench.content, 'clear', wraps=bench.content.clear) as clear:
                    await bench.resume_home_run(dict(run), {'last_command': {'mode': 'ALL'}})
                    self.assertEqual(clear.call_count, 0)
                    self.assertTrue(all(not e.is_deleted for e in stable))
                    self.assertNotIn('继续执行', texts())
                    await bench.end_home_run(dict(run))
                    self.assertEqual(clear.call_count, 0)
                    self.assertTrue(all(not e.is_deleted for e in stable))
                    self.assertIn('暂无需要操作的活跃执行', texts())
                    self.assertTrue(any(isinstance(e, ui.table) and e.rows[0]['status'] == '已结束'
                                        for e in client.elements.values()))
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_home_refresh_keeps_existing_run_visible_while_request_is_pending(self):
        from nicegui.client import Client
        from nicegui.page import page
        from unittest.mock import MagicMock
        client = Client(page('/home-refresh-wait'))
        async def scenario():
            with client:
                run = {'run_id': 'paused', 'task_id': 'task-a', 'mode': 'EXECUTION',
                       'status': 'PAUSED', 'can_end': True, 'attempts': []}
                async def operation(name, **params):
                    if name == 'task.list': return [{'task_id': 'task-a', 'name': '任务 A'}]
                    if name in {'organization.category.list', 'environment.list', 'step.list'}: return []
                    if name == 'run.instances': return [dict(run)]
                    raise AssertionError(name)
                controller = MagicMock()
                controller.call = operation
                controller.home_run_summary = AsyncMock(return_value=EMPTY_HISTORY)
                controller.run_request = AsyncMock(return_value={})
                bench = Workbench(controller)
                await bench.paint()
                card = next(e for e in client.elements.values() if 'tw-home-run' in e._classes)
                entered, release = asyncio.Event(), asyncio.Event()
                async def delayed(_run_id):
                    entered.set()
                    await release.wait()
                    return {}
                controller.run_request = delayed
                refreshing = asyncio.create_task(bench.home_page.refresh())
                await entered.wait()
                try:
                    self.assertFalse(card.is_deleted, 'keep current layout until refresh data is complete')
                finally:
                    release.set()
                    await refreshing
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_reconciliation_requires_choice_and_cancel_does_not_write(self):
        from nicegui.client import Client
        from nicegui.page import page

        client = Client(page('/reconcile-choice'))

        async def scenario():
            workbench = Workbench.__new__(Workbench)
            workbench.controller = SimpleNamespace(call=AsyncMock())
            workbench.refresh_run = AsyncMock()
            workbench.busy = True
            callbacks = {}

            def button(title, callback, **kwargs):
                callbacks[title] = callback
                return Workbench.button(workbench, title, callback, **kwargs)

            workbench.button = button
            with client:
                await workbench.reconcile_dialog({'attempt_id': 'attempt-exact'})
                dialog = next(el for el in client.elements.values() if isinstance(el, ui.dialog) and el.value)
                controls = list(dialog.descendants())
                save = next(el for el in controls if getattr(el, 'text', None) == '保存核对结果')
                self.assertFalse(save.enabled)
                # Opening the dialog is itself a busy workbench action. Its
                # completion must preserve the form's disabled state.
                workbench._set_button_busy(save, False)
                self.assertFalse(save.enabled)
                workbench.busy = False
                cancel = next(el for el in controls if getattr(el, 'text', None) == '取消')
                next(event.handler for event in cancel._event_listeners.values() if event.type == 'click')(None)
                self.assertFalse(dialog.value)
                workbench.controller.call.assert_not_awaited()

                await workbench.reconcile_dialog({'attempt_id': 'attempt-exact'})
                dialog = next(el for el in client.elements.values() if isinstance(el, ui.dialog) and el.value)
                controls = list(dialog.descendants())
                decision = next(el for el in controls if isinstance(el, ui.select))
                decision.value = 'not_completed'
                evidence = next(el for el in controls if isinstance(el, ui.textarea))
                evidence.value = '纯计算超时，无外部动作'
                save = next(el for el in controls if getattr(el, 'text', None) == '保存核对结果')
                self.assertTrue(save.enabled)
                await callbacks['保存核对结果']()
                args = workbench.controller.call.await_args
                self.assertEqual(args.args, ('run.reconcile',))
                self.assertEqual(args.kwargs['attempt_id'], 'attempt-exact')
                self.assertEqual(args.kwargs['decision'], 'not_completed')
                self.assertEqual(args.kwargs['evidence'], {'manual_query': '纯计算超时，无外部动作'})
                self.assertFalse(dialog.value)
                workbench.refresh_run.assert_awaited_once()

        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_home_shows_active_actions_pending_reconciliation_and_recent_results(self):
        from nicegui.client import Client
        from nicegui.page import page

        async def scenario():
            running = {"run_id": "running", "task_id": "task-a", "mode": "EXECUTION", "status": "RUNNING", "can_end": True, "attempts": []}
            import json
            running['definition_json'] = json.dumps({'steps': [
                {'step_id': 'old-a', 'name': '原始步骤'}, {'step_id': 'old-b', 'name': '原始后续步骤'}]})
            running['attempts'] = [{'step_id': 'old-a', 'valid': True, 'status': 'SUCCEEDED'}]
            waiting = {"run_id": "waiting", "task_id": "task-a", "mode": "EXECUTION", "status": "PAUSED", "can_end": True, "attempts": []}
            waiting['definition_json'] = json.dumps({'steps': [{'step_id': 'loop-a', 'name': '原始循环步骤'}],
                'flow': {'root': {'id': 'root', 'kind': 'sequence', 'children': [
                    {'id': 'repeat', 'kind': 'loop', 'body': {'id': 'body', 'kind': 'sequence',
                     'children': [{'id': 'loop-a', 'kind': 'action', 'step_id': 'loop-a'}]}}]}}})
            waiting['attempts'] = [
                {'step_id': 'loop-a', 'valid': True, 'status': 'SUCCEEDED'},
                {'step_id': 'loop-a', 'valid': True, 'status': 'SUCCEEDED'},
                {'step_id': 'loop-a', 'valid': False, 'status': 'SUCCEEDED'}]
            waiting['flow_cursor_json'] = json.dumps({'pending': {
                'step_id': 'loop-a', 'node_id': 'loop-a', 'execution_path': '/root/repeat/2/body/loop-a'}})
            paused = {"run_id": "paused", "task_id": "task-a", "mode": "EXECUTION", "status": "PAUSED", "can_end": True, "attempts": []}
            retained = {"run_id": "retained", "task_id": "task-a", "mode": "EXECUTION", "status": "SUCCEEDED", "can_end": True, "attempts": []}
            unknown_attempt = {"attempt_id": "attempt-unknown", "step_id": "step-a", "valid": True, "status": "UNKNOWN", "effect_state": "UNKNOWN", "error_summary": "结果需要人工核对"}
            uncertain = {"run_id": "uncertain", "task_id": "task-a", "mode": "EXECUTION", "status": "INTERRUPTED", "can_end": True, "instance_type": "execution", "attempts": [unknown_attempt]}
            history = {"run_id": "history", "task_id": "task-a", "mode": "EXECUTION", "status": "SUCCEEDED", "can_end": False, "attempts": []}

            async def run_request(run_id):
                if run_id == "waiting":
                    return {"waiting_input": {"id": "input-1", "scope": "task"}}
                return {"last_command": {"mode": "UNTIL", "target": "step-a", "retry": None, "from": None}}

            async def call(operation, **kwargs):
                if operation == "task.list": return [{"task_id": "task-a", "name": "处理任务", "updated_at": "2026-09-26", "description": ""}]
                if operation == "organization.category.list": return []
                if operation == "environment.list": return []
                if operation == "run.instances": return [running, waiting, paused, retained, uncertain]
                if operation == "step.list": return [{"step_id": "step-a", "name": "录入信息", "validation_state": "VALIDATED"}]
                raise AssertionError(operation)

            workbench = Workbench.__new__(Workbench)
            summary = {'pending_count': 1, 'pending': [{**unknown_attempt, 'run_id': 'uncertain',
                       'task_id': 'task-a', 'step_name': '录入信息', 'can_end': True}],
                       'recent': [{**history, 'result_count': 0}], 'today_count': 0}
            workbench.controller = SimpleNamespace(call=call, run_request=run_request,
                                                   home_run_summary=AsyncMock(return_value=summary))
            workbench.page = "home"
            workbench.page_generation = 1
            workbench.tasks_page = SimpleNamespace(
                task_dialog=AsyncMock(), import_task_dialog=AsyncMock(),
                open_task=AsyncMock(),
            )
            workbench.planning_page = SimpleNamespace(create=AsyncMock())
            workbench.button = lambda title, callback, **kwargs: ui.button(title, on_click=callback)
            with ui.column():
                await workbench.workbench_home()

            elements = list(ui.context.client.elements.values())
            texts = {getattr(element, "text", None) for element in elements}
            self.assertTrue({"活跃执行", "继续执行", "填写输入", "待核对结果", "核对结果", "全部记录", "结束"}.issubset(texts))
            self.assertTrue({"任务总数", "活跃执行", "今日执行", "待处理", "最近执行结果", "快速开始"}.issubset(texts))
            self.assertTrue({"本地任务", "当前可操作实例", "按本地日期统计", "需要人工核对"}.isdisjoint(texts))
            self.assertEqual(sum(getattr(element, "text", None) == "结果需要人工核对" for element in elements), 1)
            self.assertNotIn("查看查询结果", texts)
            self.assertIn('已完成 1/2 步', texts)
            self.assertIn('当前节点：原始后续步骤', texts)
            self.assertIn('已完成 2 次动作', texts)
            self.assertIn('当前节点：原始循环步骤 · 第 3 轮', texts)
            self.assertEqual(sum('tw-home-progress' in e.classes for e in elements), 1)
            section_panels = {}
            for element in elements:
                title = getattr(element, "text", None)
                if title not in {"最近更新任务", "最近执行结果", "快速开始", "活跃执行"}:
                    continue
                if "tw-section-title" not in str(getattr(element, "_classes", "")):
                    continue
                parent = element
                while parent is not None:
                    slot = getattr(parent, "parent_slot", None)
                    parent = slot._parent() if slot is not None else None
                    if parent is not None and "tw-home-panel" in getattr(parent, "_classes", []):
                        section_panels[title] = parent
                        break
            self.assertEqual(set(section_panels), {"最近更新任务", "最近执行结果", "快速开始", "活跃执行"})
            top_row = section_panels["最近更新任务"].parent_slot._parent()
            self.assertIs(top_row, section_panels["最近执行结果"].parent_slot._parent())
            bottom_row = section_panels["快速开始"].parent_slot._parent()
            self.assertIs(bottom_row, section_panels["活跃执行"].parent_slot._parent())
            dashboard = top_row.parent_slot._parent()
            self.assertIs(dashboard, bottom_row.parent_slot._parent())
            self.assertLess(dashboard.default_slot.children.index(top_row), dashboard.default_slot.children.index(bottom_row))
            self.assertLess(top_row.default_slot.children.index(section_panels["最近更新任务"]),
                            top_row.default_slot.children.index(section_panels["最近执行结果"]))
            self.assertLess(bottom_row.default_slot.children.index(section_panels["快速开始"]),
                            bottom_row.default_slot.children.index(section_panels["活跃执行"]))
            workbench.controller.home_run_summary.reset_mock()
            await workbench._update_run_views({('log', 'running')})
            workbench.controller.home_run_summary.assert_not_awaited()
            workbench.controller.home_run_summary.return_value = dict(summary, pending_count=0, pending=[])
            await workbench._update_run_views({('attention', 'uncertain'), ('run', 'uncertain')})
            self.assertEqual(workbench.home_page._summary_values[-1].text, '0')
            self.assertFalse(any('tw-home-pending' in el._classes for el in ui.context.client.elements.values()))

        client = Client(page("/workbench-home-actions"))
        try:
            async def within_client():
                with client:
                    await scenario()
            asyncio.run(within_client())
        finally:
            client.delete()

    def test_home_create_plan_opens_the_created_plan(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.desktop.pages.planning import PlanningPage
        from taskweave.desktop.state import PlanningPageState

        async def scenario():
            created = []
            callbacks = {}

            async def operation(operation_name, **params):
                if operation_name == "plan.create":
                    created.append(params)
                    return {"plan_id": "created-plan"}
                return []

            workbench = Workbench.__new__(Workbench)
            workbench.controller = SimpleNamespace(call=operation, home_run_summary=AsyncMock(return_value=EMPTY_HISTORY))
            workbench.page, workbench.page_generation = "home", 1
            workbench.paint = AsyncMock()

            async def navigate(route):
                workbench.page = route
                workbench.page_generation += 1
                home.clear()
                self.assertFalse(ui.context.slot.parent.is_deleted)
                return True

            workbench.navigate = AsyncMock(side_effect=navigate)
            workbench.tasks_page = SimpleNamespace(task_dialog=AsyncMock(), import_task_dialog=AsyncMock())

            def button(title, callback, **kwargs):
                callbacks[title] = callback
                return ui.button(title, on_click=callback)

            workbench.button = button
            workbench.planning_page = PlanningPage(
                workbench.controller, PlanningPageState(), button,
                workbench.paint, workbench.navigate, AsyncMock(),
                page_identity=lambda: (workbench.page, workbench.page_generation),
            )
            with ui.column() as home:
                with ui.column() as callback_parent:
                    await workbench.workbench_home()
            with callback_parent:
                await callbacks["新建规划"]()
            self.assertEqual(created, [{"name": "新规划"}])
            self.assertEqual(workbench.planning_page.state.plan_id, "created-plan")
            self.assertEqual(workbench.page, "planning")
            workbench.navigate.assert_awaited_once_with("planning")

        client = Client(page("/home-create-plan-regression"))
        try:
            async def within_client():
                with client:
                    await scenario()
            asyncio.run(within_client())
        finally:
            client.delete()

    def test_home_new_execution_opens_dialog_before_navigation(self):
        from nicegui.client import Client
        from nicegui.page import page
        client = Client(page('/home-new-execution'))
        async def scenario():
            with client:
                workbench = Workbench.__new__(Workbench)
                workbench.page = 'home'
                workbench.run_page = SimpleNamespace(open_create=AsyncMock())
                workbench.navigate = AsyncMock(return_value=True)
                await workbench._open_new_execution()
                workbench.run_page.open_create.assert_awaited_once()
                workbench.navigate.assert_not_awaited()
                await workbench.run_page.open_create.call_args.kwargs['on_created']()
                workbench.navigate.assert_awaited_once_with('executions')
                workbench.navigate.reset_mock()
                workbench.run_page.open_create.reset_mock()
                await workbench.open_task_execution('chosen-task')
                self.assertEqual(workbench.run_page.open_create.call_args.args, ('chosen-task',))
                workbench.navigate.assert_not_awaited()
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_home_create_plan_respects_cancelled_navigation(self):
        workbench = Workbench.__new__(Workbench)
        workbench.navigate = AsyncMock(return_value=False)
        workbench.planning_page = SimpleNamespace(create=AsyncMock())
        asyncio.run(workbench._open_new_plan())
        workbench.planning_page.create.assert_not_awaited()

    def test_home_resume_uses_last_core_command_and_end_respects_can_end(self):
        async def scenario():
            controller = SimpleNamespace(call=AsyncMock())
            workbench = Workbench.__new__(Workbench)
            workbench.controller = controller
            workbench.paint = AsyncMock()
            workbench.confirm_end = AsyncMock(return_value=True)
            run = {"run_id": "paused", "status": "PAUSED", "can_end": True}
            request = {"last_command": {"mode": "UNTIL", "target": "step-2", "retry": "step-1", "from": None}}
            await workbench.resume_home_run(run, request)
            self.assertEqual(controller.call.await_args.args[0], "run.start")
            self.assertEqual(controller.call.await_args.kwargs["mode"], "UNTIL")
            self.assertEqual(controller.call.await_args.kwargs["target_step_id"], "step-2")
            self.assertEqual(controller.call.await_args.kwargs["retry_step_id"], "step-1")

            controller.call.reset_mock()
            await workbench.end_home_run({"run_id": "stale", "status": "PAUSED", "can_end": False})
            controller.call.assert_not_awaited()
            workbench.confirm_end.assert_not_awaited()

            await workbench.end_home_run({"run_id": "running", "status": "RUNNING", "can_end": True})
            self.assertEqual(controller.call.await_args.args[0], "run.control")
            self.assertEqual(controller.call.await_args.kwargs["operation"], "cancel")

        asyncio.run(scenario())

    def test_home_reconciliation_opens_existing_run_review_flow(self):
        async def scenario():
            workbench = Workbench.__new__(Workbench)
            workbench.execution_state = ExecutionPageState()
            workbench.run_id = None
            workbench.navigate = AsyncMock(return_value=True)
            workbench.reconcile_dialog = AsyncMock()
            run = {"run_id": "unknown-run"}
            attempt = {"attempt_id": "attempt-unknown"}
            await workbench.reconcile_home_run(run, attempt)
            self.assertEqual(workbench.run_id, "unknown-run")
            workbench.navigate.assert_awaited_once_with("executions")
            workbench.reconcile_dialog.assert_awaited_once_with(attempt)
            owned = dict(attempt, sequence_run_id="owner", sequence_execution_path="/first")
            await workbench.reconcile_home_run(run, owned)
            self.assertEqual(workbench.run_id, "owner")
            workbench.reconcile_dialog.assert_awaited_with(owned)

        asyncio.run(scenario())

    def test_home_continue_end_and_reconcile_submit_to_real_temporary_application(self):
        import tempfile
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        async def exercise(app, run_id):
            controller = DesktopController(app)
            workbench = Workbench.__new__(Workbench)
            workbench.controller = controller
            workbench.paint = AsyncMock()
            workbench.confirm_end = AsyncMock(return_value=True)
            workbench.page = "home"
            workbench.run_id = None
            workbench.execution_state = ExecutionPageState()

            request = await controller.run_request(run_id)
            await workbench.resume_home_run(await controller.call("run.get", run_id=run_id), request)
            resumed = await asyncio.to_thread(app.coordinator.wait, run_id, timeout=10)
            self.assertIn(resumed["status"], {"PAUSED", "SUCCEEDED"})

            if resumed["status"] == "PAUSED":
                await workbench.end_home_run(resumed)
                ended = await controller.call("run.get", run_id=run_id)
                self.assertEqual(ended["status"], "CANCELLED")

            attempt = resumed["attempts"][0]
            app.storage.execute("UPDATE step_attempts SET status='UNKNOWN', effect_state='UNKNOWN' WHERE attempt_id=?", (attempt["attempt_id"],))
            app.storage.execute("UPDATE task_runs SET status='INTERRUPTED' WHERE run_id=?", (run_id,))
            result = await controller.call("run.reconcile", attempt_id=attempt["attempt_id"], decision="not_completed", evidence={"source": "local fixture"}, command_id="local-reconcile")
            self.assertEqual(result["decision"], "not_completed")
            self.assertEqual((await controller.call("run.get", run_id=run_id))["status"], "PAUSED")

        with tempfile.TemporaryDirectory(prefix="taskweave-home-actions-") as home:
            app = Application(home)
            try:
                task = app.repositories.tasks.create_task("local action fixture", {"type": "object", "properties": {}})
                first = app.repositories.steps.save_step(task["task_id"], {"name": "one", "step_content": 'async def run(ctx, inputs):\n    return ctx.result(data={"ok": True})\n'})
                second = app.repositories.steps.save_step(task["task_id"], {"name": "two", "step_content": 'async def run(ctx, inputs):\n    return ctx.result(data={"ok": True})\n'})
                app.confirm_step_manual(first["step_id"], first["content_hash"])
                app.confirm_step_manual(second["step_id"], second["content_hash"])
                run = app.create_run(task["task_id"])
                app.coordinator.start(run["run_id"], "local-next", mode="NEXT")
                self.assertEqual(app.coordinator.wait(run["run_id"], timeout=10)["status"], "PAUSED")
                asyncio.run(exercise(app, run["run_id"]))
            finally:
                app.close()

    def test_late_home_responses_do_not_append_to_the_next_page(self):
        from nicegui.client import Client
        from nicegui.page import page

        async def scenario():
            home_started, home_release = asyncio.Event(), asyncio.Event()
            steps_started, steps_release = asyncio.Event(), asyncio.Event()
            task_list_calls = 0

            async def call(operation, **kwargs):
                nonlocal task_list_calls
                if operation == "task.list":
                    task_list_calls += 1
                    if task_list_calls == 1:
                        home_started.set()
                        await home_release.wait()
                        return []
                    return [{"task_id": "task-a", "name": "任务 A", "updated_at": "2026-09-26"}]
                if operation in {"run.list", "run.instances"}:
                    return []
                if operation in {"organization.category.list", "environment.list"}:
                    return []
                if operation == "step.list":
                    steps_started.set()
                    await steps_release.wait()
                    return []
                raise AssertionError(operation)

            workbench = Workbench.__new__(Workbench)
            workbench.controller = type("Controller", (), {"call": staticmethod(call)})()
            workbench.page = "home"
            workbench.page_generation = 1
            workbench.tasks_page = type("TasksPage", (), {"task_dialog": AsyncMock()})()
            workbench.button = lambda title, callback, **kwargs: ui.button(title, on_click=callback)

            with ui.column() as content:
                pending = asyncio.create_task(workbench.workbench_home())
                await home_started.wait()
                workbench.page = "tasks"
                workbench.page_generation += 1
                content.clear()
                ui.label("新任务页")
                home_release.set()
                await pending
                texts = [getattr(element, "text", None) for element in content.descendants()]
                self.assertIn("新任务页", texts)
                self.assertNotIn("工作台", texts)

                workbench.page = "home"
                workbench.page_generation += 1
                pending = asyncio.create_task(workbench.workbench_home())
                await steps_started.wait()
                workbench.page = "tasks"
                workbench.page_generation += 1
                content.clear()
                ui.label("下一任务页")
                steps_release.set()
                await pending
                texts = [getattr(element, "text", None) for element in content.descendants()]
                self.assertIn("下一任务页", texts)
                self.assertNotIn("工作台", texts)
                self.assertNotIn("最近任务", texts)

        client = Client(page("/workbench-home-event-race"))
        try:
            async def within_client():
                with client:
                    await scenario()
            asyncio.run(within_client())
        finally:
            client.delete()
