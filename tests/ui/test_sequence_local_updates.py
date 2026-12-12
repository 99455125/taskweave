"""Real component events retain sequence editor state across local updates."""

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from nicegui import ui
from nicegui.client import Client
from nicegui.page import page

from taskweave.desktop.controller import DesktopController
from taskweave.desktop.pages.sequences import SequencesPage
from taskweave.presentation.sequences import SequenceDraft
from taskweave.core.validation import TaskError
from tests._core_fixture import CoreFixture


class SequenceLocalUpdateTests(CoreFixture):
    def setUp(self):
        super().setUp()
        self.task_id = self.app.repositories.tasks.create_task('Local task', {
            'type': 'object', 'properties': {'value': {'type': 'integer'}}})['task_id']
        self.step(self.task_id)
        draft = SequenceDraft()
        draft.name = 'First'
        draft.add(self.task_id)
        draft.add(self.task_id)
        draft.nodes[0]['inputs']['value'] = {'kind': 'literal', 'value': 1}
        self.first = self.app.sequences.save(**draft.payload())
        draft.reset()
        draft.name = 'Second'
        draft.add(self.task_id)
        self.second = self.app.sequences.save(**draft.payload())

    @contextmanager
    def mounted(self):
        client = Client(page('/sequence-local-updates'))
        async def repaint():
            self.fail('local editing requested global repaint')
        with client, patch.object(ui.button, 'on_click', lambda button, callback: button.on('click', callback)):
            editor = SequencesPage(DesktopController(self.app),
                lambda label, callback, **kw: ui.button(label, on_click=callback),
                repaint, identity=lambda: 'sequences')
            editor.draft.load(self.first)
            try:
                yield editor, client
            finally:
                editor.dispose()
                client.delete()

    @staticmethod
    def field(client, label):
        return next(e for e in client.elements.values() if e._props.get('label') == label)

    def test_switch_retains_directory_rows(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                sidebar = next(e for e in client.elements.values() if 'tw-sequence-sidebar' in e.classes)
                rows = [e for e in sidebar.descendants() if 'tw-sequence-definition' in e.classes]
                await editor.open_definition(self.second)
                self.assertFalse(sidebar.is_deleted)
                self.assertTrue(all(not row.is_deleted for row in rows))
                self.assertEqual(self.field(client, '组合名称').value, 'Second')
                selected = next(row for row in rows if 'is-selected' in row.classes)
                self.assertTrue(any(getattr(e, 'text', None) == 'Second' for e in selected.descendants()))
        asyncio.run(scenario())

    def test_save_preserves_live_fields_and_their_draft_bindings(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                name = self.field(client, '组合名称')
                literal = self.field(client, 'JSON 值')
                schema = self.field(client, 'Schema（JSON）')
                node = editor.draft.nodes[0]
                tree = editor.flow_editor.tree
                progress = editor.progress_area
                name.set_value('Edited')
                literal.set_value('7')
                schema.set_value('{"type": "object", "properties": {}}')
                editor.active_section = 'basic'
                await editor.save()
                self.assertFalse(name.is_deleted)
                self.assertFalse(literal.is_deleted)
                self.assertIs(editor.draft.nodes[0], node)
                self.assertIs(editor.flow_editor.tree, tree)
                self.assertIs(editor.progress_area, progress)
                self.assertEqual(schema.value, '{"type": "object", "properties": {}}')
                self.assertEqual(editor.active_section, 'basic')
                literal.set_value('9')
                await editor.save()
                saved = self.app.sequences.get(self.first['sequence_id'])
                self.assertEqual(saved['nodes'][0]['inputs']['value']['value'], 9)
                self.assertEqual(saved['revision'], 3)
                self.assertFalse(editor.draft.needs_save())
        asyncio.run(scenario())

    def test_move_keeps_unfinished_mapping_basic_fields_and_view_state(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                name = self.field(client, '组合名称')
                self.field(client, 'JSON 值').set_value('{"unfinished":')
                first_id = editor.selected_node_id
                editor.node_section = 'mapping'
                view = editor.flow_editor.views[self.first['sequence_id']]
                view.update(zoom=1.25, expanded=False)
                startup = object()
                editor.startup_drafts[first_id] = startup
                progress = editor.progress_area
                await editor.move_node(0, 1)
                self.assertFalse(name.is_deleted)
                self.assertEqual(editor.selected_node_id, first_id)
                self.assertEqual(editor.node_section, 'mapping')
                self.assertEqual(self.field(client, 'JSON 值').value, '{"unfinished":')
                self.assertEqual(view, {'zoom': 1.25, 'expanded': False})
                self.assertFalse(editor.flow_editor.tree.canvas.visible)
                self.assertIs(editor.startup_drafts[first_id], startup)
                self.assertIs(editor.progress_area, progress)
                self.assertEqual(self.app.sequences.run_list(sequence_id=self.first['sequence_id']), [])
        asyncio.run(scenario())

    def test_mapping_kind_updates_only_its_fields_and_ignores_deleted_inputs(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                name = self.field(client, '组合名称')
                literal = self.field(client, 'JSON 值')
                choice = self.field(client, '取值方式')
                tree = editor.flow_editor.tree
                await choice._change_handlers[-1](SimpleNamespace(value='sequence'))
                pointer = self.field(client, '启动输入路径，例如 /customer/id')
                pointer.set_value('/customer')
                self.assertFalse(name.is_deleted)
                self.assertFalse(choice.is_deleted)
                self.assertIs(editor.flow_editor.tree, tree)
                literal._change_handlers[-1](SimpleNamespace(value='{stale'))
                self.assertFalse(editor.invalid_literals)
                self.assertEqual(editor.draft.nodes[0]['inputs']['value'],
                                 {'kind': 'sequence', 'pointer': '/customer'})
        asyncio.run(scenario())

    def test_old_detail_events_cannot_edit_the_new_definition(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                name = self.field(client, '组合名称')
                literal = self.field(client, 'JSON 值')
                await editor.open_definition(self.second)
                name._change_handlers[-1](SimpleNamespace(value='stale name'))
                literal._change_handlers[-1](SimpleNamespace(value='{stale'))
                self.assertEqual(editor.draft.name, 'Second')
                self.assertFalse(editor.invalid_literals)
                self.assertEqual(editor.draft.nodes[0]['inputs'], {})
        asyncio.run(scenario())

    def test_save_response_preserves_input_typed_while_saving(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                name = self.field(client, '组合名称')
                literal = self.field(client, 'JSON 值')
                entered, release = asyncio.Event(), asyncio.Event()
                original = editor.controller.call
                async def delayed(operation, **params):
                    result = await original(operation, **params)
                    if operation == 'sequence.save':
                        entered.set()
                        await release.wait()
                    return result
                name.set_value('Submitted')
                with patch.object(editor.controller, 'call', delayed):
                    async def save():
                        with client:
                            await editor.save()
                    pending = asyncio.create_task(save())
                    await entered.wait()
                    name.set_value('Still typing')
                    literal.set_value('42')
                    release.set()
                    await pending
                self.assertEqual(editor.draft.name, 'Still typing')
                self.assertEqual(editor.draft.nodes[0]['inputs']['value']['value'], 42)
                self.assertTrue(editor.draft.needs_save())
                saved = self.app.sequences.get(self.first['sequence_id'])
                self.assertEqual(saved['name'], 'Submitted')
                self.assertEqual(saved['nodes'][0]['inputs']['value']['value'], 1)
                await editor.save()
                self.assertFalse(editor.draft.needs_save())
        asyncio.run(scenario())

    def test_delayed_save_cannot_replace_new_selection_and_updates_saved_directory_entry(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                self.field(client, '组合名称').set_value('Saved first')
                entered, release = asyncio.Event(), asyncio.Event()
                original = editor.controller.call
                async def delayed(operation, **params):
                    result = await original(operation, **params)
                    if operation == 'sequence.save':
                        entered.set()
                        await release.wait()
                    return result
                with patch.object(editor.controller, 'call', delayed):
                    async def save():
                        with client:
                            await editor.save()
                    pending = asyncio.create_task(save())
                    await entered.wait()
                    await editor.open_definition(self.second)
                    release.set()
                    await pending
                self.assertEqual(editor.draft.sequence_id, self.second['sequence_id'])
                self.assertEqual(editor.draft.name, 'Second')
                first = next(item for item in editor.definitions if item['sequence_id'] == self.first['sequence_id'])
                self.assertEqual(first['name'], 'Saved first')
                await editor.open_definition(first)
                self.assertEqual(editor.draft.revision, 2)
        asyncio.run(scenario())

    def test_control_selection_keeps_canvas_and_invalid_form_blocks_local_changes(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                first = editor.selected_node_id
                await editor.flow_editor.add('if')
                control = editor.flow_editor.selected
                tree = editor.flow_editor.tree
                form = editor.flow_editor.form
                form.cases[0]['condition'].op.set_value('all')
                with self.assertRaises(TaskError):
                    await editor.select_node(first)
                self.assertIs(editor.flow_editor.form, form)
                self.assertIs(editor.flow_editor.tree, tree)
                form.cases[0]['condition'].op.set_value('eq')
                await editor.select_node(first)
                await editor.flow_editor.select(control)
                self.assertIs(editor.flow_editor.tree, tree)
                self.assertEqual(editor.flow_editor.selected, control)
                self.assertFalse(any(isinstance(e, ui.button) and e.text == '输入映射'
                                     for e in client.elements.values()))
        asyncio.run(scenario())

    def test_save_keeps_control_form_and_cancels_only_owned_timers_on_dispose(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                status = editor.flow_editor.timer
                canvas = editor.flow_editor.tree.canvas
                zoom = next(e for e in client.elements.values() if 'tw-flow-zoom' in e.classes)
                await editor.flow_editor.add('if')
                self.assertFalse(zoom.is_deleted)
                self.assertIs(editor.flow_editor.tree.canvas, canvas)
                self.assertIs(editor.flow_editor.timer, status)
                self.assertFalse(status._is_canceled)
                form = editor.flow_editor.form
                form.parallel.set_value(True)
                await editor.save()
                self.assertIs(editor.flow_editor.form, form)
                self.assertTrue(form.parallel.value)
                self.assertFalse(editor.draft.needs_save())
                status = editor.flow_editor.timer
                editor.dispose()
                self.assertTrue(status._is_canceled)
        asyncio.run(scenario())

    def test_save_conflict_propagates_without_losing_local_edits(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                name = self.field(client, '组合名称')
                name.set_value('Local edit')
                self.app.sequences.save(**{**editor.draft.payload(), 'name': 'Other edit'})
                with self.assertLogs('taskweave.desktop.controller', level='ERROR') as logs:
                    with self.assertRaises(TaskError) as failure:
                        await editor.save()
                self.assertEqual(failure.exception.code, 'EDIT_CONFLICT')
                self.assertTrue(any('EDIT_CONFLICT' in line for line in logs.output))
                self.assertFalse(name.is_deleted)
                self.assertEqual(editor.draft.name, 'Local edit')
                self.assertEqual(editor.draft.revision, 1)
                self.assertTrue(editor.draft.needs_save())
        asyncio.run(scenario())

    def test_new_draft_does_not_share_saved_canvas_view(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                await editor.new()
                await editor.add_node(self.task_id)
                self.field(client, '组合名称').set_value('New draft')
                zoom = next(e for e in client.elements.values() if 'tw-flow-zoom' in e.classes)
                zoom.set_value(1.25)
                await editor.save()
                saved_id = editor.draft.sequence_id
                await editor.new()
                zoom = next(e for e in client.elements.values() if 'tw-flow-zoom' in e.classes)
                zoom.set_value(.75)
                self.assertEqual(editor.flow_editor.views[saved_id]['zoom'], 1.25)
        asyncio.run(scenario())

    def test_add_dialog_cannot_apply_to_a_different_definition(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                await editor.add_dialog()
                chooser = self.field(client, '选择任务')
                chooser.set_value(self.task_id)
                add = next(e for e in client.elements.values()
                           if isinstance(e, ui.button) and e.text == '添加到末尾')
                handler = next(event.handler for event in add._event_listeners.values() if event.type == 'click')
                await editor.open_definition(self.second)
                await handler()
                self.assertEqual(len(editor.draft.nodes), 1)
                self.assertEqual(editor.draft.sequence_id, self.second['sequence_id'])
        asyncio.run(scenario())

    def test_progress_reads_only_visible_history_and_changed_trial(self):
        async def scenario():
            with self.mounted() as (editor, client):
                first, second = self.first['sequence_id'], self.second['sequence_id']
                rows = {key: dict(sequence_run_id=key, sequence_id=owner, status='SUCCEEDED', nodes=[],
                                  created_at=f'2026-01-0{index}', snapshot={
                                      'mode': 'TRIAL', 'name': key, 'nodes': [],
                                      'flow': {'version': 2, 'root': {'id': 'root', 'kind': 'sequence', 'children': []}}})
                        for index, (key, owner) in enumerate([('older', first), ('selected', first), ('other', second)], 1)}
                queries = []
                original = editor.controller.call
                async def record(operation, **params):
                    if operation == 'sequence.run.list':
                        self.assertTrue(params['summaries'])
                        queries.append((operation, params.get('run_ids')))
                        return [row for key, row in reversed(rows.items()) if key in params.get('run_ids', rows)
                                and row['sequence_id'] == params['sequence_id']]
                    if operation == 'sequence.run.get':
                        self.assertEqual(params['projection'], 'progress')
                        queries.append((operation, params['sequence_run_id']))
                        return rows[params['sequence_run_id']]
                    return await original(operation, **params)
                with patch.object(editor.controller, 'call', record):
                    await editor.render()
                    await editor.on_changes({('sequence', 'selected')})
                    self.assertEqual(queries, [])
                    tabs = editor.tabs
                    await tabs._change_handlers[-1](SimpleNamespace(value='debug'))
                    self.assertEqual(queries, [('sequence.run.list', None), ('sequence.run.get', 'selected')])
                    detail = next(e for e in client.elements.values() if 'tw-sequence-execution-detail' in e.classes)
                    queries.clear()
                    await editor.on_changes({('sequence', 'other'), ('log', 'a-child')})
                    self.assertEqual(queries, [('sequence.run.list', ['other'])])
                    self.assertFalse(detail.is_deleted)
                    await editor.on_changes({('sequence', 'older')})
                    self.assertFalse(detail.is_deleted)
                    self.assertNotIn(('sequence.run.get', 'older'), queries)
                    await editor.on_changes({('sequence', 'selected')})
                    self.assertEqual(queries[-1], ('sequence.run.get', 'selected'))
        asyncio.run(scenario())

    def test_delayed_progress_cannot_replace_current_definition_history(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                entered, release = asyncio.Event(), asyncio.Event()
                original = editor.controller.call
                async def delayed(operation, **params):
                    result = await original(operation, **params)
                    if operation == 'sequence.run.list' and params['sequence_id'] == self.first['sequence_id']:
                        entered.set()
                        await release.wait()
                    return result
                async def refresh():
                    with client:
                        await editor.refresh_progress()
                with patch.object(editor.controller, 'call', delayed):
                    editor.active_section = "debug"
                    pending = asyncio.create_task(refresh())
                    await entered.wait()
                    await editor.open_definition(self.second)
                    area = editor.progress_area
                    controls = list(area.descendants())
                    release.set()
                    await pending
                self.assertIs(editor.progress_area, area)
                self.assertEqual(list(area.descendants()), controls)
        asyncio.run(scenario())

    def test_selecting_current_node_keeps_its_live_form(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                literal = self.field(client, 'JSON 值')
                literal.set_value('{unfinished')
                await editor.select_node(editor.selected_node_id)
                self.assertFalse(literal.is_deleted)
                await editor.flow_editor.add('if')
                form = editor.flow_editor.form
                await editor.flow_editor.select(editor.flow_editor.selected)
                self.assertIs(editor.flow_editor.form, form)
        asyncio.run(scenario())

    def test_removing_node_drops_only_its_launch_inputs(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                first, second = [node['node_id'] for node in editor.draft.nodes]
                first_draft, second_draft = object(), object()
                first_view, second_view = object(), object()
                editor.startup_drafts.update({first: first_draft, second: second_draft})
                editor.startup_views.update({first: first_view, second: second_view})
                await editor.remove_node(0)
                self.assertEqual(editor.startup_drafts, {second: second_draft})
                self.assertEqual(editor.startup_views, {second: second_view})
        asyncio.run(scenario())

    def test_delayed_delete_updates_directory_without_resetting_new_selection(self):
        async def scenario():
            with self.mounted() as (editor, client):
                await editor.render()
                entered, release = asyncio.Event(), asyncio.Event()
                original = editor.controller.call
                async def delayed(operation, **params):
                    result = await original(operation, **params)
                    if operation == 'sequence.delete':
                        entered.set()
                        await release.wait()
                    return result
                async def delete():
                    with client:
                        await editor.delete_definition()
                with patch.object(editor.controller, 'call', delayed):
                    pending = asyncio.create_task(delete())
                    await entered.wait()
                    await editor.open_definition(self.second)
                    release.set()
                    await pending
                self.assertEqual(editor.draft.sequence_id, self.second['sequence_id'])
                self.assertEqual([item['sequence_id'] for item in editor.definitions], [self.second['sequence_id']])
                self.assertNotIn(self.first['sequence_id'], editor.definition_rows)
        asyncio.run(scenario())
