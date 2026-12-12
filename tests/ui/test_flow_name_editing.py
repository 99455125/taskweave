"""Control and path labels travel with the editable task or combination flow."""
import unittest
from types import SimpleNamespace

from nicegui.client import Client
from nicegui.page import page

from taskweave.core.validation import TaskError
from taskweave.desktop.components.branch_form import BranchForm, branch_sequence_targets
from taskweave.desktop.components.flow_controls import ControlForm
from taskweave.presentation.flow_editor import find_node, insert_control, update_control
from taskweave.presentation.sequences import SequenceDraft


class FlowNameEditingTests(unittest.TestCase):
    def setUp(self):
        self.client = Client(page('/flow-name-editing'))
        self.addCleanup(self.client.delete)
        self.flow = {'version': 2, 'root': {'kind': 'sequence', 'id': 'root', 'children': []}}

    def test_control_defaults_and_loop_name_editing(self):
        for kind, label in [('if', '条件分支'), ('foreach', '列表遍历'), ('loop', '条件循环')]:
            with self.subTest(kind=kind), self.client:
                flow, identity = insert_control(self.flow, kind)
                node, _ = find_node(flow, identity)
                self.assertEqual(node.get('name'), label)
                if kind != 'if':
                    form = ControlForm(node, {}, {})
                    form.details.name.set_value(' ')
                    with self.assertRaisesRegex(TaskError, '名称'):
                        form.value()
                    form.details.name.set_value('核对所有项目')
                    form.details.description.set_value('逐项核查')
                    updated = update_control(flow, identity, form.value())
                    edited, _ = find_node(updated, identity)
                    self.assertEqual((edited['name'], edited['description']), ('核对所有项目', '逐项核查'))

    def test_edit_move_reopen_branch_names_and_descriptions(self):
        flow, identity = insert_control(self.flow, 'if')
        node, _ = find_node(flow, identity)
        self.assertEqual(node['cases'][0].get('name'), '分支 1')
        self.assertEqual(node['default'].get('name'), '否则')
        with self.client:
            form = BranchForm(node, {}, {})
            form.add_case()
            second = form.cases[1]
            self.assertEqual(second['details'].name.value, '分支 2')
            for fields in (form.details, second['details'], form.default_details):
                original = fields.name.value
                fields.name.set_value('  ')
                with self.assertRaisesRegex(TaskError, '名称'):
                    form.value()
                fields.name.set_value(original)
            form.details.name.set_value('核对金额')
            second['details'].name.set_value('金额超限')
            second['details'].description.set_value('提交复核')
            form.default_details.name.set_value('常规处理')
            form.move_case(second, -1)
            saved = form.value()
            self.assertEqual(saved['cases'][0]['name'], '金额超限')
            self.assertEqual(saved['cases'][0]['description'], '提交复核')
            self.assertEqual(saved['cases'][0]['id'], second['key'])
            self.assertEqual(saved['name'], '核对金额')
            self.assertEqual(saved['default']['name'], '常规处理')
            self.assertEqual(BranchForm(saved, {}, {}).value(), saved)
            flow['root']['children'] = [saved]
            targets = dict(branch_sequence_targets(flow))
            self.assertIn('金额超限', targets[saved['cases'][0]['body']['id']])
            self.assertIn('核对金额', targets[saved['default']['body']['id']])

    def test_invalid_loaded_flow_preserves_open_draft(self):
        draft = SequenceDraft()
        draft.name = '正在编辑'
        draft.add('task-a')
        original = draft.payload()
        invalid = dict(original, name='无效记录', sequence_id='other', revision=1)
        invalid.pop('flow')
        with self.assertRaises(TaskError):
            draft.load(invalid)
        self.assertEqual(draft.payload(), original)

    def test_combination_branch_with_task_output_can_be_renamed_and_reopened(self):
        flow, identity = insert_control(self.flow, 'if')
        node, _ = find_node(flow, identity)
        condition = {'op': 'exists', 'value': {'ref': {'source': 'node', 'node_id': 'before',
                     'step_id': 'lookup', 'output': 'data', 'pointer': '/status'}}}
        node['cases'][0]['condition'] = condition
        sources = {'before': {'name': '查询任务', 'steps': {'lookup': '读取状态'}}}
        with self.client:
            form = BranchForm(node, {}, {}, sequence_nodes=sources)
            form.details.name.set_value('核对状态')
            saved = form.value()
            self.assertEqual(saved['name'], '核对状态')
            self.assertEqual(saved['cases'][0]['condition'], condition)

    def test_combination_invalid_control_reference_preserves_draft_and_open_form(self):
        from taskweave.desktop.components.sequence_flow_editor import SequenceFlowEditor
        draft = SequenceDraft()
        draft.add('task-a')
        identity = draft.add_control('if')
        node, _ = find_node(draft.flow, identity)
        original = draft.payload()
        editor = SequenceFlowEditor(SimpleNamespace(draft=draft))
        editor.selected = identity
        with self.client:
            form = editor.form = BranchForm(node, {}, {}, sequence_nodes={})
            form.details.name.set_value('未完成的修改')
            form.cases[0]['condition'].left.source.set_value('node')
            with self.assertRaises(TaskError):
                editor.flush()
            self.assertEqual(draft.payload(), original)
            self.assertIs(editor.form, form)
            self.assertEqual(form.details.name.value, '未完成的修改')

    def test_renaming_branch_preserves_combination_output_projection_and_optional_paths(self):
        flow, identity = insert_control(self.flow, 'if')
        node, _ = find_node(flow, identity)
        sources = {'before': {'name': '查询任务', 'steps': {'lookup': '读取状态'}}}
        for projection in ({}, {'pointer': ''}, {'loop_node_id': 'each', 'item_pointer': ''},
                           {'loop_node_id': 'each', 'item_pointer': '/amount', 'pointer': '/0'}):
            with self.subTest(projection=projection), self.client:
                ref = {'source': 'node', 'node_id': 'before', 'step_id': 'lookup',
                       'output': 'data', **projection}
                condition = {'op': 'exists', 'value': {'ref': ref}}
                node['cases'][0]['condition'] = condition
                form = BranchForm(node, {}, {'each': '循环 逐项核查'}, sequence_nodes=sources)
                form.cases[0]['details'].name.set_value('有数据')
                self.assertEqual(form.value()['cases'][0]['condition'], condition)
                self.assertTrue(form.cases[0]['condition'].left.item_pointer.visible)
