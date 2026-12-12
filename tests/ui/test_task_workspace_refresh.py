"""Real NiceGUI component identities survive task-workspace events."""
import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nicegui import ui
from nicegui.client import Client
from nicegui.page import page

from taskweave.application.service import Application
from taskweave.desktop.controller import DesktopController
from taskweave.desktop.workbench import Workbench


class TaskWorkspaceRefreshTests(unittest.TestCase):
    def run_workspace(self, scenario):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            tasks = [app.repositories.tasks.create_task(name) for name in ('任务 A', '任务 B', '其他')]
            for task in tasks:
                app.dispatch('organization.metadata.set', {'entity': 'task', 'entity_id': task['task_id'], 'is_favorite': True, 'category_id': None})
            client = Client(page('/task-workspace-refresh'))
            async def run():
                with client:
                    bench = Workbench(DesktopController(app))
                    await bench.navigate('tasks', task_id=tasks[0]['task_id'])
                    try:
                        await scenario(app, bench, tasks, client)
                    finally:
                        bench._dispose_page(bench.page)
            try:
                asyncio.run(run())
            finally:
                client.delete()

    @staticmethod
    def elements(client, cls):
        return [element for element in client.elements.values() if cls in element._classes]

    async def click_card(self, client, name):
        card = next(card for card in self.elements(client, 'tw-task-nav-card')
                    if any(getattr(child, 'text', None) == name for child in card.descendants()))
        listener = next(item for item in card._event_listeners.values() if item.type == 'click')
        return await listener.handler(SimpleNamespace())

    def test_task_card_switch_preserves_sidebar_filters_order_and_selection(self):
        async def scenario(app, bench, tasks, client):
            sidebar = self.elements(client, 'tw-task-sidebar')[0]
            cards = self.elements(client, 'tw-task-nav-card')
            search = next(e for e in sidebar.descendants() if isinstance(e, ui.input))
            category = next(e for e in sidebar.descendants() if isinstance(e, ui.select))
            search.value = '任务'
            category.value = 'favorites'
            cards = self.elements(client, 'tw-task-nav-card')
            ordered_cards = [card for card in cards[0].parent_slot.children if 'tw-task-nav-card' in card._classes]
            self.assertEqual([next(e.text for e in card.descendants() if 'tw-task-nav-name' in e._classes)
                              for card in ordered_cards], [task['name'] for task in app.dispatch('task.list', {})])
            with patch.object(bench.content, 'clear', wraps=bench.content.clear) as clear:
                for task in (tasks[1], tasks[0]):
                    await self.click_card(client, task['name'])
                    self.assertEqual(clear.call_count, 0, 'task switching must not clear the full content')
                    self.assertFalse(sidebar.is_deleted)
                    self.assertFalse(search.is_deleted)
                    self.assertEqual(search.value, '任务')
                    self.assertEqual(category.value, 'favorites')
                    self.assertEqual(self.elements(client, 'tw-task-nav-card'), cards)
                    self.assertEqual([card for card in cards[0].parent_slot.children
                                      if 'tw-task-nav-card' in card._classes], ordered_cards)
                    self.assertFalse(next(card for card in cards if any(getattr(e, 'text', None) == '其他'
                                                                       for e in card.descendants())).visible)
                    selected = self.elements(client, 'tw-selected')
                    self.assertEqual(len(selected), 1)
                    self.assertTrue(any(getattr(e, 'text', None) == task['name'] for e in selected[0].descendants()))
                    heading = self.elements(client, 'tw-task-heading')[0]
                    self.assertTrue(any(getattr(e, 'text', None) == task['name'] for e in heading.descendants()))
                    self.assertEqual(bench.task_id, task['task_id'])
        self.run_workspace(scenario)

    def test_workspace_actions_have_one_entry_for_each_destination(self):
        async def scenario(app, bench, tasks, client):
            buttons = [e.text for e in client.elements.values() if isinstance(e, ui.button)]
            menus = [child._text for e in client.elements.values() if isinstance(e, ui.menu_item) for child in e.descendants()]
            self.assertNotIn('编辑步骤', buttons)
            self.assertNotIn('调试历史', menus)
            self.assertNotIn('编辑变量', buttons)
            self.assertNotIn('编辑', buttons)
            self.assertEqual(menus.count('任务配置') + buttons.count('任务配置'), 1)
            self.assertIn('新建执行', buttons)
        self.run_workspace(scenario)

    def test_copy_preserves_detail_and_editor_draft(self):
        async def scenario(app, bench, tasks, client):
            step = app.repositories.steps.save_step(tasks[0]['task_id'], {
                'name': '原步骤', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            await bench.navigate('editor', step_id=step['step_id'])
            controls = bench.edit_controls
            controls['name'].value = '未保存草稿'
            cards = self.elements(client, 'tw-task-nav-card')
            await bench.tasks_page.copy_task(tasks[0])
            self.assertIs(bench.edit_controls, controls)
            self.assertFalse(controls['name'].is_deleted)
            self.assertEqual(controls['name'].value, '未保存草稿')
            self.assertTrue(all(not card.is_deleted for card in cards))
            self.assertEqual(len(self.elements(client, 'tw-task-nav-card')), 4)
            self.assertEqual(app.repositories.steps.step(step['step_id'])['name'], '原步骤')
        self.run_workspace(scenario)

    def test_late_task_detail_does_not_replace_new_selection(self):
        async def scenario(app, bench, tasks, client):
            original = bench.controller.call
            entered, release = asyncio.Event(), asyncio.Event()
            async def delayed(operation, **params):
                if operation == 'task.get' and params.get('task_id') == tasks[1]['task_id']:
                    entered.set()
                    await release.wait()
                return await original(operation, **params)
            bench.controller.call = delayed
            sidebar = self.elements(client, 'tw-task-sidebar')[0]
            pending = asyncio.create_task(bench.tasks_page.select_task(tasks[1]))
            await entered.wait()
            await bench.tasks_page.select_task(tasks[0])
            release.set()
            await pending
            self.assertFalse(sidebar.is_deleted)
            self.assertEqual(bench.task_id, tasks[0]['task_id'])
            heading = self.elements(client, 'tw-task-heading')[0]
            self.assertTrue(any(getattr(e, 'text', None) == tasks[0]['name'] for e in heading.descendants()))
            self.assertEqual(len(self.elements(client, 'tw-task-detail')), 1)
        self.run_workspace(scenario)

    def test_steps_config_and_structural_refresh_keep_the_sidebar(self):
        async def scenario(app, bench, tasks, client):
            sidebar = self.elements(client, 'tw-task-sidebar')[0]
            cards = self.elements(client, 'tw-task-nav-card')
            search = next(e for e in sidebar.descendants() if isinstance(e, ui.input))
            search.value = '任务'
            await bench.tasks_page.select_workspace_tab('steps', bench.tasks_page._workspace_tabs)
            self.assertFalse(sidebar.is_deleted)
            self.assertEqual(bench.page, 'editor')
            await bench.create_first_step_from_workspace(tasks[0]['task_id'])
            self.assertFalse(sidebar.is_deleted)
            self.assertIsNotNone(bench.step_id)
            callbacks = {}
            def button(title, callback, **kwargs):
                callbacks[title] = callback
                return ui.button(title, on_click=callback)
            bench.tasks_page.button = button
            await bench.tasks_page.task_dialog(tasks[0])
            name = next(e for e in client.elements.values() if isinstance(e, ui.input) and e.label == '任务名称')
            name.value = '任务改名'
            with patch('taskweave.desktop.workbench.ui.notify'):
                await callbacks['保存']()
            self.assertFalse(sidebar.is_deleted)
            self.assertEqual(search.value, '任务')
            self.assertEqual(self.elements(client, 'tw-task-nav-card'), cards)
            self.assertEqual(app.repositories.tasks.task(tasks[0]['task_id'])['name'], '任务改名')
            self.assertEqual(bench.tasks_page.workspace_tab, 'steps')
        self.run_workspace(scenario)

    def test_cancelled_dirty_task_switch_preserves_controls_and_selection(self):
        class ChoiceDialog:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def __await__(self):
                async def result(): return 'stay'
                return result().__await__()
        async def scenario(app, bench, tasks, client):
            step = app.repositories.steps.save_step(tasks[0]['task_id'], {
                'name': '原步骤', 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)\n'})
            await bench.navigate('editor', step_id=step['step_id'])
            controls = bench.edit_controls
            controls['name'].value = '仍在编辑'
            sidebar = self.elements(client, 'tw-task-sidebar')[0]
            generation = bench.page_generation
            with patch('taskweave.desktop.workbench.ui') as fake_ui:
                fake_ui.dialog.return_value = ChoiceDialog()
                self.assertFalse(await bench.tasks_page.select_task(tasks[1]))
            self.assertEqual(bench.task_id, tasks[0]['task_id'])
            self.assertEqual(bench.page_generation, generation)
            self.assertIs(bench.edit_controls, controls)
            self.assertFalse(sidebar.is_deleted)
            self.assertEqual(controls['name'].value, '仍在编辑')
        self.run_workspace(scenario)

    def test_copy_completion_after_navigation_does_not_repaint_destination(self):
        async def scenario(app, bench, tasks, client):
            original = bench.controller.call
            entered, release = asyncio.Event(), asyncio.Event()
            async def delayed(operation, **params):
                if operation == 'task.copy':
                    entered.set()
                    await release.wait()
                return await original(operation, **params)
            bench.controller.call = delayed
            copying = asyncio.create_task(bench.tasks_page.copy_task(tasks[0]))
            await entered.wait()
            await bench.navigate('home')
            heading = self.elements(client, 'tw-home-heading')[0]
            generation = bench.page_generation
            release.set()
            await copying
            self.assertEqual(bench.page_generation, generation)
            self.assertFalse(heading.is_deleted)
        self.run_workspace(scenario)

    def test_deleted_current_task_keeps_sidebar_and_selects_remaining_task(self):
        async def scenario(app, bench, tasks, client):
            sidebar = self.elements(client, 'tw-task-sidebar')[0]
            search = next(e for e in sidebar.descendants() if isinstance(e, ui.input))
            search.value = '任务'
            surviving_cards = [card for card in self.elements(client, 'tw-task-nav-card')
                               if not any(getattr(e, 'text', None) == tasks[0]['name'] for e in card.descendants())]
            app.dispatch('task.delete', {'task_id': tasks[0]['task_id']})
            await bench._on_task_deleted(tasks[0]['task_id'])
            await bench.paint()
            self.assertFalse(sidebar.is_deleted)
            self.assertEqual(search.value, '任务')
            self.assertTrue(all(not card.is_deleted for card in surviving_cards))
            self.assertIn(bench.task_id, {task['task_id'] for task in tasks[1:]})
            self.assertEqual(len(self.elements(client, 'tw-task-nav-card')), 2)
            for task in tasks[1:]:
                app.dispatch('task.delete', {'task_id': task['task_id']})
                await bench._on_task_deleted(task['task_id'])
            await bench.paint()
            self.assertFalse(sidebar.is_deleted)
            self.assertIsNone(bench.task_id)
            self.assertEqual(bench.page, 'tasks')
            self.assertEqual(self.elements(client, 'tw-task-nav-card'), [])
            self.assertIn('暂无任务，请新建任务。', [getattr(e, 'text', None) for e in client.elements.values()])
        self.run_workspace(scenario)
