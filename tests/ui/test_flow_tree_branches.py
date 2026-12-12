"""First-match branch paths share one canvas control without losing step identity."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from nicegui.client import Client
from nicegui.page import page

from taskweave.core.task_flow import validate_flow
from taskweave.core.validation import TaskError
from taskweave.desktop.components.flow_tree import FlowTree


class FlowTreeBranchesTests(unittest.TestCase):
    def setUp(self):
        # Route layout requires a browser; this test exercises component identities.
        self.javascript = patch('nicegui.ui.run_javascript')
        self.javascript.start()
        self.addCleanup(self.javascript.stop)
        self.client = Client(page('/flow-tree-branches'))
        self.selected, self.configured, self.moved, self.deleted = [], [], [], []
        self.steps = [{'step_id': 'step-a', 'name': '更新记录'},
                      {'step_id': 'step-b', 'name': '新建记录'},
                      {'step_id': 'step-c', 'name': '记录未匹配'}]
        condition = lambda n: {"op": "eq", "left": {"literal": n}, "right": {"literal": n}}
        body = lambda identity, action_id, step: {"id": identity, "kind": "sequence", "children": [
            {"id": action_id, "kind": "action", "step_id": step}]}
        self.flow = {'version': 2, 'root': {'id': 'root', 'kind': 'sequence', 'children': [{
            'id': 'gate', 'kind': 'if', 'name': '条件分支', 'cases': [
                {'id': 'case-a', 'name': '分支 1', 'condition': condition(1), 'body': body('path-a', 'action-a', 'step-a')},
                {'id': 'case-b', 'name': '分支 2', 'condition': condition(2), 'body': body('path-b', 'action-b', 'step-b')}],
            'default': {'id': 'default', 'name': '否则', 'body': body('fallback', 'action-c', 'step-c')},
        }]}}

    def tearDown(self):
        self.client.delete()

    def render(self):
        validate_flow(self.flow, self.steps)
        with self.client:
            tree = FlowTree(self.steps, 'step-b', self.selected.append, self.configured.append,
                            self.moved.append, self.deleted.append)
            tree.render(self.flow)
        return tree, list(self.client.elements.values())

    @staticmethod
    def click(element):
        next(iter(element._event_listeners.values())).handler(None)

    @staticmethod
    def branch_ancestor(element):
        parent = element.parent_slot.parent
        while 'tw-flow-branch' not in parent.classes:
            parent = parent.parent_slot.parent
        return parent

    def test_first_match_paths_are_siblings_with_one_root_control(self):
        original = deepcopy(self.flow)
        tree, elements = self.render()
        controls = [e for e in elements if e._props.get('aria-label') == '配置条件分支']
        self.assertEqual(len(controls), 1)
        self.click(controls[0])
        self.assertEqual(self.configured, ['gate'])

        rows = [e for e in elements if 'tw-flow-branch' in e.classes]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row.parent_slot.parent is rows[0].parent_slot.parent for row in rows))
        self.assertEqual([getattr(e, 'text', '') for e in elements if 'tw-flow-path-label' in e.classes],
                         ['分支 1', '分支 2', '否则'])

        for index, name in enumerate(('更新记录', '新建记录', '记录未匹配')):
            button = next(e for e in elements if e._props.get('aria-label') == '选择步骤：' + name)
            self.assertIs(self.branch_ancestor(button), rows[index])
            self.click(button)
        self.assertEqual(self.selected, ['step-a', 'step-b', 'step-c'])
        self.assertEqual(self.flow, original)
        self.assertNotIn('gate-next', tree.nodes)
        tree.select('gate')
        self.assertIn('is-selected', tree.nodes['gate'].classes)

    def test_custom_names_descriptions_and_real_conditions_are_visible(self):
        gate = self.flow['root']['children'][0]
        gate.update(name='判断优先级', description='紧急事项单独审核')
        first = gate['cases'][0]
        first.update(name='人工审核', description='需要二次确认', condition={
            'op': 'eq', 'left': {'ref': {'source': 'task', 'pointer': '/优先级'}},
            'right': {'literal': '紧急'}})
        gate['default']['name'] = '普通处理'
        tree, elements = self.render()
        texts = [getattr(element, 'text', '') for element in elements]
        for expected in ('判断优先级', '紧急事项单独审核', '人工审核', '需要二次确认',
                         '任务参数/优先级 = "紧急"', '普通处理', '否则'):
            self.assertIn(expected, texts)
        self.assertIn('人工审核', tree.step_paths['step-a'])
        canvas, root = tree.canvas, tree.root
        first['condition']['right']['literal'] = '常规'
        with self.client:
            tree.redraw(self.flow)
        self.assertIs(tree.canvas, canvas)
        self.assertIs(tree.root, root)
        self.assertIn('任务参数/优先级 = "常规"', [getattr(e, 'text', '') for e in root.descendants()])

    def test_read_only_canvas_shows_branch_names_without_literal_values(self):
        gate = self.flow['root']['children'][0]
        gate['cases'][0].update(name='复核', condition={
            'op': 'exists', 'value': {'literal': '运行画布不公开的固定值'}})
        with self.client:
            tree = FlowTree(self.steps, None, self.selected.append, None, None, None, read_only=True)
            tree.render(self.flow)
        visible = ' '.join(getattr(e, 'text', '') or '' for e in tree.root.descendants())
        self.assertIn('复核', visible)
        self.assertNotIn('运行画布不公开的固定值', visible)

    def test_read_only_snapshot_rejects_blank_branch_name(self):
        self.flow['root']['children'][0]['cases'][0]['name'] = '  '
        with self.client:
            tree = FlowTree(self.steps, None, self.selected.append, None, None, None, read_only=True)
            with self.assertRaisesRegex(TaskError, '分支名称不能为空'):
                tree.render(self.flow)

    def test_long_nested_predicate_exposes_complete_condition(self):
        gate = self.flow['root']['children'][0]
        gate['cases'][0]['condition'] = {
            'op': 'all', 'conditions': [
                {'op': 'not', 'condition': {'op': 'empty', 'value': {
                    'ref': {'source': 'environment', 'pointer': '/机构'}}}},
                {'op': 'any', 'conditions': [
                    {'op': 'contains', 'left': {'literal': ['机构甲', '机构乙']}, 'right': {'literal': '机构甲'}},
                    {'op': 'exists', 'value': {'ref': {'source': 'task', 'pointer': '/复核人'}}}]}]}
        _, elements = self.render()
        expanded = next(e for e in elements if e.tag == 'details')
        labels = [getattr(e, 'text', '') for e in expanded.descendants()]
        self.assertIn('（非（环境配置/机构 为空） 且 （["机构甲", "机构乙"] 包含 "机构甲" 或 任务参数/复核人 存在））', labels)

    def test_combination_condition_names_both_task_and_child_step(self):
        from taskweave.presentation.flow_conditions import condition_text
        ref = {'source': 'node', 'node_id': 'lookup', 'step_id': 'child', 'output': 'data',
               'pointer': '/amount', 'loop_node_id': 'loop', 'item_pointer': '/entry'}
        condition = {'op': 'gte', 'left': {'ref': ref},
                     'right': {'ref': {'source': 'task', 'pointer': '/limit'}}}
        summary = condition_text(condition, {'lookup': '查询'}, {'loop': '逐条审核'}, {'lookup': {'child': '查余额'}})
        self.assertEqual(summary, '查询 · 查余额 · data（逐条审核逐项/entry）/amount ≥ 组合启动输入/limit')

    def test_group_menu_uses_outer_identity(self):
        _, elements = self.render()
        moves = [e for e in elements if getattr(e, 'text', '') == '移动到其他分组']
        deletes = [e for e in elements if getattr(e, 'text', '') == '删除空控制块']
        self.assertEqual(len(moves), 4)
        self.assertEqual(len(deletes), 1)
        for move in moves:
            self.click(move.parent_slot.parent)
        self.click(deletes[0].parent_slot.parent)
        self.assertEqual(self.moved, ['gate', 'action-a', 'action-b', 'action-c'])
        self.assertEqual(self.deleted, ['gate'])

    def test_step_breadcrumb_uses_visible_branch_and_loop_path(self):
        original_root = self.flow['root']
        self.flow['root'] = {'id': 'outer', 'kind': 'sequence', 'children': [{
            'id': 'contracts', 'kind': 'foreach', 'name': '列表遍历', 'items': {'literal': []},
            'body': original_root,
        }]}
        # Rendering identity metadata must not change execution definitions.
        original = deepcopy(self.flow)
        validate_flow(self.flow, self.steps)
        with self.client:
            tree = FlowTree(self.steps, 'step-b', self.selected.append, self.configured.append,
                            self.moved.append, self.deleted.append)
            tree.render(self.flow)
        self.assertTrue(hasattr(tree, 'step_paths'), 'Editor title needs the actual visible flow path')
        self.assertEqual(tree.step_paths, {
            'step-a': '主流程 › 列表遍历 › 分支 1',
            'step-b': '主流程 › 列表遍历 › 分支 2',
            'step-c': '主流程 › 列表遍历 › 否则',
        })
        self.assertEqual(self.flow, original)

    def test_nested_default_keeps_its_own_branch_control(self):
        outer = self.flow['root']['children'][0]
        second = outer['cases'].pop()
        fallback = outer['default']
        inner = {'id': 'gate-next', 'kind': 'if', 'name': '条件分支', 'cases': [second], 'default': fallback}
        outer['default'] = {'id': 'nested', 'name': '否则', 'body': {'id': 'continuation', 'kind': 'sequence', 'children': [inner]}}
        original = deepcopy(self.flow)
        _, elements = self.render()
        controls = [e for e in elements if e._props.get('aria-label') == '配置条件分支']
        self.assertEqual(len(controls), 2)
        for control in controls:
            self.click(control)
        self.assertEqual(self.configured, ['gate', 'gate-next'])
        rows = [e for e in elements if 'tw-flow-branch' in e.classes]
        self.assertEqual(len(rows), 4)
        self.assertIsNot(rows[0].parent_slot.parent, rows[2].parent_slot.parent)
        self.assertEqual(self.flow, original)


if __name__ == '__main__':
    unittest.main()
