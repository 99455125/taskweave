"""Execution refreshes preserve unrelated, user-owned view state."""
import asyncio
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nicegui import ui
from nicegui.client import Client
from nicegui.page import page

from taskweave.core.validation import TaskError
from taskweave.desktop.components.execution_details import ExecutionDetails
from taskweave.desktop.state import ExecutionPageState


class ExecutionLocalUpdatesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = Client(page('/execution-local-updates'))
        self.addCleanup(self.client.delete)
        javascript = patch('nicegui.ui.run_javascript')
        javascript.start()
        self.addCleanup(javascript.stop)
        self.steps = [{'step_id': key, 'name': key} for key in ('one', 'two')]
        base = {'task_id': 'task', 'mode': 'EXECUTION', 'environment_id': None,
                'request_json': '{}', 'definition_json': json.dumps({'steps': self.steps}),
                'status': 'PAUSED', 'attempts': [], 'results': [], 'event_revision': 1,
                'wait_until': None, 'waiting_step_id': None, 'started_at': '2026-11-01'}
        self.runs = {key: dict(base, run_id=key) for key in ('first', 'other')}
        self.runs['first']['attempts'] = [self.attempt('a', 'one')]
        self.calls = []

        async def call(operation, **params):
            self.calls.append((operation, params))
            return copy.deepcopy({'run.list': list(self.runs.values()), 'sequence.run.list': [],
                'run.get': self.runs.get(params.get('run_id')), 'environment.list': [],
                'task.list': [{'task_id': 'task', 'name': 'Task'}],
                'run.events': [{'attempt_id': 'a', 'message': 'retained history log'}]}[operation])

        with self.client:
            self.state = ExecutionPageState(run_id='first', execution_rows=ui.column(), execution_list_area=ui.column())
            self.details = ExecutionDetails(SimpleNamespace(call=call), self.state,
                lambda title, callback, **kwargs: ui.button(title, on_click=callback),
                lambda: 'executions', lambda: 1, *[AsyncMock() for _ in range(6)])
            await self.details.refresh(force=False)
        self.addCleanup(self.details.dispose)

    @staticmethod
    def attempt(aid, step):
        return {'attempt_id': aid, 'step_id': step, 'attempt_no': 1, 'valid': True,
                'status': 'SUCCEEDED', 'error_code': None, 'error_summary': None,
                'started_at': None, 'finished_at': None, 'input_summary_json': '{}'}

    def element(self, classname):
        return next(el for el in self.client.elements.values() if classname in el.classes)

    def texts(self, area):
        return [getattr(el, 'text', '') for el in area.descendants()]

    def list_rows(self):
        return [el for el in self.state.execution_list_area.default_slot.children if 'tw-run-card' in el.classes]

    def list_row(self, run_id):
        return next(row for row in self.list_rows() if any(f'#{run_id} ·' in text for text in self.texts(row)))

    def row_button(self, row):
        return next(el for el in row.descendants() if 'tw-run-name' in el.classes)

    async def refresh(self):
        with self.client:
            await self.details.refresh(force=False)

    async def click(self, button):
        from nicegui import background_tasks, core
        previous = set(background_tasks.running_tasks)
        with self.client, patch.object(core, 'loop', asyncio.get_running_loop()):
            next(iter(button._event_listeners.values())).handler(None)
            while pending := set(background_tasks.running_tasks) - previous:
                await asyncio.gather(*pending)

    def batch_button(self, text):
        return next(el for el in self.client.elements.values()
                    if isinstance(el, ui.button) and el.text == text and el.visible)

    def batch_checkbox(self, run_id):
        return next(el for el in self.list_row(run_id).descendants() if isinstance(el, ui.checkbox))

    async def open_batch(self):
        with self.client:
            self.details.batch.mount()
            await self.details.refresh(force=False)
        await self.click(self.batch_button('批量删除'))

    async def batch_confirmation(self):
        pending = asyncio.create_task(self.click(self.batch_button('删除所选')))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        dialog = next(el for el in self.client.elements.values() if isinstance(el, ui.dialog) and el.value)
        return dialog, pending

    async def test_batch_selects_loaded_eligible_rows_and_clears_on_filter_change(self):
        self.runs['other']['status'] = 'RUNNING'
        await self.open_batch()
        await self.click(self.batch_button('全选已加载'))
        self.assertTrue(self.batch_checkbox('first').value)
        self.assertFalse(self.batch_checkbox('other').enabled)
        self.assertIn('请先结束正在执行的步骤，再删除执行', self.texts(self.list_row('other')))
        self.assertTrue(self.batch_button('删除所选').enabled)
        dialog, pending = await self.batch_confirmation()
        self.assertIn('删除 1 条执行记录？', self.texts(dialog))
        self.state.search_query = 'first'
        await self.refresh()
        await pending
        self.assertTrue(dialog.is_deleted)
        self.assertFalse(self.batch_checkbox('first').value)
        self.assertFalse(self.batch_button('删除所选').enabled)
        self.assertFalse(any(operation.endswith('.delete') for operation, _ in self.calls))

    async def test_batch_cancels_then_reports_partial_failure_and_retries_only_failure(self):
        original_call = self.details.controller.call
        sequence = {'sequence_run_id': 'combo', 'sequence_id': 'seq', 'status': 'SUCCEEDED',
                    'snapshot': {'name': '组合样本'}, 'created_at': '2026-11-02', 'nodes': []}
        deletes = []

        async def call(operation, **params):
            nonlocal sequence
            if operation == 'sequence.run.list':
                return [sequence] if sequence else []
            if operation == 'sequence.run.get':
                return sequence
            if operation in {'run.delete', 'sequence.run.delete'}:
                deletes.append((operation, params))
                if operation == 'sequence.run.delete':
                    sequence = None
                elif len(deletes) == 2:
                    raise TaskError('CONTEXT_RECORDING_PENDING', '请先处理未保存录制，再删除运行')
                else:
                    del self.runs[params['run_id']]
                return {}
            return await original_call(operation, **params)

        del self.runs['other']
        self.details.controller.call = call
        await self.open_batch()
        await self.click(self.batch_button('全选已加载'))
        dialog, pending = await self.batch_confirmation()
        self.assertIn('组合样本 · #combo', self.texts(dialog))
        self.assertIn('Task · #first', self.texts(dialog))
        dialog.submit(False)
        await pending
        self.assertEqual(deletes, [])

        dialog, pending = await self.batch_confirmation()
        dialog.submit(True)
        await pending
        self.assertEqual(deletes, [('sequence.run.delete', {'sequence_run_id': 'combo'}),
                                  ('run.delete', {'run_id': 'first'})])
        self.assertEqual(len(self.list_rows()), 1)
        self.assertTrue(self.batch_checkbox('first').value)
        self.assertIn('请先处理未保存录制，再删除运行', self.texts(self.list_row('first')))
        self.assertTrue(any(el.text == '已删除 1 条，1 条未删除'
                            for el in self.client.elements.values() if isinstance(el, ui.label)))

        dialog, pending = await self.batch_confirmation()
        self.assertIn('删除 1 条执行记录？', self.texts(dialog))
        dialog.submit(True)
        await pending
        self.assertEqual(deletes[-1], ('run.delete', {'run_id': 'first'}))
        self.assertEqual(self.list_rows(), [])
        self.assertEqual(self.details.batch.outcome.text, '已删除 1 条')

    async def test_batch_rechecks_status_when_confirmation_is_open(self):
        await self.open_batch()
        self.batch_checkbox('first').set_value(True)
        dialog, pending = await self.batch_confirmation()
        self.runs['first']['status'] = 'RUNNING'
        await self.refresh()
        dialog.submit(True)
        await pending
        self.assertFalse(any(operation.endswith('.delete') for operation, _ in self.calls))
        self.assertTrue(self.batch_checkbox('first').value)
        self.assertFalse(self.batch_button('删除所选').enabled)
        self.assertEqual(self.details.batch.outcome.text, '已删除 0 条，1 条未删除')

    async def test_batch_restores_loaded_rows_if_filter_returns_to_previous_value(self):
        self.state.search_query = 'first'
        await self.open_batch()
        await self.click(self.batch_button('全选已加载'))
        entered, release = asyncio.Event(), asyncio.Event()
        original_call = self.details.controller.call

        async def call(operation, **params):
            if operation == 'run.list' and params.get('page', {}).get('search') == 'other':
                entered.set()
                await release.wait()
            return await original_call(operation, **params)

        self.details.controller.call = call
        self.state.search_query = 'other'
        pending = asyncio.create_task(self.refresh())
        await asyncio.wait_for(entered.wait(), 2)
        self.state.search_query = 'first'
        try:
            await self.refresh()
        finally:
            release.set()
            await pending
        self.assertFalse(self.batch_checkbox('first').value)
        self.assertTrue(self.batch_button('全选已加载').enabled)
        await self.click(self.batch_button('全选已加载'))
        self.assertTrue(self.batch_checkbox('first').value)

    async def test_batch_reports_failure_after_switching_filter_during_delete(self):
        await self.open_batch()
        self.batch_checkbox('first').set_value(True)
        entered, release = asyncio.Event(), asyncio.Event()
        original_call = self.details.controller.call

        async def call(operation, **params):
            if operation == 'run.delete':
                entered.set()
                await release.wait()
                raise TaskError('CONTEXT_RECORDING_PENDING', '请先处理未保存录制，再删除运行')
            return await original_call(operation, **params)

        self.details.controller.call = call
        dialog, pending = await self.batch_confirmation()
        dialog.submit(True)
        await asyncio.wait_for(entered.wait(), 2)
        self.state.search_query = 'other'
        try:
            await self.refresh()
        finally:
            release.set()
            await pending
        self.assertFalse(self.batch_checkbox('other').value)
        self.assertEqual(self.details.batch.outcome.text,
                         '已删除 0 条，1 条未删除\nTask · #first · 请先处理未保存录制，再删除运行')

    async def test_unrelated_run_changes_preserve_current_panels_and_step(self):
        tabs = self.element('tw-run-tabs')
        with self.client:
            await self.details._show_snapshot(self.runs['first'])
        snapshot = self.element('tw-run-frozen-step')
        history = self.element('tw-history-attempt')
        step = self.element('tw-selected-step-card')
        rows = list(self.state.execution_list_area.default_slot.children)
        buttons = [self.row_button(row) for row in rows]
        statuses = [next(el for el in row.descendants() if 'tw-run-status' in el.classes) for row in rows]
        snapshot.set_value(True)
        history.set_value(True)
        self.runs['other']['event_revision'] += 1
        await self.refresh()
        self.assertEqual(list(self.state.execution_list_area.default_slot.children), rows)
        self.runs['other']['status'] = 'FAILED'
        self.runs['other']['event_revision'] += 1
        await self.refresh()
        self.assertEqual(self.list_rows(), rows)
        self.assertEqual([self.row_button(row) for row in rows], buttons)
        self.assertTrue(all(not el.is_deleted for el in statuses))
        self.assertIn('tw-selected', self.list_row('first').classes)
        self.assertNotIn('tw-selected', self.list_row('other').classes)
        self.assertIs(self.element('tw-run-tabs'), tabs)
        self.assertIs(self.element('tw-run-frozen-step'), snapshot)
        self.assertIs(self.element('tw-history-attempt'), history)
        self.assertIs(self.element('tw-selected-step-card'), step)
        self.assertTrue(snapshot.value)
        self.assertTrue(history.value)
        self.assertIn('失败', self.texts(self.state.execution_list_area))

    async def test_list_membership_changes_only_add_or_remove_matching_rows(self):
        first, other = self.list_row('first'), self.list_row('other')
        first_button = self.row_button(first)
        self.runs['added'] = dict(self.runs['other'], run_id='added', started_at='2026-11-02')
        await self.refresh()
        added = self.list_row('added')
        self.assertIs(self.list_row('first'), first)
        self.assertIs(self.list_row('other'), other)
        self.assertEqual(len(self.list_rows()), 3)
        self.state.search_query = 'first'
        await self.refresh()
        self.assertEqual(self.list_rows(), [first])
        self.assertIs(self.row_button(first), first_button)
        self.assertTrue(other.is_deleted)
        self.assertTrue(added.is_deleted)
        self.state.search_query = ''
        del self.runs['other']
        await self.refresh()
        self.assertIs(self.list_row('first'), first)
        self.assertEqual(len(self.list_rows()), 2)
        self.state.statuses = ['FAILED']
        await self.refresh()
        self.assertEqual(self.list_rows(), [])
        self.assertEqual(self.texts(self.state.execution_list_area).count('暂无执行'), 1)
        self.runs['added']['status'] = 'FAILED'
        self.runs['added']['event_revision'] += 1
        await self.refresh()
        self.assertEqual(len(self.list_rows()), 1)
        self.assertNotIn('暂无执行', self.texts(self.state.execution_list_area))

    async def test_sort_and_summary_changes_preserve_cards_buttons_and_progress(self):
        first, other = self.list_row('first'), self.list_row('other')
        buttons = [self.row_button(first), self.row_button(other)]
        progress = next(el for el in first.descendants() if isinstance(el, ui.linear_progress))
        self.runs['first']['started_at'] = '2026-11-03'
        self.runs['first']['event_revision'] += 1
        self.runs['first']['attempts'].append(self.attempt('b', 'two'))
        await self.refresh()
        self.assertEqual(self.list_rows(), [first, other])
        self.assertEqual([self.row_button(first), self.row_button(other)], buttons)
        self.assertFalse(progress.is_deleted)
        self.assertEqual(progress.value, 1)
        self.assertIn('2/2 步', self.texts(first))
        self.runs['other']['started_at'] = '2026-11-04'
        self.runs['other']['event_revision'] += 1
        await self.refresh()
        self.assertEqual(self.list_rows(), [other, first])
        self.assertEqual([self.row_button(first), self.row_button(other)], buttons)
        self.assertIn('tw-selected', first.classes)

    async def test_selection_during_pushed_row_read_keeps_the_committed_update(self):
        entered, release = asyncio.Event(), asyncio.Event()
        real_call = self.details.controller.call
        async def call(operation, **params):
            if operation == 'run.list' and params.get('run_ids') == ['other']:
                if not entered.is_set():
                    entered.set()
                    await release.wait()
                return [copy.deepcopy(self.runs['other'])]
            return await real_call(operation, **params)
        watchers = []
        def watch(callback):
            watchers.append(callback)
            return lambda: watchers.remove(callback)
        self.details.controller.call = call
        self.details.controller.watch_run_changes = watch
        with self.client:
            self.details.start_watching()
            await self.details.start_reading()
            self.runs['other']['status'] = 'FAILED'
            pushed = asyncio.create_task(watchers[0]({('run', 'other')}))
            await asyncio.wait_for(entered.wait(), 2)
            await self.details.select_step('first', 'two')
            release.set()
            await pushed
        self.assertIn('失败', self.texts(self.list_row('other')))
        self.assertIn('02 · two', self.texts(self.state.run_area))

    async def test_late_list_reply_does_not_restore_filtered_rows(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original_call = self.details.controller.call
        pending_query = True
        async def call(operation, **params):
            nonlocal pending_query
            if operation == 'run.list' and pending_query:
                pending_query = False
                rows = await original_call(operation, **params)
                entered.set()
                await release.wait()
                return rows
            return await original_call(operation, **params)
        self.details.controller.call = call
        first = self.list_row('first')
        pending = asyncio.create_task(self.refresh())
        await entered.wait()
        self.state.search_query = 'first'
        await self.refresh()
        release.set()
        await pending
        self.assertEqual(self.list_rows(), [first])
        self.assertIn('tw-selected', first.classes)

    async def test_step_selection_preserves_layout_history_logs_and_list_selection(self):
        tabs = self.element('tw-run-tabs')
        progress = self.element('tw-run-progress-card')
        history = self.element('tw-history-attempt')
        rows = list(self.state.execution_list_area.default_slot.children)
        history.set_value(True)
        load = next(el for el in history.descendants() if isinstance(el, ui.button) and el.text == '加载尝试日志')
        await self.click(load)
        log = next(el for el in history.descendants() if isinstance(el, ui.textarea))
        self.assertIn('retained history log', log.value)
        with self.client:
            await self.details.select_step('first', 'two')
        self.assertEqual(list(self.state.execution_list_area.default_slot.children), rows)
        self.assertIs(self.element('tw-run-tabs'), tabs)
        self.assertIs(self.element('tw-run-progress-card'), progress)
        self.assertIs(self.element('tw-history-attempt'), history)
        self.assertTrue(history.value)
        self.assertFalse(log.is_deleted)
        self.assertIn('retained history log', log.value)
        self.assertIn('02 · two', self.texts(self.state.run_area))
        selected = [el for el in progress.descendants() if 'tw-flow-node' in el.classes and 'is-selected' in el.classes]
        self.assertEqual(len(selected), 1)
        self.assertIn('two', self.texts(selected[0]))
        # A history loader belongs to its run and attempt, not the selected step.
        await self.click(load)
        self.assertEqual(sum(op == 'run.events' for op, _ in self.calls), 2)

    async def test_new_attempt_updates_results_but_preserves_snapshot_and_old_history(self):
        with self.client:
            await self.details._show_snapshot(self.runs['first'])
        snapshot = self.element('tw-run-snapshot-panel')
        history = self.element('tw-history-attempt')
        step = self.element('tw-selected-step-card')
        self.runs['first']['attempts'].append(self.attempt('b', 'two'))
        self.runs['first']['results'] = [{'attempt_id': 'b', 'state': 'AVAILABLE', 'kind': 'json', 'media_type': 'application/json'}]
        self.runs['first']['event_revision'] += 1
        await self.refresh()
        self.assertIs(self.element('tw-run-snapshot-panel'), snapshot)
        self.assertFalse(history.is_deleted)
        self.assertIs(self.element('tw-selected-step-card'), step)
        self.assertEqual(sum('tw-history-attempt' in el.classes for el in self.client.elements.values()), 2)
        with self.client:
            await self.details._show_results(self.runs['first'], self.steps)
        self.assertIn('2. two', self.texts(self.element('tw-run-results-panel')))

    async def test_filtering_selected_run_clears_details_and_hides_logs(self):
        tabs = self.element('tw-run-tabs')
        self.runs['other']['status'] = 'FAILED'
        self.state.statuses = ['FAILED']
        await self.refresh()
        self.assertTrue(tabs.is_deleted)
        self.assertIsNone(self.state.run_area)
        self.assertFalse(self.details._logs_host.visible)
        self.state.statuses = []
        await self.refresh()
        self.assertIsNotNone(self.state.run_area)
        self.assertIn('01 · one', self.texts(self.state.run_area))

    async def test_run_selection_changes_cards_in_place_and_replaces_old_details(self):
        cards = list(self.state.execution_list_area.default_slot.children)
        old_tabs = self.element('tw-run-tabs')
        with self.client:
            await self.details.select_run('other')
        self.assertEqual(list(self.state.execution_list_area.default_slot.children), cards)
        self.assertTrue(old_tabs.is_deleted)
        selected = [card for card in cards if 'tw-selected' in card.classes]
        self.assertEqual(len(selected), 1)
        self.assertTrue(any('#other' in text for text in self.texts(selected[0])))
        self.assertNotIn('尝试 1 · 成功 · 当前有效', self.texts(self.state.run_area))

    async def test_attempt_invalidation_updates_all_views_and_retains_loaded_history_logs(self):
        self.runs['first']['results'] = [{'attempt_id': 'a', 'state': 'AVAILABLE', 'kind': 'json'}]
        self.runs['first']['event_revision'] += 1
        await self.refresh()
        history = self.element('tw-history-attempt')
        history.set_value(True)
        load = next(el for el in history.descendants() if isinstance(el, ui.button) and el.text == '加载尝试日志')
        await self.click(load)
        log = next(el for el in history.descendants() if isinstance(el, ui.textarea))
        self.assertIn('retained history log', log.value)
        self.runs['first']['attempts'][0]['valid'] = False
        self.runs['first']['results'][0]['state'] = 'UNAVAILABLE'
        self.runs['first']['event_revision'] += 1
        await self.refresh()
        self.assertFalse(history.is_deleted)
        self.assertFalse(log.is_deleted)
        self.assertTrue(history.value)
        self.assertIn('已失效', history.text)
        with self.client:
            await self.details._show_results(self.runs['first'], self.steps)
        self.assertIn('当前尝试暂无已保存结果', self.texts(self.element('tw-run-results-panel')))
        self.assertIn('此步骤尚未执行，因此还没有输入、输出或步骤日志。', self.texts(self.state.run_area))
        self.assertFalse(any(isinstance(el, ui.button) and el.text == '查看结果' for el in history.descendants()))
        self.assertFalse(any(isinstance(el, ui.expansion) for el in self.element('tw-run-inputs-panel').descendants()))

    async def test_unchanged_refresh_preserves_every_detail_element(self):
        elements = list(self.state.execution_rows.descendants())
        with patch.object(self.details, 'render_progress', wraps=self.details.render_progress) as progress:
            await self.refresh()
            self.assertEqual(list(self.state.execution_rows.descendants()), elements)
            progress.assert_not_called()

    async def test_late_pending_input_reply_cannot_append_to_new_step_details(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0
        async def pending_inputs(run):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
                ui.button('stale pending input')
            else:
                ui.button('current pending input')
        self.details.pending_inputs = pending_inputs
        self.state.run_signature = None
        async def old_refresh():
            with self.client:
                await self.details.refresh(force=False)
        pending = asyncio.create_task(old_refresh())
        await entered.wait()
        with self.client:
            await self.details.select_step('first', 'two')
        release.set()
        await pending
        self.assertIn('current pending input', self.texts(self.state.run_area))
        self.assertNotIn('stale pending input', self.texts(self.state.run_area))
        self.assertIn('02 · two', self.texts(self.state.run_area))

    async def test_overlapping_same_step_refresh_does_not_commit_an_empty_detail(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0
        async def pending_inputs(run):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
        self.details.pending_inputs = pending_inputs
        self.state.run_signature = None
        async def refresh():
            with self.client:
                await self.details.refresh(force=False)
        pending = asyncio.create_task(refresh())
        await entered.wait()
        await refresh()
        release.set()
        await pending
        await refresh()
        self.assertIn('01 · one', self.texts(self.state.run_area))
        self.assertEqual(sum('tw-selected-step-card' in el.classes
                             for el in self.client.elements.values()), 1)

    async def test_late_full_log_reply_stays_closed_after_run_is_filtered_out(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original_call = self.details.controller.call
        async def call(operation, **params):
            if operation == 'run.events':
                entered.set()
                await release.wait()
            return await original_call(operation, **params)
        self.details.controller.call = call
        async def load():
            with self.client:
                await self.details.load_run_logs(full=True)
        pending = asyncio.create_task(load())
        await entered.wait()
        self.state.statuses = ['FAILED']
        await self.refresh()
        release.set()
        await pending
        self.assertIsNone(self.state.run_area)
        self.assertFalse(self.details._logs_host.visible)
        self.assertFalse(any(isinstance(el, ui.dialog) and el.value for el in self.client.elements.values()))

    async def test_prefill_editor_loads_saved_values_and_survives_refresh(self):
        run = self.runs['first']
        run['definition_json'] = json.dumps({'task': {'input_schema_json': '{}'}, 'steps': [
            {'step_id': 'one', 'name': 'First', 'bindings': {}, 'input_schema': {
                'type': 'object', 'properties': {'value': {'type': 'string'}}, 'required': ['value']}}]})
        self.details.controller.execution_prefills = AsyncMock(return_value={'task': {}, 'steps': {'one': {'value': 'saved'}}})
        self.details.controller.call = AsyncMock(side_effect=lambda op, **kw: run if op == "run.get" else [])
        with self.client:
            await self.details.edit_prefills(run)
        dialog = next(el for el in self.client.elements.values() if isinstance(el, ui.dialog) and el.value)
        field = next(el for el in dialog.descendants() if isinstance(el, ui.input))
        self.assertEqual(field.value, 'saved')
        field.set_value('changed')
        # Replacing the progress content must not delete the editor.
        self.state.run_area.clear()
        self.assertFalse(dialog.is_deleted)
        save = next(el for el in dialog.descendants() if isinstance(el, ui.button) and el.text == '保存')
        await self.click(save)
        args = self.details.controller.call.call_args
        self.assertEqual(args.args, ('run.prefills.save',))
        self.assertEqual(args.kwargs['step_inputs'], {'one': {'value': 'changed'}})
        self.assertFalse(dialog.value)

    async def test_structured_rerun_start_options_follow_execution_order(self):
        from taskweave.desktop.workbench import Workbench
        run = self.runs['first']
        steps = [{'step_id': 'target', 'name': 'Target'}, {'step_id': 'before', 'name': 'Before'}]
        run.update(status='SUCCEEDED', attempts=[self.attempt('a', 'target'), self.attempt('b', 'before')],
            definition_json=json.dumps({'steps': steps, 'flow': {'version': 2, 'root': {'id': 'root', 'kind': 'sequence',
                'children': [{'id': 'loop', 'kind': 'foreach', 'name': '列表遍历', 'items': {'literal': [1]}, 'body': {'id': 'body', 'kind': 'sequence', 'children': []}}]}}}))
        controller = SimpleNamespace(call=AsyncMock(return_value=run),
            run_request=AsyncMock(return_value={'flow_checkpoints': {'before': {'order': 0}, 'target': {'order': 1}}}))
        bench = object.__new__(Workbench)
        bench.controller = controller
        async def choose():
            with self.client:
                await bench.choose_run_step(run, steps[0])
        with self.client:
            pending = asyncio.create_task(choose())
            await asyncio.sleep(0)
            dialog = next(el for el in self.client.elements.values() if isinstance(el, ui.dialog) and el.value)
            start = next(el for el in dialog.descendants() if isinstance(el, ui.select))
            self.assertEqual(list(start.options), ['before', 'target'])
            dialog.submit(None)
            await pending


if __name__ == '__main__':
    unittest.main()
