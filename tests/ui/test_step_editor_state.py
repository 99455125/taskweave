"""Step editor saves keep the identity they started with."""

import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock

from taskweave.desktop.state import StepEditorState
from taskweave.desktop.workbench import Workbench


class StepEditorStateTests(unittest.TestCase):
    def test_successful_single_trial_then_batch_confirmation_from_flow_footer(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home, registry_factory='tests._plugin_fixture:build_registry') as app:
            task = app.repositories.tasks.create_task('Confirmed trial with structured task flow')['task_id']
            first = app.repositories.steps.save_step(task, {'name': 'First',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"marker": "first"})\n'})
            second = app.repositories.steps.save_step(task, {'name': 'Second',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"marker": "second"})\n',
                'input_schema': {'type': 'object', 'properties': {'marker': {'type': 'string'}}},
                'bindings': {'marker': {'ref': {'source': 'step', 'step_id': first['step_id'], 'pointer': '/marker'}}}})
            flow = {'version': 2, 'root': {'id': 'root', 'kind': 'sequence', 'children': [
                {'id': first['step_id'], 'kind': 'action', 'step_id': first['step_id']},
                {'id': 'choose', 'kind': 'if', 'name': '条件分支', 'cases': [{'id': 'yes', 'name': '分支 1', 'condition': {'op': 'eq', 'left': {'literal': True}, 'right': {'literal': True}},
                    'body': {'id': 'yes-body', 'kind': 'sequence', 'children': [
                        {'id': second['step_id'], 'kind': 'action', 'step_id': second['step_id']}]} }],
                 'default': {'id': 'no', 'name': '否则', 'body': {'id': 'no-body', 'kind': 'sequence', 'children': []}}}]}}
            app.repositories.tasks.save_flow(task, flow, app.repositories.tasks.definition_hash(task))
            client = Client(page('/confirmed-trial-bound-editor'))
            async def scenario():
                with client:
                    controller = DesktopController(app)
                    wb = Workbench(controller)
                    await wb.navigate('editor', task_id=task, step_id=first['step_id'])
                    trial = await asyncio.to_thread(app.trial_step, first['step_id'], {}, 'confirmed-trial-fixture')
                    done = await asyncio.to_thread(app.runs.wait, trial['run_id'])
                    self.assertEqual(done['status'], 'SUCCEEDED')
                    wb.trials[first['step_id']] = trial['run_id']
                    from nicegui import ui
                    from inspect import getclosurevars
                    confirmations = [e for e in client.elements.values() if isinstance(e, ui.button) and e.text == '确认此版本']
                    self.assertEqual(len(confirmations), 1)
                    click = next(v for v in confirmations[0]._event_listeners.values() if v.type == 'click')
                    await getclosurevars(click.handler).nonlocals['callback']()
                    self.assertEqual(app.repositories.steps.step(first['step_id'])['validation_state'], 'VALIDATED')
                    self.assertEqual(app.repositories.steps.step(first['step_id'])['validation_source'], 'TRIAL')
                    labels = {getattr(e, 'text', '') for e in client.elements.values()}
                    self.assertIn('已保存版本调试：成功', labels)
                    self.assertIn('已保存版本确认：依据调试确认', labels)
                    wb.edit_controls['code'].value = 'async def run(ctx, inputs):\n    return ctx.result(data={"marker": "new"})\n'
                    await wb.save_editor()
                    labels = {getattr(e, 'text', '') for e in client.elements.values()}
                    self.assertIn('已保存版本调试：暂无有效尝试', labels)
                    self.assertIn('已保存版本确认：待确认', labels)
                    from unittest.mock import patch
                    original_await = ui.dialog.__await__
                    def approve(dialog):
                        asyncio.get_running_loop().call_soon(dialog.submit, True)
                        return original_await(dialog)
                    with patch.object(ui.dialog, '__await__', approve), patch.object(ui, 'notify') as notify:
                        await wb.step_ai_editor.confirm_step(wb.paint)
                        self.assertIn('已人工确认此步骤版本', [call.args[0] for call in notify.call_args_list])
                    labels = {getattr(e, 'text', '') for e in client.elements.values()}
                    self.assertIn('已保存版本确认：人工确认', labels)
                    self.assertIn('已保存版本调试：暂无有效尝试', labels)
                    wb.edit_controls['code'].value = first['step_content']
                    await wb.save_editor()
                    confirmations = [e for e in client.elements.values() if isinstance(e, ui.button) and e.text == '确认此版本']
                    click = next(v for v in confirmations[0]._event_listeners.values() if v.type == 'click')
                    await getclosurevars(click.handler).nonlocals['callback']()
                    await wb.navigate('editor', task_id=task, step_id=second['step_id'])
                    self.assertEqual(await controller.previous_result(task, first['step_id']), {'marker': 'first'})
                    self.assertEqual(wb.edit_controls['code'].value, second['step_content'])
                    wb.edit_controls['name'].value = 'Second edited before batch confirmation'
                    from nicegui import ui
                    footer = next(e for e in client.elements.values() if 'tw-flow-footer' in e.classes)
                    buttons = [e for e in footer.descendants() if isinstance(e, ui.button) and e.text == '批量确认步骤']
                    self.assertEqual(len(buttons), 1)
                    button = buttons[0]
                    self.assertFalse(any(getattr(e, 'text', '') in ('确认全部步骤', '流程已确认', '流程待确认') for e in client.elements.values()))
                    self.assertEqual(sum(getattr(e, 'text', '') == '批量确认步骤' for e in client.elements.values()), 1)
                    from inspect import getclosurevars
                    click = next(v for v in button._event_listeners.values() if v.type == 'click')
                    await getclosurevars(click.handler).nonlocals['callback']()
                    self.assertEqual(app.repositories.steps.step(second['step_id'])['validation_state'], 'VALIDATED')
                    self.assertEqual(app.repositories.steps.step(second['step_id'])['validation_source'], 'MANUAL')
                    self.assertEqual(app.repositories.steps.step(first['step_id'])['validation_source'], 'TRIAL')
                    self.assertEqual([run['run_id'] for run in app.repositories.runs.list_runs()], [trial['run_id']])
                    self.assertEqual(wb.step_id, second['step_id'])
                    for expected in (first, {**second, 'name': 'Second edited before batch confirmation'}):
                        actual = app.repositories.steps.step(expected['step_id'])
                        self.assertEqual(actual['name'], expected['name'])
                        self.assertEqual(actual['step_content'], expected['step_content'])
                        self.assertEqual(actual['position'], expected['position'])
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_flow_footer_resolves_dirty_control_before_saving_and_confirming_steps(self):
        from inspect import getclosurevars
        from unittest.mock import patch
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        from taskweave.presentation.flow_editor import insert_control, find_node
        with tempfile.TemporaryDirectory() as home, Application(home, registry_factory='tests._plugin_fixture:build_registry') as app:
            task = app.repositories.tasks.create_task('Confirm dirty control')['task_id']
            step = app.repositories.steps.save_step(task, {'name': 'Original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            flow, node_id = insert_control(app.tasks.flow(task), 'foreach')
            app.tasks.save_flow(task, flow, app.tasks.definition_hash(task))
            client = Client(page('/confirm-dirty-control'))
            async def scenario():
                with client:
                    wb = Workbench(DesktopController(app))
                    await wb.navigate('editor', task_id=task, step_id=step['step_id'])
                    wb.edit_controls['name'].value = 'Saved when confirmed'
                    configure = next(e for e in client.elements.values() if e.props.get('aria-label') == '配置列表遍历')
                    click = next(v for v in configure._event_listeners.values() if v.type == 'click')
                    await getclosurevars(click.handler).nonlocals['callback']()
                    limit = next(e for e in client.elements.values() if e.props.get('label') == '最多项数')
                    limit.value = 42
                    footer = next(e for e in client.elements.values() if 'tw-flow-footer' in e.classes)
                    button = next(e for e in footer.descendants() if getattr(e, 'text', '') == '批量确认步骤')
                    click = next(v for v in button._event_listeners.values() if v.type == 'click')
                    confirm = getclosurevars(click.handler).nonlocals['callback']
                    choices = iter(('stay', 'save'))
                    async def decision():
                        return next(choices)
                    with patch.object(ui.dialog, '__await__', lambda _: decision().__await__()):
                        await confirm()
                        unchanged = app.repositories.steps.step(step['step_id'])
                        self.assertEqual((unchanged['name'], unchanged['validation_state']), ('Original', 'DRAFT'))
                        self.assertEqual(find_node(app.tasks.flow(task), node_id)[0]['max_items'], 1000)
                        self.assertEqual(limit.value, 42)
                        await confirm()
                    confirmed = app.repositories.steps.step(step['step_id'])
                    self.assertEqual((confirmed['name'], confirmed['validation_state'], confirmed['validation_source']),
                                     ('Saved when confirmed', 'VALIDATED', 'MANUAL'))
                    self.assertEqual(find_node(app.tasks.flow(task), node_id)[0]['max_items'], 42)
                    self.assertEqual(app.repositories.runs.list_runs(), [])
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_failed_binding_render_cannot_save_previous_step_into_selected_step(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        from taskweave.core.validation import TaskError
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as home, Application(home, registry_factory='tests._plugin_fixture:build_registry') as app:
            task = app.repositories.tasks.create_task('Failed editor construction')['task_id']
            first = app.repositories.steps.save_step(task, {'name': 'First', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"first": True})\n'})
            second = app.repositories.steps.save_step(task, {'name': 'Second', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"second": True})\n',
                'input_schema': {'type': 'object', 'properties': {'value': {'type': 'string'}}},
                'bindings': {'value': {'ref': {'source': 'step', 'step_id': first['step_id'], 'pointer': '/value'}}}})
            client = Client(page('/failed-editor-construction'))
            async def scenario():
                with client:
                    controller = DesktopController(app)
                    wb = Workbench(controller)
                    await wb.navigate('editor', task_id=task, step_id=first['step_id'])
                    with patch.object(controller, 'previous_result', AsyncMock(side_effect=TaskError('RESULT_NOT_FOUND'))):
                        with self.assertRaises(TaskError) as failure:
                            await wb.navigate('editor', task_id=task, step_id=second['step_id'])
                        self.assertEqual(failure.exception.code, 'RESULT_NOT_FOUND')
                    with self.assertRaises(TaskError) as save_error:
                        await wb.save_editor()
                    self.assertIn(save_error.exception.code, {'EDITOR_NOT_READY', 'EDITOR_CHANGED'})
                    for expected in (first, second):
                        actual = app.repositories.steps.step(expected['step_id'])
                        self.assertEqual(actual['name'], expected['name'])
                        self.assertEqual(actual['step_content'], expected['step_content'])
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_superseded_repaint_cannot_publish_old_controls_into_new_step(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as home, Application(home, registry_factory='tests._plugin_fixture:build_registry') as app:
            task = app.repositories.tasks.create_task('Superseded repaint')['task_id']
            first = app.repositories.steps.save_step(task, {'name': 'First', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"first": True})\n',
                'input_schema': {'type': 'object', 'properties': {'key': {'type': 'string'}}},
                'bindings': {'key': {'ref': {'source': 'environment', 'pointer': '/key'}}}})
            second = app.repositories.steps.save_step(task, {'name': 'Second', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"second": True})\n'})
            client = Client(page('/superseded-repaint'))
            async def scenario():
                with client:
                    controller = DesktopController(app)
                    wb = Workbench(controller)
                    await wb.navigate('editor', task_id=task, step_id=first['step_id'])
                    held, resume = asyncio.Event(), asyncio.Event()
                    call = controller.call
                    blocked = False
                    async def delayed(operation, **params):
                        nonlocal blocked
                        if operation == 'environment.list' and wb.step_id == first['step_id'] and not blocked:
                            blocked = True
                            held.set()
                            await resume.wait()
                        return await call(operation, **params)
                    async def repaint_with_slot():
                        with client:
                            await wb.paint()
                    with patch.object(controller, 'call', side_effect=delayed):
                        repaint = asyncio.create_task(repaint_with_slot())
                        try:
                            await asyncio.wait_for(held.wait(), 3)
                            await wb.navigate('editor', task_id=task, step_id=second['step_id'])
                        finally:
                            resume.set()
                            await repaint
                    self.assertEqual(wb.edit_controls['code'].value, second['step_content'])
                    self.assertFalse(wb.edit_controls['code'].is_deleted)
                    await wb.save_editor()
                    self.assertEqual(app.repositories.steps.step(second['step_id'])['step_content'], second['step_content'])
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_action_insertion_uses_cursor_line_indentation_and_preserves_return(self):
        from taskweave.desktop.components.step_editor import insert_action_source
        source = ('async def run(ctx, inputs):\n'
                  '    title = "记录📄"\n'
                  '    if inputs:\n'
                  '        title = inputs["title"]\n'
                  '    return ctx.result(data=inputs)\n')
        position = source.index('title = inputs') + 5
        result = insert_action_source(source, "value = await ctx.call('file.read', {'path': 'local.txt'})", position)
        self.assertIn("        value = await ctx.call('file.read', {'path': 'local.txt'})\n        title", result)
        self.assertIn('    return ctx.result(data=inputs)', result)
        self.assertEqual(result.replace("        value = await ctx.call('file.read', {'path': 'local.txt'})\n", ''), source)
        from taskweave.core.validation import TaskError
        with self.assertRaises(TaskError):
            insert_action_source(source, 'value = 1', 0)

    def test_action_insertion_respects_multiline_statement_boundaries(self):
        import ast
        from taskweave.desktop.components.step_editor import insert_action_source
        source = ('async def run(ctx, inputs):\n'
                  '    title = """记录\n'
                  '第二行\n'
                  '    最后一行"""\n'
                  '    return ctx.result(\n'
                  '        data={"title": title}\n'
                  '    )\n')
        invocation = "value = await ctx.call('fixture.echo', {})"
        for marker, before in [('第二行', '    title ='), ('data={', '    return')]:
            result = insert_action_source(source, invocation, source.index(marker) + 2)
            ast.parse(result)
            self.assertIn('    ' + invocation + '\n' + before, result)
            self.assertEqual(result.replace('    ' + invocation + '\n', ''), source)

    def test_action_preview_tracks_parameters_without_editing_code(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home, registry_factory="tests._plugin_fixture:build_registry") as app:
            task = app.repositories.tasks.create_task('action preview')
            step = app.repositories.steps.save_step(task['task_id'], {'name': 'local',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            client = Client(page('/action-preview'))
            async def scenario():
                with client:
                    wb = Workbench(DesktopController(app))
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    action = next(e for e in client.elements.values() if e.props.get('label') == '插件动作')
                    wb.edit_controls['caps'].set_value(['fixture'])
                    self.assertNotIn('text.upper', action.options)
                    wb.edit_controls['caps'].set_value(['fixture', 'text'])
                    action.set_value('text.upper')
                    preview = next((e for e in client.elements.values() if 'tw-action-preview' in e.classes), None)
                    self.assertIsNotNone(preview, 'Action parameters need a live code preview')
                    text = next(e for e in client.elements.values() if e.props.get('aria-label') == 'text · 必录')
                    text.set_value('记录📄')
                    self.assertIn("'text': '记录📄'", preview.content)
                    self.assertEqual(wb.edit_controls['code'].value, step['step_content'])
                    self.assertEqual(wb.edit_controls['caps'].value, ['fixture', 'text'])
                    wb.edit_controls['caps'].set_value(['fixture'])
                    self.assertNotIn('text.upper', action.options)
                    self.assertNotEqual(action.value, 'text.upper')
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_web_candidate_review_closes_export_and_can_return_to_reply(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('inline web candidate')
            step = app.repositories.steps.save_step(task['task_id'], {'name': 'read local',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            client = Client(page('/inline-web-review'))
            async def scenario():
                with client:
                    wb = Workbench(DesktopController(app))
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    source = 'async def run(ctx, inputs):\n    return ctx.result(data={"review": 2})\n'
                    import json
                    reply_text = json.dumps({'step_content': source, 'explanation': 'local reply'})
                    callbacks = {}
                    original_button = wb.step_ai_editor.button
                    def button(label, callback, **kwargs):
                        callbacks[label] = callback
                        return original_button(label, callback, **kwargs)
                    wb.step_ai_editor.button = button
                    await wb.step_ai_editor.web_chat_dialog(step,
                        {'prompt': 'local fixture', 'expected_hash': step['content_hash'], 'messages': []},
                        False, repaint=wb.paint)
                    self.assertFalse(any(isinstance(e, ui.dialog) and e.value for e in client.elements.values()),
                                     'Web Chat prompt and reply belong beside the current code')
                    reply = next(e for e in client.elements.values() if e.props.get('label') == '粘贴网页 AI 回复')
                    reply.set_value(reply_text)
                    await callbacks['解析并预览']()
                    self.assertFalse(any(isinstance(e, ui.dialog) and e.value for e in client.elements.values()),
                                     'Export must close before inline review')
                    side = next(e for e in client.elements.values() if 'tw-candidate-side' in e.classes)
                    self.assertTrue(side.visible)
                    back = next(e for e in side.descendants() if isinstance(e, ui.button) and e.text == '返回修改粘贴内容')
                    next(v.handler for v in back._event_listeners.values() if v.type == 'click')(None)
                    self.assertEqual(reply.value, reply_text)
                    self.assertEqual(sum(isinstance(e, ui.dialog) and bool(e.value) for e in client.elements.values()), 0)
                    chat = next(e for e in client.elements.values() if 'tw-chat-side' in e.classes)
                    self.assertTrue(chat.visible)
                    self.assertFalse(side.visible)
                    self.assertEqual(wb.edit_controls['code'].value, step['step_content'])
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_ai_candidate_review_is_inline_and_discard_keeps_the_same_code(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('inline candidate')
            step = app.repositories.steps.save_step(task['task_id'], {'name': 'read local',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            client = Client(page('/inline-review'))
            async def scenario():
                with client:
                    wb = Workbench(DesktopController(app))
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    code = wb.edit_controls['code']
                    candidate = {'explanation': 'local review', 'diagnostics': [], 'stale': False,
                                 'proposed_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"review": 1})\n'}
                    await wb.step_ai_editor.present_content_candidate(step, candidate, wb.step_ai_editor.identity(), wb.paint)
                    main = next((e for e in client.elements.values() if 'tw-candidate-main' in e.classes), None)
                    self.assertIsNotNone(main, 'Review belongs inside the code workspace')
                    self.assertTrue(main.visible)
                    self.assertFalse(any(isinstance(e, ui.dialog) and e.value for e in client.elements.values()))
                    side = next(e for e in client.elements.values() if 'tw-candidate-side' in e.classes)
                    self.assertTrue(side.visible)
                    labels = [getattr(e, 'text', '') for e in side.descendants()]
                    self.assertIn('仅采纳', labels)
                    self.assertIn('采纳并调试', labels)
                    discard = next(e for e in side.descendants() if isinstance(e, ui.button) and e.text == '舍弃')
                    next(v.handler for v in discard._event_listeners.values() if v.type == 'click')(None)
                    self.assertFalse(main.visible)
                    self.assertIs(wb.edit_controls['code'], code)
                    self.assertEqual(code.value, step['step_content'])
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['step_content'], step['step_content'])
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_code_assistant_switching_preserves_code_plugin_and_form_drafts(self):
        from types import SimpleNamespace
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('assistant layout')
            step = app.repositories.steps.save_step(task['task_id'], {'name': '查询记录', 'capabilities': []})
            client = Client(page('/code-assistant-switching'))
            async def scenario():
                with client:
                    wb = Workbench(DesktopController(app))
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    self.assertEqual(sum(isinstance(e, ui.button) and e.text == 'AI 编写'
                                         for e in client.elements.values()), 1)
                    tabs = next(e for e in client.elements.values() if 'tw-step-workspace-tabs' in e.classes)
                    await tabs._change_handlers[0](SimpleNamespace(value='code'))
                    code = wb.edit_controls['code']
                    code.set_value('async def run(ctx, inputs):\n    return ctx.result(data={"draft": True})\n')
                    supplement = next(e for e in client.elements.values() if e.props.get('label') == '本轮编写要求')
                    supplement.set_value('保留当前查询')
                    action_panel = next((e for e in client.elements.values() if 'tw-action-panel' in e.classes), None)
                    self.assertIsNotNone(action_panel, 'Actions need a switchable assistant panel')
                    ai_panel = next(e for e in client.elements.values() if 'tw-code-assistant' in e.classes)
                    action_selection = next(e for e in client.elements.values() if e.props.get('label') == '插件动作')
                    original_action = action_selection.value
                    toolbar = next(e for e in client.elements.values() if 'tw-code-toolbar' in e.classes)
                    def click(label, container=toolbar):
                        button = next(e for e in container.descendants() if isinstance(e, ui.button)
                                      and (e.text == label or e.props.get('aria-label') == label))
                        next(v.handler for v in button._event_listeners.values() if v.type == 'click')(None)
                    click('插入动作')
                    self.assertTrue(action_panel.visible)
                    self.assertFalse(ai_panel.visible)
                    click('AI 编写')
                    self.assertTrue(ai_panel.visible)
                    self.assertFalse(action_panel.visible)
                    self.assertEqual(supplement.value, '保留当前查询')
                    click('收起辅助区', next(e for e in client.elements.values() if 'tw-code-tools' in e.classes))
                    self.assertFalse(next(e for e in client.elements.values() if 'tw-code-tools' in e.classes).visible)
                    click('插入动作')
                    self.assertTrue(action_panel.visible)
                    self.assertEqual(action_selection.value, original_action)
                    await tabs._change_handlers[0](SimpleNamespace(value='basic'))
                    await tabs._change_handlers[0](SimpleNamespace(value='code'))
                    self.assertTrue(action_panel.visible)
                    self.assertIs(wb.edit_controls['code'], code)
                    self.assertIn('"draft": True', wb.step_editor.document()['step_content'])
                    self.assertEqual(wb.step_editor.document()['capabilities'], [])
                    flow_toggle = next(e for e in client.elements.values()
                                       if e.props.get('aria-label') == '展开或收起流程')
                    next(v.handler for v in flow_toggle._event_listeners.values() if v.type == 'click')(None)
                    flow_zoom = next(e for e in client.elements.values() if 'tw-flow-zoom' in e.classes)
                    flow_zoom.set_value(0.75)
                    # Full page rebuilds follow the existing save-then-paint contract.
                    await wb.save_editor()
                    await wb.paint()
                    self.assertFalse(next(e for e in client.elements.values() if 'tw-flow-canvas' in e.classes).visible)
                    self.assertEqual(next(e for e in client.elements.values() if 'tw-flow-zoom' in e.classes).value, 0.75)
                    self.assertTrue(next(e for e in client.elements.values() if 'tw-action-panel' in e.classes).visible)
                    self.assertEqual(next(e for e in client.elements.values() if e.props.get('label') == '本轮编写要求').value, '保留当前查询')
                    tabs = next(e for e in client.elements.values() if 'tw-step-workspace-tabs' in e.classes)
                    await tabs._change_handlers[0](SimpleNamespace(value='basic'))
                    heading = next(e for e in client.elements.values() if 'tw-step-config-heading' in e.classes)
                    self.assertFalse(any(isinstance(e, ui.button) and e.text == 'AI 编写' for e in heading.descendants()))
                    await tabs._change_handlers[0](SimpleNamespace(value='code'))
                    click('AI 编写', next(e for e in client.elements.values() if 'tw-code-toolbar' in e.classes))
                    self.assertEqual(tabs.value, 'code')
                    self.assertTrue(next(e for e in client.elements.values() if 'tw-code-assistant' in e.classes).visible)
                    self.assertIn('"draft": True', wb.step_editor.document()['step_content'])
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_opening_step_preserves_capabilities_and_timeout_until_edited(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('unchanged step')
            step = app.repositories.steps.save_step(task['task_id'], {
                'name': 'one capability', 'capabilities': ['fixture.read'], 'timeout_ms': 1500,
            })
            client = Client(page('/unchanged-step'))
            async def scenario():
                with client:
                    controller = DesktopController(app)
                    original_call = controller.call
                    async def call(operation, **params):
                        result = await original_call(operation, **params)
                        if operation == 'capabilities':
                            result['versions']['fixture'] = '1'
                            result['actions'].extend([
                                {'id': 'fixture.' + action, 'description': action, 'input_schema': {'type': 'object'}}
                                for action in ('read', 'write')
                            ])
                        return result
                    controller.call = call
                    wb = Workbench(controller)
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    tabs = next(e for e in client.elements.values() if 'tw-step-workspace-tabs' in e.classes)
                    self.assertEqual([e.props.get('label') for e in tabs.default_slot.children],
                                     ['基础配置', '步骤代码', '输入输出', '上下文', '调试'])
                    original_code = wb.edit_controls['code']
                    assistant = [e for e in client.elements.values() if 'tw-code-assistant' in e.classes]
                    self.assertEqual(len(assistant), 1, 'Code page needs its inline AI assistant')
                    recovery = [e for e in assistant[0].descendants() if getattr(e, 'text', '') == '查看上次 AI 结果']
                    self.assertEqual(len(recovery), 1, 'Recovery must remain reachable after the first request without repainting')
                    supplement = next(e for e in client.elements.values() if e.props.get('label') == '本轮编写要求')
                    supplement.set_value('保留查询逻辑')
                    tabs.set_value('code')
                    tabs.set_value('basic')
                    self.assertIs(wb.edit_controls['code'], original_code)
                    tabs.set_value('code')
                    await asyncio.sleep(0)
                    await wb.paint()
                    tabs = next(e for e in client.elements.values() if 'tw-step-workspace-tabs' in e.classes)
                    self.assertEqual(tabs.value, 'code')
                    supplement = next(e for e in client.elements.values() if e.props.get('label') == '本轮编写要求')
                    self.assertEqual(supplement.value, '保留查询逻辑')
                    doc = wb.step_editor.document()
                    self.assertEqual(doc['capabilities'], step['capabilities'])
                    self.assertEqual(doc['timeout_ms'], 1500)
                    self.assertFalse(wb._step_editor_is_dirty())
                    wb.edit_controls['name'].value = 'changed'
                    self.assertTrue(wb._step_editor_is_dirty())
                    wb.edit_controls['name'].value = step['name']
                    self.assertFalse(wb._step_editor_is_dirty())
                    wb.edit_controls['caps'].value = []
                    self.assertEqual(wb.step_editor.document()['capabilities'], [])
                    self.assertTrue(wb._step_editor_is_dirty())
                    wb.edit_controls['caps'].value = ['fixture']
                    self.assertFalse(wb._step_editor_is_dirty())
                    self.assertTrue(await wb.navigate('home'))
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_control_selection_edits_below_canvas_and_saves_existing_flow(self):
        from unittest.mock import patch
        from nicegui import ui
        original_button = ui.button
        def tracked_button(*args, **kwargs):
            button = original_button(*args, **kwargs)
            button.test_click = kwargs.get('on_click')
            return button
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        from taskweave.presentation.flow_editor import insert_control, find_node
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('flow editor')
            step = app.repositories.steps.save_step(task['task_id'], {'name': '查询'})
            baseline = app.dispatch('task.flow.describe', {'task_id': task['task_id']})
            flow, node_id = insert_control(baseline['flow'], 'foreach')
            app.dispatch('task.flow.save', {'task_id': task['task_id'], 'flow': flow,
                                          'expected_hash': baseline['definition_hash']})
            client = Client(page('/inline-control'))
            async def scenario():
                with client, patch('nicegui.ui.button', side_effect=tracked_button):
                    wb = Workbench(DesktopController(app))
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    branch = next(e for e in client.elements.values()
                                  if e.props.get('aria-label') == '配置列表遍历')
                    wb.edit_controls['name'].value = '尚未保存的步骤名称'
                    await branch.test_click()
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], '查询')
                    panel = next(e for e in client.elements.values() if 'tw-control-panel' in e.classes)
                    self.assertTrue(panel.visible)
                    step_panel = next(e for e in client.elements.values() if 'tw-editor-panel' in e.classes)
                    self.assertFalse(step_panel.visible)
                    limit = next(e for e in client.elements.values() if e.props.get('label') == '最多项数')
                    limit.value = 42
                    self.assertTrue(any(getattr(e, 'text', '') == '未保存修改' for e in panel.descendants()),
                                    'Control inputs must update their own saved-state indicator')
                    class StayDialog:
                        def __enter__(self): return self
                        def __exit__(self, *_args): return False
                        def __await__(self):
                            async def choice(): return 'stay'
                            return choice().__await__()
                    with patch('taskweave.desktop.components.step_editor.ui.dialog', return_value=StayDialog()):
                        self.assertFalse(await wb.step_editor.view['prepare_control_leave']())
                    self.assertEqual(limit.value, 42)
                    save = next(e for e in client.elements.values() if getattr(e, 'text', '') == '保存配置')
                    await save.test_click()
                    stored = app.dispatch('task.flow.get', {'task_id': task['task_id']})
                    node, _ = find_node(stored, node_id)
                    self.assertEqual(node['max_items'], 42)
                    self.assertFalse(any(getattr(e, 'text', '') == '未保存修改' for e in panel.descendants()))
                    back = next(e for e in client.elements.values() if getattr(e, 'text', '') == '返回步骤')
                    await back.test_click()
                    self.assertTrue(step_panel.visible)
                    self.assertFalse(panel.visible)
                    self.assertEqual(wb.edit_controls['name'].value, '尚未保存的步骤名称')
                    wb.edit_controls['name'].value = '查询'
                    self.assertTrue(await wb.navigate('home'))
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_multi_exit_branch_save_redraws_canvas_and_preserves_step_draft(self):
        from unittest.mock import patch
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        from taskweave.presentation.flow_editor import insert_control, find_node
        from taskweave.desktop.components.flow_branches import split_branches
        original_button = ui.button
        def tracked_button(*args, **kwargs):
            button = original_button(*args, **kwargs)
            button.test_click = kwargs.get('on_click')
            return button
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('multiple exits')
            step = app.repositories.steps.save_step(task['task_id'], {'name': '查询'})
            baseline = app.dispatch('task.flow.describe', {'task_id': task['task_id']})
            flow, node_id = insert_control(baseline['flow'], 'if')
            app.dispatch('task.flow.save', {'task_id': task['task_id'], 'flow': flow,
                                          'expected_hash': baseline['definition_hash']})
            client = Client(page('/multi-exit-control'))
            def button(text):
                return next(e for e in client.elements.values() if getattr(e, 'text', '') == text)
            async def scenario():
                with client, patch('nicegui.ui.button', side_effect=tracked_button):
                    wb = Workbench(DesktopController(app))
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    wb.edit_controls['name'].set_value('尚未保存的步骤名称')
                    configure = next(e for e in client.elements.values()
                                     if e.props.get('aria-label') == '配置条件分支')
                    await configure.test_click()
                    button('添加分支').test_click()
                    button('添加分支').test_click()
                    panel = next(e for e in client.elements.values() if 'tw-control-panel' in e.classes)
                    self.assertTrue(any(getattr(e, 'text', '') == '未保存修改' for e in panel.descendants()))
                    await button('保存配置').test_click()
                    stored = app.dispatch('task.flow.get', {'task_id': task['task_id']})
                    node, _ = find_node(stored, node_id)
                    cases, _ = split_branches(node)
                    self.assertEqual(len(cases), 3)
                    canvas = next(e for e in client.elements.values() if 'tw-flow-canvas' in e.classes)
                    self.assertTrue(any(getattr(e, 'text', '') == '分支 3' for e in canvas.descendants()))
                    selected = next(e for e in canvas.descendants()
                                    if e.props.get('aria-label') == '选择步骤：查询')
                    self.assertIs(wb.step_editor.view['selected_step_control'], selected)
                    self.assertFalse(selected.is_deleted)
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], '查询')
                    await button('返回步骤').test_click()
                    self.assertEqual(wb.edit_controls['name'].value, '尚未保存的步骤名称')
                    configure = next(e for e in client.elements.values()
                                     if e.props.get('aria-label') == '配置条件分支')
                    await configure.test_click()
                    cards = [e for e in client.elements.values() if 'tw-branch-case' in e.classes]
                    self.assertEqual(len(cards), 3)
                    self.assertFalse(any(getattr(e, 'text', '') == '未保存修改' for e in panel.descendants()))
                    field = next(e for e in cards[0].descendants()
                                 if e.props.get('label') == '固定值（文本或 JSON）')
                    field.set_value('2')
                    original_call = wb.controller.call
                    started, release = asyncio.Event(), asyncio.Event()
                    async def delayed_call(operation, **params):
                        if operation == 'task.flow.save':
                            started.set()
                            await release.wait()
                        return await original_call(operation, **params)
                    wb.controller.call = delayed_call
                    pending = asyncio.create_task(button('保存配置').test_click())
                    await started.wait()
                    field.set_value('3')
                    release.set()
                    await pending
                    self.assertEqual(field.value, '3')
                    self.assertTrue(any(getattr(e, 'text', '') == '未保存修改' for e in panel.descendants()),
                                    'An edit during save must remain marked unsaved')
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_arriving_result_metadata_is_saved_without_another_input_change(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('metadata')
            previous = app.repositories.steps.save_step(task['task_id'], {'name': 'source'})
            step = app.repositories.steps.save_step(task['task_id'], {
                'name': 'consumer',
                'bindings': {'payload': {'ref': {'source': 'step', 'step_id': previous['step_id'], 'output': 'data', 'pointer': '/payload'}}},
            })
            controller = DesktopController(app)
            controller.previous_result = AsyncMock(return_value={'payload': 'initial'})
            client = Client(page('/result-metadata'))
            async def scenario():
                with client:
                    wb = Workbench(controller)
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    row = wb.edit_controls['bindings'][0]
                    self.assertEqual(wb.step_editor.document()['input_schema']['properties']['payload']['type'], 'string')
                    controller.previous_result.return_value = {'payload': {'nested': 1}}
                    # A delayed metadata response must update the plain draft even
                    # when the user makes no further changes before saving.
                    await row[3]._change_handlers[-1](None)
                    saved = await wb.step_editor.save()
                    self.assertEqual(saved['input_schema']['properties']['payload']['type'], 'object')
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_reload_keeps_failed_debug_run_and_raw_inputs_without_starting_again(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        from taskweave.core.validation import TaskError

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('debug reload')
            step = app.repositories.steps.save_step(task['task_id'], {
                'name': 'failed debug',
                'input_schema': {'type': 'object', 'properties': {'details': {'type': 'object'}}},
                'step_content': 'async def run(ctx, inputs):\n    raise RuntimeError("temporary failure")\n',
            })
            # Seed two frozen run records: no worker is needed to verify that
            # rebuilding this tab must retain its explicitly selected record.
            trial = app.repositories.runs.create_run(task['task_id'], {}, app.registry.versions,
                                        trial_step_id=step['step_id'])
            later = app.repositories.runs.create_run(task['task_id'], {}, app.registry.versions,
                                        trial_step_id=step['step_id'])
            for row, timestamp in ((trial, '2026-09-30T00:00:00'), (later, '2026-09-30T00:00:01')):
                app.storage.execute('UPDATE task_runs SET status=?, started_at=? WHERE run_id=?',
                                 ('FAILED', timestamp, row['run_id']))
            controller, recovery = DesktopController(app), {}
            first, second = Client(page('/debug-reload-first')), Client(page('/debug-reload-second'))
            async def scenario():
                with first:
                    wb = Workbench(controller, reload_state=recovery)
                    wb.trials[step['step_id']] = trial['run_id']
                    await wb.restore_route('editor', task['task_id'], step['step_id'], True)
                    await wb.paint()
                    wb.step_editor.view['trial_form'].step_form.controls['details'][1].value = '{未完成'
                    wb.step_editor.view['trial_ai_supplement'].value = '保留中文修复说明，不能重复执行'
                    wb.debug_state.removed_feedback.add('trial_logs')
                    wb.capture_reload_state()
                first.delete()
                with second:
                    restored = Workbench(controller, reload_state=recovery)
                    await restored.restore_route('editor', task['task_id'], step['step_id'], True)
                    await restored.paint()
                    self.assertEqual(restored.trials.get(step['step_id']), trial['run_id'])
                    self.assertIn('trial_logs', restored.debug_state.removed_feedback)
                    self.assertEqual(restored.step_editor.view['trial_ai_supplement'].value,
                                     '保留中文修复说明，不能重复执行')
                    form = restored.step_editor.view['trial_form']
                    self.assertEqual(form.step_form.controls['details'][1].value, '{未完成')
                    with self.assertRaises(TaskError):
                        form.step_values()
                    # The run and its original attempt are unchanged by restore.
                    actual = await controller.call('run.get', run_id=trial['run_id'])
                    self.assertEqual(actual['status'], 'FAILED')
                    self.assertEqual(len(actual['attempts']), 0)
            try:
                asyncio.run(scenario())
            finally:
                for client in (first, second):
                    if client.id in Client.instances:
                        client.delete()

    def test_new_tab_recovery_uses_the_stored_mapping_and_detaches_a_copied_tab(self):
        from nicegui.observables import ObservableDict
        from taskweave.desktop.launcher import tab_reload_state
        original = ObservableDict()
        first = tab_reload_state(original)
        first['step'] = {'fields': {'name': 'first draft'}}
        self.assertEqual(original['workbench_reload']['step']['fields']['name'], 'first draft')
        # NiceGUI copies tab storage values when a document gets a new tab ID.
        copied = ObservableDict(original)
        second = tab_reload_state(copied)
        second['step']['fields']['name'] = 'second draft'
        self.assertEqual(original['workbench_reload']['step']['fields']['name'], 'first draft')
        self.assertEqual(copied['workbench_reload']['step']['fields']['name'], 'second draft')

    def test_reload_retains_incomplete_bindings_and_input_drafts_in_its_own_tab(self):
        from unittest.mock import patch
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        original_button = ui.button
        def tracked_button(*args, **kwargs):
            button = original_button(*args, **kwargs)
            button.test_click = kwargs.get('on_click')
            return button
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('incomplete reload')
            step = app.repositories.steps.save_step(task['task_id'], {'name': 'original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            controller, recovery = DesktopController(app), {}
            first = Client(page('/incomplete-first'))
            reloaded = Client(page('/incomplete-reloaded'))
            other = Client(page('/separate-tab'))
            async def scenario():
                with first, patch('nicegui.ui.button', side_effect=tracked_button):
                    wb = Workbench(controller, reload_state=recovery)
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    add = next(e for e in first.elements.values() if getattr(e, 'text', None) == '添加绑定')
                    await add.test_click()
                    wb.edit_controls['name'].value = 'draft in this tab'
                    row = wb.edit_controls['bindings'][0]
                    row[2].value = '{unfinished 中文'
                    wb.run_input_dialog.state.drafts[('run', 'request')] = {'step': {'json': '{unfinished'}}
                    wb.capture_reload_state()
                    first.delete()
                with reloaded:
                    wb = Workbench(controller, reload_state=recovery)
                    await wb.restore_route('editor', task['task_id'], step['step_id'])
                    await wb.paint()
                    row = wb.edit_controls['bindings'][0]
                    self.assertEqual(row[0].value, '')
                    self.assertEqual(row[2].value, '{unfinished 中文')
                    self.assertEqual(wb.run_input_dialog.state.drafts[('run', 'request')]['step']['json'], '{unfinished')
                with other:
                    wb = Workbench(controller, reload_state={})
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    self.assertEqual(wb.edit_controls['name'].value, 'original')
                    self.assertEqual(wb.edit_controls['bindings'], [])
                    self.assertEqual(wb.run_input_dialog.state.drafts, {})
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'original')
            try:
                asyncio.run(scenario())
            finally:
                if not first.is_deleted:
                    first.delete()
                reloaded.delete()
                other.delete()

    def test_disconnect_does_not_cache_clean_saved_or_discarded_steps(self):
        from unittest.mock import patch
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        class DiscardDialog:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def __await__(self):
                async def choice(): return 'discard'
                return choice().__await__()

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('clean reload')
            step = app.repositories.steps.save_step(task['task_id'], {'name': 'original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            client, recovery = Client(page('/clean-step-reload')), {}
            async def scenario():
                with client:
                    wb = Workbench(DesktopController(app), reload_state=recovery)
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    wb.capture_reload_state()
                    self.assertNotIn('step', recovery)
                    wb.edit_controls['name'].value = 'explicitly saved'
                    await wb.save_editor()
                    wb.capture_reload_state()
                    self.assertNotIn('step', recovery)
                    wb.edit_controls['name'].value = 'discarded'
                    wb.capture_reload_state()
                    self.assertIn('step', recovery)
                    with patch('taskweave.desktop.workbench.ui.dialog', return_value=DiscardDialog()):
                        await wb.navigate('home')
                    wb.capture_reload_state()
                    self.assertNotIn('step', recovery)
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'explicitly saved')
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_reload_restores_raw_step_draft_without_saving_or_relaxing_conflicts(self):
        from unittest.mock import patch
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        from taskweave.core.validation import TaskError

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('reload drafts')
            step = app.repositories.steps.save_step(task['task_id'], {'name': 'persisted',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            controller, recovery = DesktopController(app), {}
            first = Client(page('/raw-draft-first'))
            second = Client(page('/raw-draft-reload'))
            async def scenario():
                with first:
                    wb = Workbench(controller, reload_state=recovery)
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    wb.edit_controls['name'].value = '未保存中文标题'
                    wb.edit_controls['step_notes'].value = '长说明保留\n' * 20
                    schema = wb.edit_controls['schema']
                    schema.add('金额', {'type': 'number'})
                    schema.rows[0][2].value = '{invalid-json'
                    wb.capture_reload_state()
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'persisted')
                first.delete()
                # A concurrent saved version must not become the recovered
                # draft's new optimistic-lock baseline.
                app.repositories.steps.save_step(task['task_id'], {**step, 'name': 'other saved version'},
                                   step_id=step['step_id'], expected_hash=step['content_hash'])
                with second:
                    wb = Workbench(controller, reload_state=recovery)
                    await wb.restore_route('editor', task['task_id'], step['step_id'])
                    await wb.paint()
                    self.assertEqual(wb.edit_controls['name'].value, '未保存中文标题')
                    self.assertEqual(wb.edit_controls['step_notes'].value, '长说明保留\n' * 20)
                    self.assertEqual(wb.edit_controls['schema'].rows[0][2].value, '{invalid-json')
                    self.assertTrue(wb._step_editor_is_dirty())
                    self.assertEqual(wb.old_step['content_hash'], step['content_hash'])
                    with self.assertRaises(TaskError):
                        wb.document()
                    wb.edit_controls['schema'].rows[0][2].value = '12'
                    with self.assertRaises(TaskError) as conflict:
                        await wb.save_editor()
                    self.assertEqual(conflict.exception.code, 'EDIT_CONFLICT')
                    self.assertEqual(wb.edit_controls['name'].value, '未保存中文标题')
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'other saved version')
            try:
                asyncio.run(scenario())
            finally:
                if not first.is_deleted:
                    first.delete()
                second.delete()

    def test_step_editor_is_manual_and_builds_debug_only_on_open(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task("autosave")
            step = app.repositories.steps.save_step(task['task_id'], {
                'name': 'original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n',
            })
            client = Client(page('/ui2-autosave-success'))
            async def scenario():
                with client:
                    workbench = Workbench(DesktopController(app))
                    self.assertTrue(await workbench.navigate('editor', task_id=task['task_id'], step_id=step['step_id']))
                    workbench.edit_controls['name'].value = 'edited-name'
                    self.assertEqual(workbench._step_editor().timers, [])
                    self.assertIsNone(workbench._editor_view('trial_form'))
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'original')
                    elements = list(client.elements.values())
                    self.assertNotIn('确认验证并保存', [getattr(e, 'text', None) for e in elements])
                    self.assertIn('确认此版本', [getattr(e, 'text', None) for e in elements])
                    await workbench.save_editor()
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'edited-name')
                    self.assertFalse(workbench._step_editor_is_dirty())
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_debug_hosts_reopen_without_rebuilding_inputs_or_writing_draft(self):
        from unittest.mock import patch
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        original_button = ui.button
        def tracked_button(*args, **kwargs):
            button = original_button(*args, **kwargs)
            button.test_click = kwargs.get('on_click')
            return button
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('debug lazy')
            step = app.repositories.steps.save_step(task['task_id'], {'name': 'original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            from taskweave.presentation.flow_editor import insert_control
            original_flow = app.dispatch('task.flow.describe', {'task_id': task['task_id']})
            flow, _ = insert_control(original_flow['flow'], 'if')
            app.dispatch('task.flow.save', {'task_id': task['task_id'], 'flow': flow,
                                          'expected_hash': original_flow['definition_hash']})
            client = Client(page('/debug-lazy-sibling'))
            async def scenario():
                with client, patch('nicegui.ui.button', side_effect=tracked_button):
                    wb = Workbench(DesktopController(app))
                    await wb.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    debug = next(e for e in client.elements.values() if 'tw-debug-column' in e.classes)
                    config = next(e for e in client.elements.values() if 'tw-editor-panel' in e.classes)
                    code_workspace = next(e for e in client.elements.values() if 'tw-step-code' in e.classes)
                    self.assertIs(debug.parent_slot.parent, code_workspace)
                    self.assertFalse(debug.visible)
                    self.assertFalse(any(isinstance(e, original_button) and e.text == '调试' for e in client.elements.values()))
                    tabs = wb.step_editor.view['workspace_tabs']
                    self.assertEqual(sum(isinstance(e, ui.tab) and e.props.get('name') == 'debug' for e in tabs.descendants()), 1)
                    async def select_section(section):
                        from types import SimpleNamespace
                        await tabs._change_handlers[0](SimpleNamespace(value=section))
                        self.assertEqual(tabs.value, section)
                    wb.edit_controls['name'].value = 'unsaved draft'
                    await select_section('code')
                    await select_section('debug')
                    form = wb._editor_view('trial_form')
                    self.assertIsNotNone(form)
                    self.assertTrue(debug.visible)
                    toolbar = next((e for e in client.elements.values() if 'tw-debug-session-toolbar' in e.classes), None)
                    self.assertIsNotNone(toolbar, 'Debug actions need their own session toolbar')
                    self.assertIs(toolbar.parent_slot.parent, config)
                    self.assertIsNotNone(wb._editor_view('trial_ai_channel'), 'Repair channel belongs in the sidebar')
                    self.assertIsNotNone(wb._editor_view('trial_ai_history'))
                    self.assertIsNotNone(wb.step_debug_panel.repair_evidence_area)
                    supplement = wb._editor_view('trial_ai_supplement')
                    supplement.value = '保留当前输入与业务逻辑'
                    original_code = wb.edit_controls['code']
                    environment = wb._editor_view('trial_environment')
                    parent = environment.parent_slot.parent
                    while parent is not toolbar and parent.parent_slot:
                        parent = parent.parent_slot.parent
                    self.assertIs(parent, toolbar)
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'original')
                    await select_section('code')
                    self.assertFalse(debug.visible)
                    self.assertFalse(toolbar.visible)
                    await select_section('debug')
                    self.assertIs(wb._editor_view('trial_form'), form)
                    self.assertIs(wb.edit_controls['code'], original_code)
                    self.assertEqual(wb._editor_view('trial_ai_supplement').value, '保留当前输入与业务逻辑')
                    configure = next(e for e in client.elements.values() if e.props.get('aria-label') == '配置条件分支')
                    await configure.test_click()
                    self.assertFalse(toolbar.visible)
                    self.assertFalse(debug.visible)
                    return_step = next(e for e in client.elements.values() if getattr(e, 'text', '') == '返回步骤')
                    await return_step.test_click()
                    self.assertTrue(toolbar.visible)
                    self.assertIs(wb._editor_view('trial_form'), form)
                    self.assertEqual(wb.edit_controls['name'].value, 'unsaved draft')
                    self.assertEqual((await wb.step_for_confirmation())['name'], 'unsaved draft')
                    persisted = app.repositories.steps.step(step['step_id'])
                    self.assertEqual(persisted['name'], 'unsaved draft')
                    self.assertEqual(persisted['validation_state'], 'DRAFT')
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_slow_debug_build_preserves_latest_tab_and_has_one_host(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        for entry in ('tab', 'open_debug'):
            for latest in ('code', 'basic', 'debug'):
                with self.subTest(entry=entry, latest=latest), tempfile.TemporaryDirectory() as home, Application(home) as app:
                    task = app.repositories.tasks.create_task('Slow debug')['task_id']
                    step = app.repositories.steps.save_step(task, {'name': 'Original',
                        'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
                    client = Client(page('/slow-debug-' + entry + '-' + latest))
                    async def scenario():
                        with client:
                            controller = DesktopController(app)
                            wb = Workbench(controller)
                            await wb.navigate('editor', task_id=task, step_id=step['step_id'])
                            tabs = wb.step_editor.view['workspace_tabs']
                            code = wb.edit_controls['code']
                            wb.edit_controls['name'].value = 'Unsaved draft'
                            held, release = asyncio.Event(), asyncio.Event()
                            call = controller.call
                            async def delayed(operation, **params):
                                if operation == 'environment.list':
                                    held.set()
                                    await release.wait()
                                return await call(operation, **params)
                            async def select(section):
                                with client:
                                    await tabs._change_handlers[0](SimpleNamespace(value=section))
                            async def open_debug():
                                with client:
                                    await wb.step_editor.view['open_debug']()
                            with patch.object(controller, 'call', side_effect=delayed):
                                pending = [asyncio.create_task(select('debug') if entry == 'tab' else open_debug())]
                                try:
                                    await asyncio.wait_for(held.wait(), 3)
                                    await select('code' if latest == 'debug' else latest)
                                    if latest == 'debug':
                                        pending.append(asyncio.create_task(select('debug')))
                                        await asyncio.sleep(0)
                                finally:
                                    release.set()
                                    results = await asyncio.gather(*pending, return_exceptions=True)
                            self.assertEqual([value for value in results if isinstance(value, BaseException)], [])
                            self.assertEqual(wb.step_editor.active_section, (task, step['step_id'], latest))
                            self.assertEqual(tabs.value, latest)
                            self.assertIs(wb.edit_controls['code'], code)
                            self.assertEqual(wb.edit_controls['name'].value, 'Unsaved draft')
                            self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'Original')
                            for css in ('tw-debug-drawer', 'tw-debug-runbar', 'tw-debug-inputs', 'tw-debug-log-panel'):
                                self.assertEqual(sum(css in e.classes for e in client.elements.values()), 1, css)
                            for css in ('tw-debug-column', 'tw-debug-session-toolbar', 'tw-step-debug-logs'):
                                self.assertEqual(next(e for e in client.elements.values() if css in e.classes).visible,
                                                 latest == 'debug', css)
                            form = wb.step_editor.view['trial_form']
                            await select('debug')
                            self.assertIs(wb.step_editor.view['trial_form'], form)
                            self.assertEqual(app.repositories.runs.list_runs(), [])
                    try:
                        asyncio.run(scenario())
                    finally:
                        client.delete()

    def test_late_debug_build_cannot_change_another_step_or_task(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        for different_task in (False, True):
            with self.subTest(different_task=different_task), tempfile.TemporaryDirectory() as home, Application(home) as app:
                first_task = app.repositories.tasks.create_task('First task')['task_id']
                second_task = app.repositories.tasks.create_task('Second task')['task_id'] if different_task else first_task
                first = app.repositories.steps.save_step(first_task, {'name': 'First'})
                second = app.repositories.steps.save_step(second_task, {'name': 'Second'})
                client = Client(page('/late-debug-' + str(different_task)))
                async def scenario():
                    with client:
                        controller = DesktopController(app)
                        wb = Workbench(controller)
                        await wb.navigate('editor', task_id=first_task, step_id=first['step_id'])
                        tabs = wb.step_editor.view['workspace_tabs']
                        held, release = asyncio.Event(), asyncio.Event()
                        call = controller.call
                        async def delayed(operation, **params):
                            if operation == 'environment.list' and wb.step_id == first['step_id']:
                                result = await call(operation, **params)
                                held.set()
                                await release.wait()
                                return result
                            return await call(operation, **params)
                        async def select_old_debug():
                            with client:
                                await tabs._change_handlers[0](SimpleNamespace(value='debug'))
                        with patch.object(controller, 'call', side_effect=delayed):
                            pending = [asyncio.create_task(select_old_debug())]
                            try:
                                await asyncio.wait_for(held.wait(), 3)
                                pending.append(asyncio.create_task(select_old_debug()))
                                await asyncio.sleep(0)
                                selected_environment = app.environments.save('New environment', {})['environment_id']
                                await wb.navigate('editor', task_id=second_task, step_id=second['step_id'])
                                wb.environment_id = selected_environment
                                await wb.step_editor.view['open_debug']()
                                current_tabs = wb.step_editor.view['workspace_tabs']
                                await current_tabs._change_handlers[0](SimpleNamespace(value='code'))
                                form = wb.step_editor.view['trial_form']
                                code = wb.edit_controls['code']
                                environment = wb.step_editor.view['trial_environment']
                            finally:
                                release.set()
                                results = await asyncio.gather(*pending, return_exceptions=True)
                        self.assertEqual([value for value in results if isinstance(value, BaseException)], [])
                        self.assertEqual(wb.step_editor.active_section, (second_task, second['step_id'], 'code'))
                        self.assertEqual(current_tabs.value, 'code')
                        self.assertIs(wb.step_editor.view['trial_form'], form)
                        self.assertIs(wb.step_editor.view['trial_environment'], environment)
                        self.assertEqual(environment.value, selected_environment)
                        self.assertEqual(wb.environment_id, selected_environment)
                        self.assertIs(wb.edit_controls['code'], code)
                        self.assertFalse(code.is_deleted)
                        self.assertEqual(sum('tw-debug-drawer' in e.classes for e in client.elements.values()), 1)
                        self.assertFalse(next(e for e in client.elements.values() if 'tw-debug-column' in e.classes).visible)
                try:
                    asyncio.run(scenario())
                finally:
                    client.delete()

    def test_debug_build_failure_propagates_and_can_retry(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.core.validation import TaskError
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('Retry debug build')['task_id']
            step = app.repositories.steps.save_step(task, {'name': 'Original'})
            client = Client(page('/retry-debug-build'))
            async def scenario():
                with client:
                    controller = DesktopController(app)
                    wb = Workbench(controller)
                    await wb.navigate('editor', task_id=task, step_id=step['step_id'])
                    tabs = wb.step_editor.view['workspace_tabs']
                    code = wb.edit_controls['code']
                    wb.edit_controls['name'].value = 'Unsaved draft'
                    call = controller.call
                    failed = False
                    async def fail_once(operation, **params):
                        nonlocal failed
                        if operation == 'environment.list' and not failed:
                            failed = True
                            raise TaskError('ENVIRONMENT_UNAVAILABLE')
                        return await call(operation, **params)
                    with patch.object(controller, 'call', side_effect=fail_once):
                        with self.assertRaises(TaskError) as error:
                            await tabs._change_handlers[0](SimpleNamespace(value='debug'))
                        self.assertEqual(error.exception.code, 'ENVIRONMENT_UNAVAILABLE')
                        await tabs._change_handlers[0](SimpleNamespace(value='debug'))
                    self.assertEqual(wb.step_editor.active_section, (task, step['step_id'], 'debug'))
                    self.assertEqual(sum('tw-debug-drawer' in e.classes for e in client.elements.values()), 1)
                    self.assertIsNotNone(wb.step_editor.view['trial_form'])
                    self.assertIs(wb.edit_controls['code'], code)
                    self.assertEqual(wb.edit_controls['name'].value, 'Unsaved draft')
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'Original')
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_restored_debug_tab_survives_scheduled_programmatic_tab_event(self):
        from unittest.mock import patch
        from nicegui import core
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('Restore debug')['task_id']
            step = app.repositories.steps.save_step(task, {'name': 'Original'})
            client = Client(page('/restore-debug-scheduled-event'))
            async def scenario():
                with client, patch.object(core, 'loop', asyncio.get_running_loop()):
                    controller = DesktopController(app)
                    wb = Workbench(controller)
                    wb.step_editor.active_section = (task, step['step_id'], 'debug')
                    call = controller.call
                    held, release = asyncio.Event(), asyncio.Event()
                    async def delayed(operation, **params):
                        if operation == 'environment.list':
                            held.set()
                            await release.wait()
                        return await call(operation, **params)
                    async def navigate():
                        with client:
                            await wb.navigate('editor', task_id=task, step_id=step['step_id'])
                    with patch.object(controller, 'call', side_effect=delayed):
                        opening = asyncio.create_task(navigate())
                        try:
                            await asyncio.wait_for(held.wait(), 3)
                            await asyncio.sleep(0)
                        finally:
                            release.set()
                            await opening
                    await asyncio.sleep(0)
                    self.assertEqual(wb.step_editor.active_section, (task, step['step_id'], 'debug'))
                    self.assertEqual(wb.step_editor.view['workspace_tabs'].value, 'debug')
                    self.assertTrue(next(e for e in client.elements.values() if 'tw-debug-column' in e.classes).visible)
                    self.assertEqual(sum('tw-debug-drawer' in e.classes for e in client.elements.values()), 1)
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_debug_binding_refresh_failure_retries_without_duplicate_pollers(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.core.validation import TaskError
        from taskweave.desktop.controller import DesktopController
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('Retry debug bindings')['task_id']
            step = app.repositories.steps.save_step(task, {'name': 'Original',
                'input_schema': {'type': 'object', 'properties': {'key': {'type': 'string'}}},
                'bindings': {'key': {'ref': {'source': 'environment', 'pointer': '/key'}}}})
            client = Client(page('/retry-debug-bindings'))
            async def scenario():
                with client:
                    controller = DesktopController(app)
                    wb = Workbench(controller)
                    await wb.navigate('editor', task_id=task, step_id=step['step_id'])
                    tabs = wb.step_editor.view['workspace_tabs']
                    call = controller.call
                    failed = False
                    async def fail_once(operation, **params):
                        nonlocal failed
                        if operation == 'environment.list' and wb.step_debug_panel.logs_area is not None and not failed:
                            failed = True
                            raise TaskError('ENVIRONMENT_UNAVAILABLE')
                        return await call(operation, **params)
                    with patch.object(controller, 'call', side_effect=fail_once):
                        with self.assertRaises(TaskError) as error:
                            await tabs._change_handlers[0](SimpleNamespace(value='debug'))
                        self.assertEqual(error.exception.code, 'ENVIRONMENT_UNAVAILABLE')
                        form = wb.step_editor.view['trial_form']
                        await tabs._change_handlers[0](SimpleNamespace(value='debug'))
                    self.assertEqual(wb.step_editor.timers, [])
                    self.assertIs(wb.step_editor.view['trial_form'], form)
                    self.assertEqual(sum('tw-debug-drawer' in e.classes for e in client.elements.values()), 1)
                    self.assertEqual(wb.step_editor.active_section, (task, step['step_id'], 'debug'))
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_step_editor_manual_save_failure_keeps_dirty_draft(self):
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.core.validation import TaskError
        from taskweave.desktop.controller import DesktopController

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task("autosave failure")
            step = app.repositories.steps.save_step(task['task_id'], {
                'name': 'original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n',
            })
            client = Client(page('/ui2-autosave-failure'))
            async def scenario():
                with client:
                    workbench = Workbench(DesktopController(app))
                    await workbench.navigate('editor', task_id=task['task_id'], step_id=step['step_id'])
                    workbench.edit_controls['name'].value = 'draft-after-failure'
                    workbench.controller.save_draft = AsyncMock(side_effect=TaskError('EDIT_CONFLICT'))
                    with self.assertRaises(TaskError):
                        await workbench.save_editor()
                    self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], 'original')
                    self.assertEqual(workbench.edit_controls['name'].value, 'draft-after-failure')
                    self.assertTrue(workbench._step_editor_is_dirty())
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_late_manual_save_response_cannot_mutate_next_editor(self):
        from types import SimpleNamespace
        from nicegui.client import Client
        from nicegui.page import page
        from taskweave.application.service import Application
        from taskweave.desktop.controller import DesktopController

        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task("late autosave")
            first = app.repositories.steps.save_step(task['task_id'], {
                'name': 'first', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n',
            })
            second = app.repositories.steps.save_step(task['task_id'], {
                'name': 'second', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n',
            })
            client = Client(page('/ui2-autosave-late'))
            async def scenario():
                with client:
                    workbench = Workbench(DesktopController(app))
                    await workbench.navigate('editor', task_id=task['task_id'], step_id=first['step_id'])
                    entered, release = asyncio.Event(), asyncio.Event()
                    original_save = workbench.controller.save_draft
                    async def delayed_save(*args):
                        entered.set()
                        await release.wait()
                        return await original_save(*args)
                    workbench.controller.save_draft = delayed_save
                    workbench.edit_controls['name'].value = 'first autosaved'
                    pending = asyncio.create_task(workbench.save_editor())
                    await entered.wait()
                    new_state_control = SimpleNamespace(text='second saved', is_deleted=False)
                    workbench.step_state.step_id = second['step_id']
                    workbench.step_state.old_step = second
                    workbench.step_state.generation += 1
                    workbench._step_editor().view['save_state'] = new_state_control
                    release.set()
                    await pending
                    self.assertEqual(app.repositories.steps.step(first['step_id'])['name'], 'first autosaved')
                    self.assertEqual(app.repositories.steps.step(second['step_id'])['name'], 'second')
                    self.assertEqual(workbench.step_state.old_step['step_id'], second['step_id'])
                    self.assertEqual(new_state_control.text, 'second saved')
            try:
                asyncio.run(scenario())
            finally:
                client.delete()

    def test_late_step_context_list_cannot_publish_into_next_editor(self):
        from nicegui.client import Client
        from nicegui.page import page
        client = Client(page('/late-step-context-list'))
        async def scenario():
            from dataclasses import MISSING, fields
            from types import SimpleNamespace
            from taskweave.desktop.components.step_editor import StepEditor, StepEditorRenderContext

            entered, release = asyncio.Event(), asyncio.Event()
            identity = {"page_generation": 1}
            state = StepEditorState(task_id="task-a", step_id="step-a", generation=1)
            context_state = SimpleNamespace(entries=["old-a"], ai_contexts=["old-ai-a"])
            async def call(operation, **kwargs):
                if operation == "step.list":
                    return [{"step_id": "step-a", "name": "A", "position": 0}]
                if operation == "context.list":
                    entered.set()
                    await release.wait()
                    return ["late-a"]
                raise AssertionError(operation)

            required = {
                item.name: None for item in fields(StepEditorRenderContext)
                if item.default is MISSING and item.default_factory is MISSING
            }
            required.update(
                state=state,
                context_state=context_state,
                controller=SimpleNamespace(call=call),
                page_getter=lambda: "editor",
                page_generation_getter=lambda: identity["page_generation"],
            )
            context = StepEditorRenderContext(**required)
            editor = StepEditor(context.controller, state, lambda: identity["page_generation"])
            async def render_with_client():
                with client:
                    await editor.render(context)
            rendering = asyncio.create_task(render_with_client())
            entering = asyncio.create_task(entered.wait())
            try:
                done, _ = await asyncio.wait({rendering, entering}, timeout=3,
                                            return_when=asyncio.FIRST_COMPLETED)
                if rendering in done:
                    await rendering
                self.assertTrue(entered.is_set(), 'Editor did not reach the context lookup within 3 seconds')
                state.task_id, state.step_id = "task-b", "step-b"
                state.generation += 1
                identity["page_generation"] += 1
                context_state.entries = ["current-b"]
                context_state.ai_contexts = ["current-ai-b"]
                release.set()
                await asyncio.wait_for(rendering, 3)
            finally:
                release.set()
                for pending in (rendering, entering):
                    if not pending.done():
                        pending.cancel()
                await asyncio.gather(rendering, entering, return_exceptions=True)

            self.assertEqual(context_state.entries, ["current-b"])
            self.assertEqual(context_state.ai_contexts, ["current-ai-b"])

        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_step_editor_owns_pending_state_refresh_and_input_apply(self):
        async def scenario():
            from types import SimpleNamespace
            from taskweave.desktop.components.step_editor import StepEditor

            identity = ["task", "step", 3, 4]
            saved = {"step_id": "step", "input_schema": {}}
            calls = []
            class Control:
                is_deleted = False
                def __init__(self): self.text = "已保存"
                def props(self, *args, **kwargs): calls.append(("props", args, kwargs))
                def style(self, value): calls.append(("style", value))
            class Area:
                is_deleted = False
                def clear(self): calls.append(("clear",))
                def __enter__(self): return self
                def __exit__(self, *_): pass
            class Form:
                def task_edits(self): return {"a": "draft"}
                def step_edits(self): return {"b": 2}
                async def refresh(self, step, environment, task_edits, step_edits):
                    calls.append(("refresh", step, environment, task_edits, step_edits))
                def apply_task_values(self, values): calls.append(("task_values", values))
                def apply_step_values(self, values): calls.append(("step_values", values))
            state = StepEditorState(task_id="task", step_id="step", old_step={"step_id":"step"}, generation=3)
            controller = SimpleNamespace(call=AsyncMock(return_value={"step_id":"step", "name":"Step"}))
            editor = StepEditor(controller, state, lambda: identity[3])
            form = Form()
            editor.view.update(
                save_state=Control(), selected_step_control=Control(),
                trial_variables_area=Area(), trial_form=form,
                trial_environment=SimpleNamespace(value="uat"),
            )

            result = await editor.mark_step_pending()
            self.assertEqual(result["step_id"], "step")
            self.assertEqual(state.old_step["name"], "Step")
            self.assertEqual(calls[-2][0], "props")

            await editor.refresh_trial_inputs(saved)
            self.assertEqual(calls[-1], ("refresh", saved, "uat", {"a":"draft"}, {"b":2}))
            self.assertTrue(editor.apply_trial_values({"scope":"task"}, {"x":1}, editor.identity()))
            self.assertEqual(calls[-1], ("task_values", {"x":1}))

        asyncio.run(scenario())

    def test_step_editor_pending_read_ignores_stale_editor_identity(self):
        async def scenario():
            from types import SimpleNamespace
            from taskweave.desktop.components.step_editor import StepEditor
            entered, release = asyncio.Event(), asyncio.Event()
            identity = ["task-a", "step-a", 1, 2]
            async def get_step(*_args, **_kwargs):
                entered.set()
                await release.wait()
                return {"step_id":"step-a", "name":"A"}
            state = StepEditorState(task_id="task-a", step_id="step-a", old_step={"step_id":"step-a"}, generation=1)
            editor = StepEditor(SimpleNamespace(call=get_step), state, lambda: identity[3])
            from unittest.mock import MagicMock
            original = dict(state.old_step)
            editor.view.update(save_state=SimpleNamespace(is_deleted=False, text="已保存"), selected_step_control=SimpleNamespace(is_deleted=False, props=MagicMock(), style=MagicMock()))
            pending = asyncio.create_task(editor.mark_step_pending())
            await entered.wait()
            identity[:] = ["task-b", "step-b", 2, 3]
            state.task_id, state.step_id, state.generation = "task-b", "step-b", 2
            release.set()
            await pending
            self.assertEqual(state.old_step, original)
            self.assertEqual(editor.view["save_state"].text, "已保存")
        asyncio.run(scenario())

    def test_trial_input_rebuild_clears_container_before_factory_renders(self):
        async def scenario():
            from types import SimpleNamespace
            from taskweave.desktop.components.step_editor import StepEditor
            events = []
            class Area:
                is_deleted = False
                active = False
                def clear(self): events.append("clear")
                def __enter__(self):
                    self.active = True
                    events.append("enter")
                    return self
                def __exit__(self, *_): self.active = False
            area = Area()
            state = StepEditorState(task_id="task", step_id="step", generation=2)
            async def factory(step, environment, values=None):
                events.append(("factory", area.active))
                return object()
            editor = StepEditor(SimpleNamespace(), state, lambda: 4, trial_variables=factory)
            editor.view.update(
                trial_variables_area=area, trial_form=None,
                trial_environment=SimpleNamespace(value="uat"),
            )
            await editor.refresh_trial_inputs({"step_id":"step"}, preserve_values=False)
            self.assertEqual(events, ["clear", "enter", ("factory", True)])
            self.assertIsNotNone(editor.view["trial_form"])
        asyncio.run(scenario())

    def test_queued_save_rechecks_identity_after_acquiring_the_serial_lock(self):
        async def scenario():
            from taskweave.core.validation import TaskError

            state = StepEditorState(task_id="task-a", step_id="step-a", old_step={"step_id": "step-a"})
            workbench = object.__new__(Workbench)
            workbench.step_state = state
            workbench.page_generation = 1
            workbench.controller = AsyncMock()
            workbench.document = lambda: {"name": "draft A"}
            await state.save_lock.acquire()
            queued = asyncio.create_task(workbench.save_editor())
            await asyncio.sleep(0)
            state.task_id, state.step_id = "task-b", "step-b"
            state.old_step = {"step_id": "step-b"}
            state.generation += 1
            workbench.page_generation += 1
            state.save_lock.release()

            with self.assertRaises(TaskError) as raised:
                await queued
            self.assertEqual(raised.exception.code, "EDITOR_CHANGED")
            workbench.controller.save_draft.assert_not_awaited()
            self.assertEqual(state.old_step, {"step_id": "step-b"})

        asyncio.run(scenario())

    def test_queued_save_uses_latest_old_step_and_keeps_triggered_document_snapshot(self):
        async def scenario():
            from taskweave.desktop.components.step_editor import StepEditor

            entered, release = asyncio.Event(), asyncio.Event()
            calls = []
            async def save_draft(task_id, document, old_step):
                calls.append((document, old_step))
                if len(calls) == 1:
                    entered.set()
                    await release.wait()
                    return {"step_id": "step-a", "content_hash": "h1"}
                return {"step_id": "step-a", "content_hash": "h2"}

            state = StepEditorState(task_id="task-a", step_id="step-a", old_step={"step_id": "step-a", "content_hash": "h0"})
            editor = StepEditor(SimpleNamespace(save_draft=save_draft), state, lambda: 1)
            first = asyncio.create_task(editor.save({"draft": "first"}))
            await entered.wait()
            second = asyncio.create_task(editor.save({"draft": "second"}))
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, second)

            self.assertEqual([item[1]["content_hash"] for item in calls], ["h0", "h1"])
            self.assertEqual([item[0] for item in calls], [{"draft": "first"}, {"draft": "second"}])
            self.assertEqual(state.old_step["content_hash"], "h2")

        from types import SimpleNamespace
        from unittest.mock import MagicMock
        asyncio.run(scenario())

    def test_non_endable_debug_run_disables_stale_end_action(self):
        async def scenario():
            from unittest.mock import MagicMock

            workbench = object.__new__(Workbench)
            workbench.page = "editor"
            workbench.page_generation = 2
            workbench.step_state = StepEditorState(task_id="task", step_id="step", old_step={"step_id": "step"})
            workbench.trials = {"step": "run"}
            panel = MagicMock()
            panel.end = AsyncMock()
            panel.refresh_trial = AsyncMock()
            workbench.step_debug_panel = panel
            workbench.controller = SimpleNamespace(call=AsyncMock(return_value={"can_end": False, "status": "SUCCEEDED", "request_json": "{}"}))
            workbench.confirm_end = AsyncMock()

            await workbench.end_trial()

            panel.end.assert_awaited_once_with(workbench.confirm_end, panel.refresh_trial)
            workbench.confirm_end.assert_not_awaited()

        from types import SimpleNamespace
        from unittest.mock import MagicMock
        asyncio.run(scenario())

    def test_late_debug_end_lookup_does_not_change_next_editor_button(self):
        async def scenario():
            from unittest.mock import MagicMock
            from taskweave.desktop.components.step_debug import StepDebugPanel

            entered, release = asyncio.Event(), asyncio.Event()
            async def get_run(*args, **kwargs):
                entered.set()
                await release.wait()
                return {"can_end": True}

            identity = ["task", "step-a", 8, 4]
            end_button = MagicMock(is_deleted=False)
            callbacks = {}
            def button(title, callback, **kwargs):
                callbacks[title] = kwargs
                return end_button if title == "结束调试" else MagicMock(is_deleted=False)
            panel = StepDebugPanel(button, SimpleNamespace(call=AsyncMock(side_effect=get_run)), lambda: tuple(identity), lambda step: "run-a", lambda: None)
            panel.render_actions(MagicMock(), AsyncMock(), AsyncMock(), AsyncMock())

            pending = asyncio.create_task(callbacks["结束调试"]["on_settled"]())
            await entered.wait()
            identity[:] = ["task", "step-b", 9, 5]
            release.set()
            await pending
            end_button.set_enabled.assert_not_called()

        from types import SimpleNamespace
        from unittest.mock import MagicMock
        asyncio.run(scenario())

    def test_late_save_persists_original_step_without_mutating_new_editor(self):
        async def scenario():
            entered = asyncio.Event()
            release = asyncio.Event()
            controller = AsyncMock()

            async def save(task_id, document, old_step):
                entered.set()
                await release.wait()
                return {"task_id": task_id, "step_id": old_step["step_id"], "document": document}

            controller.save_draft.side_effect = save
            workbench = object.__new__(Workbench)
            workbench.step_state = StepEditorState(
                task_id="task-a", step_id="step-a", old_step={"step_id": "step-a"},
            )
            workbench.controller = controller
            workbench.document = lambda: {"name": "A draft"}

            pending = asyncio.create_task(workbench.save_editor())
            await entered.wait()
            workbench.step_state.task_id = "task-b"
            workbench.step_state.step_id = "step-b"
            workbench.step_state.old_step = {"step_id": "step-b"}
            workbench.step_state.generation += 1
            release.set()
            saved = await pending

            controller.save_draft.assert_awaited_once_with("task-a", {"name": "A draft"}, {"step_id": "step-a"})
            self.assertEqual(saved["step_id"], "step-a")
            self.assertEqual(workbench.old_step, {"step_id": "step-b"})
            self.assertEqual(workbench.step_id, "step-b")

        asyncio.run(scenario())


    def test_debug_panel_owns_end_run_state_transition(self):
        async def scenario():
            from types import SimpleNamespace
            from taskweave.desktop.components.step_debug import StepDebugPanel
            from unittest.mock import MagicMock

            identity = ("task", "step", 1, 2)
            controller = SimpleNamespace(call=AsyncMock(return_value={"can_end": False, "status": "SUCCEEDED", "request_json": "{}"}))
            panel = StepDebugPanel(MagicMock(), controller, lambda: identity, lambda step: "run", lambda: None)
            panel.actions = {"end": MagicMock(is_deleted=False)}
            confirm = AsyncMock()
            refresh = AsyncMock()
            await panel.end(confirm, refresh)
            confirm.assert_not_awaited()
            refresh.assert_not_awaited()
            panel.actions["end"].set_enabled.assert_called_once_with(False)

        asyncio.run(scenario())

    def test_step_editor_disposes_owned_refresh_timers_on_navigation(self):
        from taskweave.desktop.components.step_editor import StepEditor
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        state = StepEditorState(task_id="task", step_id="step")
        editor = StepEditor(SimpleNamespace(), state, lambda: 1)
        timer = SimpleNamespace(is_deleted=False, delete=MagicMock())
        editor.own_timer(timer)
        editor.dispose()
        editor.dispose()

        timer.delete.assert_called_once_with()
        self.assertEqual(editor.timers, [])


if __name__ == "__main__":
    unittest.main()


class RouteRestoreTests(unittest.TestCase):
    def test_restore_editor_checks_identity_and_remembers_debug(self):
        async def scenario():
            from unittest.mock import AsyncMock, MagicMock, patch
            from types import SimpleNamespace
            controller = SimpleNamespace(call=AsyncMock(side_effect=[{"task_id": "t"}, {"task_id": "t", "step_id": "s"}]), plugin_contributions=MagicMock(return_value=[]), reset_debug_conversation=MagicMock())
            writer = MagicMock()
            with patch("taskweave.desktop.workbench.ui", MagicMock()):
                workbench = Workbench(controller, route_writer=writer)
            await workbench.restore_route("editor", "t", "s", True)
            self.assertEqual((workbench.page, workbench.task_id, workbench.step_id), ("editor", "t", "s"))
            self.assertTrue(workbench._open_debug_on_navigation)
            workbench.debug_visibility_changed(True)
            self.assertEqual(writer.call_args.args[0]["debug"], "true")
        asyncio.run(scenario())
