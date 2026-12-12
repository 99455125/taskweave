"""Real NiceGUI acceptance controls bind the displayed report fingerprint."""
import asyncio
from copy import deepcopy
from unittest.mock import patch
from nicegui import ui
from nicegui.client import Client
from nicegui.page import page
from tests._core_fixture import CoreFixture
from taskweave.desktop.controller import DesktopController


class AgentReviewUITests(CoreFixture):
    def test_refresh_preserves_note_actions_pagination_and_expansion_while_updating_evidence(self):
        from taskweave.desktop.components.agent_review import ReviewDialog
        task = self.task()
        step = self.step(task)
        self.app.steps.confirm_manual(step['step_id'], step['content_hash'])
        run = self.app.create_run(task)
        client = Client(page('/review-refresh-draft'))
        async def scenario():
            with client:
                controller = DesktopController(self.app)
                report = await controller.review_report('run', run['run_id'])
                report['run_status'] = 'SUCCEEDED'
                report['checks'] = [{'id': 'business-evidence', 'status': 'PASS', 'label': '业务证据', 'op': 'exists', 'actual': '原证据', 'evidence': []}]
                report['path'] = [dict(step_id=step['step_id'], name=f'步骤 {i}', attempt_id=str(i),
                    execution_path=f'root/{i}', status='SUCCEEDED', valid=True) for i in range(45)]
                report['flow'] = [dict(node_id=f'loop-{i}', execution_path=f'root/{i}', kind='foreach', status='SUCCEEDED') for i in range(45)]
                updated = deepcopy(report)
                updated['checks'][0]['actual'] = '更新证据'
                updated['path'][20]['name'] = '已更新步骤 20'
                updated['flow'][20]['status'] = 'FAILED'
                reduced = deepcopy(updated)
                reduced['path'] = reduced['path'][:3]
                reduced['flow'] = reduced['flow'][:2]
                with patch.object(controller, 'review_report', side_effect=[report, updated, reduced]):
                    view = ReviewDialog(controller, lambda label, callback, **kw: ui.button(label, on_click=callback))
                    await view.open('run', run['run_id'])
                    note = view.note
                    note.value = '人工核对尚未提交的说明'
                    actions = [e for e in view.dialog.descendants() if isinstance(e, ui.button) and e.text in ('刷新证据', '验收通过', '验收未通过', '关闭')]
                    view.render_path(20)
                    view.render_flows(20)
                    for expansion in [e for e in view.body.descendants() if isinstance(e, ui.expansion)]:
                        expansion.value = True
                    await view.refresh()
                    self.assertIs(view.note, note)
                    self.assertEqual(view.note.value, '人工核对尚未提交的说明')
                    self.assertTrue(all(not button.is_deleted for button in actions))
                    self.assertTrue(any(getattr(e, 'text', '') == '21–40 / 45' for e in view.path_area.descendants()))
                    self.assertTrue(any(getattr(e, 'text', '') == '已更新步骤 20' for e in view.path_area.descendants()))
                    self.assertTrue(any(getattr(e, 'text', '') == '实际："更新证据"' for e in view.body.descendants()))
                    self.assertTrue(all(e.value for e in view.body.descendants() if isinstance(e, ui.expansion)))
                    self.assertTrue(any('失败' in e.text for e in view.flow_area.descendants() if isinstance(e, ui.expansion)))
                    await view.refresh()
                    self.assertTrue(any(getattr(e, 'text', '') == '1–3 / 3' for e in view.path_area.descendants()))
                    self.assertTrue(any(getattr(e, 'text', '') == '1–2 / 2' for e in view.flow_area.descendants()))
                    self.assertEqual(view.note.value, '人工核对尚未提交的说明')
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_late_evidence_reads_do_not_open_results_after_review_switch_or_close(self):
        from taskweave.desktop.components.agent_review import ReviewDialog
        task = self.task()
        step = self.step(task)
        self.confirm(step)
        run = self.run_task(task)
        other = self.app.create_run(task)
        attempt = run['attempts'][0]
        for boundary in ('run.get', 'result.read'):
            for action in ('switch', 'close'):
                with self.subTest(boundary=boundary, action=action):
                    client = Client(page(f'/review-evidence-{boundary}-{action}'))
                    async def scenario():
                        with client:
                            controller = DesktopController(self.app)
                            view = ReviewDialog(controller, lambda label, callback, **kw: ui.button(label, on_click=callback))
                            await view.open('run', run['run_id'])
                            original = controller.call
                            held, release = asyncio.Event(), asyncio.Event()
                            run_reads = 0
                            async def delayed(operation, **params):
                                nonlocal run_reads
                                value = await original(operation, **params)
                                if operation == 'run.get':
                                    run_reads += 1
                                if (boundary == 'run.get' and operation == 'run.get' and run_reads == 2
                                        or boundary == 'result.read' and operation == 'result.read'):
                                    held.set()
                                    await release.wait()
                                return value
                            with patch.object(controller, 'call', side_effect=delayed):
                                async def request_evidence():
                                    with client:
                                        await view.evidence(dict(run_id=run['run_id'],
                                            step_id=step['step_id'], attempt_id=attempt['attempt_id']))
                                pending = asyncio.create_task(request_evidence())
                                try:
                                    await asyncio.wait_for(held.wait(), 3)
                                    if action == 'switch':
                                        await view.open('run', other['run_id'])
                                        view.note.value = '新报告说明'
                                    else:
                                        view.dialog.close()
                                finally:
                                    release.set()
                                await pending
                            dialogs = [e for e in client.elements.values() if isinstance(e, ui.dialog)]
                            self.assertEqual(dialogs, [view.dialog], '迟到的证据读取创建了结果弹窗')
                            if action == 'switch':
                                self.assertEqual(view.note.value, '新报告说明')
                                self.assertTrue(view.dialog.value)
                            else:
                                self.assertFalse(view.dialog.value)
                    try:
                        asyncio.run(scenario())
                    finally:
                        client.delete()

    def test_failed_evidence_refresh_retains_note_and_visible_report_and_propagates_error(self):
        from taskweave.core.validation import TaskError
        from taskweave.desktop.components.agent_review import ReviewDialog
        task = self.task()
        step = self.step(task)
        self.app.steps.confirm_manual(step['step_id'], step['content_hash'])
        run = self.app.create_run(task)
        client = Client(page('/review-refresh-failure'))
        async def scenario():
            with client:
                controller = DesktopController(self.app)
                view = ReviewDialog(controller, lambda label, callback, **kw: ui.button(label, on_click=callback))
                await view.open('run', run['run_id'])
                note, report = view.note, view.report
                note.value = '读取失败也保留的说明'
                labels = [e for e in view.body.descendants() if isinstance(e, ui.label)]
                with patch.object(controller, 'review_report', side_effect=TaskError('REPORT_READ_FAILED')):
                    with self.assertRaises(TaskError) as failure:
                        await view.refresh()
                self.assertEqual(failure.exception.code, 'REPORT_READ_FAILED')
                self.assertIs(view.report, report)
                self.assertIs(view.note, note)
                self.assertEqual(note.value, '读取失败也保留的说明')
                self.assertTrue(all(not label.is_deleted for label in labels))
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_late_report_cannot_replace_new_review_or_newer_refresh(self):
        from taskweave.desktop.components.agent_review import ReviewDialog
        task = self.task()
        step = self.step(task)
        self.app.steps.confirm_manual(step['step_id'], step['content_hash'])
        first = self.app.create_run(task)
        second = self.app.create_run(task)
        client = Client(page('/review-late-report'))
        async def scenario():
            with client:
                controller = DesktopController(self.app)
                view = ReviewDialog(controller, lambda label, callback, **kw: ui.button(label, on_click=callback))
                await view.open('run', first['run_id'])
                original = controller.review_report
                held, release = asyncio.Event(), asyncio.Event()
                async def delayed(kind, identity):
                    report = await original(kind, identity)
                    held.set()
                    await release.wait()
                    report['title'] = '迟到旧证据'
                    return report
                with patch.object(controller, 'review_report', side_effect=delayed):
                    pending = asyncio.create_task(view.refresh())
                    await held.wait()
                    with patch.object(controller, 'review_report', side_effect=original):
                        await view.open('run', second['run_id'])
                    self.assertEqual(view.note.value or '', '')
                    view.note.value = '新对象的说明'
                    release.set()
                    await pending
                self.assertEqual(view.report['identity'], second['run_id'])
                self.assertEqual(view.note.value, '新对象的说明')
                self.assertFalse(any(getattr(e, 'text', '') == '迟到旧证据' for e in view.body.descendants()))
                held.clear(); release.clear()
                with patch.object(controller, 'review_report', side_effect=delayed):
                    pending = asyncio.create_task(view.refresh())
                    await held.wait()
                    with patch.object(controller, 'review_report', side_effect=original):
                        await view.refresh()
                    release.set()
                    await pending
                self.assertNotEqual(view.report['title'], '迟到旧证据')
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_sequence_zero_iteration_control_facts_are_visible_without_action_attempts(self):
        from taskweave.desktop.components.agent_review import ReviewDialog
        task = self.task()
        step = self.step(task)
        self.app.steps.confirm_manual(step['step_id'], step['content_hash'])
        flow = {'version': 2, 'root': {'id': 'root', 'kind': 'sequence', 'children': [{'id': 'each', 'kind': 'foreach', 'name': '列表遍历', 'items': {'literal': []}, 'body': {'id': 'body', 'kind': 'sequence', 'children': [{'id': 'action', 'kind': 'action', 'step_id': step['step_id']}]}}]}}
        self.app.tasks.save_flow(task, flow, self.app.tasks.definition_hash(task))
        sequence = self.app.sequences.save('空循环组合', [{'node_id': 'one', 'task_id': task, 'environment_id': None, 'inputs': {}, 'step_inputs': {}}], {'type': 'object'})
        run = self.app.agent.execute('sequence.start', {'sequence_id': sequence['sequence_id'], 'inputs': {}}, 'ui-zero-loop')
        self.assertEqual(self.app.agent.wait(run['sequence_run_id'], kind='sequence', timeout=10)['status'], 'SUCCEEDED')
        client = Client(page('/acceptance-sequence-zero'))
        async def scenario():
            with client:
                dialog = ReviewDialog(DesktopController(self.app), lambda label, callback, **options: ui.button(label, on_click=callback))
                await dialog.open('sequence', run['sequence_run_id'])
                self.assertEqual(dialog._attempts, [])
                self.assertTrue(any(visit['kind'] == 'foreach' for visit in dialog._flows))
                self.assertTrue(all(visit['node_id'] == 'one' for visit in dialog._flows))
        try:
            asyncio.run(scenario())
        finally:
            client.delete()
    def test_open_read_and_human_decision(self):
        from taskweave.desktop.components.agent_review import ReviewDialog
        task = self.task()
        step = self.step(task)
        self.confirm(step)
        run = self.run_task(task)
        client = Client(page('/acceptance-test'))
        buttons = {}
        def button(label, callback, **kwargs):
            buttons[label] = callback
            return ui.button(label, on_click=callback)
        async def scenario():
            with client:
                dialog = ReviewDialog(DesktopController(self.app), button)
                await dialog.open('run', run['run_id'])
                self.assertEqual(dialog.report['automatic_status'], 'UNCONFIGURED')
                self.assertIn('查看原始结果', buttons)
                dialog.note.value = '已打开结果并人工核对'
                await buttons['验收通过']()
                self.assertEqual(dialog.report['human_status'], 'ACCEPTED')
                self.assertEqual(self.app.agent.reviews.read('run', run['run_id'])['human_decision']['source'], 'desktop_user')
        try:
            asyncio.run(scenario())
        finally:
            client.delete()
