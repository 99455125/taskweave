"""Real page controls retain their directory and draft during local changes."""

import asyncio
from copy import deepcopy
import inspect
import tempfile
import unittest
from unittest.mock import AsyncMock

from nicegui import ui
from nicegui.client import Client
from nicegui.page import page

from taskweave.application.service import Application
from taskweave.core.validation import TaskError
from taskweave.desktop.controller import DesktopController
from taskweave.desktop.pages.environments import EnvironmentPage
from taskweave.desktop.pages.planning import PlanningPage
from taskweave.desktop.pages.plugins import PluginsPage
from taskweave.desktop.state import PlanningPageState


def button(title, callback, **_kwargs):
    return ui.button(title).on('click', lambda _: callback())


async def click(control):
    with control.client:
        handler = next(event.handler for event in control._event_listeners.values() if event.type == 'click')
        result = handler(None)
        if inspect.isawaitable(result):
            return await result


def field(root, label):
    return next(item for item in root.descendants() if getattr(item, 'label', '') == label)


def control(root, text):
    return next(item for item in root.descendants() if isinstance(item, ui.button) and item.text == text)


def styled(root, name):
    return next(item for item in root.descendants() if name in item.classes)


class PluginController:
    def __init__(self):
        self.installed = [{'id': 'plugin_a', 'enabled': True}, {'id': 'plugin_b', 'enabled': True}]

    async def call(self, operation, **params):
        if operation == 'plugin.list':
            return deepcopy(self.installed)
        if operation == 'plugin.configure':
            item = next(item for item in self.installed if item['id'] == params['plugin_id'])
            item['enabled'] = params['enabled']
            return {'plugin_id': item['id'], 'enabled': item['enabled']}
        if operation == 'capabilities':
            enabled = [item['id'] for item in self.installed if item['enabled']]
            return {'versions': {name: '1.0' for name in enabled}, 'load_errors': {},
                    'actions': [], 'tools': [], 'manifests': {name: {} for name in enabled}}
        raise AssertionError(operation)

    def plugin_contributions(self, _capabilities):
        return []


class CatalogPageUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = tempfile.TemporaryDirectory(prefix='taskweave-catalog-update-')
        self.application = Application(self.home.name)
        self.client = Client(page('/catalog-page-updates'))

    async def asyncTearDown(self):
        self.client.delete()
        self.application.close()
        self.home.cleanup()

    async def mount(self, factory):
        with self.client:
            root = ui.column()
            async def repaint():
                root.clear()
                with root:
                    await subject.render()
            subject = factory(repaint)
            await repaint()
        return root, subject

    async def decide(self, action, label):
        pending = asyncio.create_task(click(action))
        async def answer():
            while not pending.done():
                dialogs = [item for item in self.client.elements.values() if isinstance(item, ui.dialog) and item.value]
                if dialogs:
                    await click(control(dialogs[-1], label))
                    break
                await asyncio.sleep(.001)
            return await pending
        try:
            return await asyncio.wait_for(answer(), 2)
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_plan_selection_and_copy_keep_directory_filter_and_nodes(self):
        app = self.application
        first = app.dispatch('plan.create', {'name': 'match first'})
        second = app.dispatch('plan.create', {'name': 'match second'})
        for item in (first, second):
            app.dispatch('organization.metadata.set', {'entity': 'plan', 'entity_id': item['plan_id'], 'is_favorite': True, 'category_id': None})
        with self.client:
            root, subject = await self.mount(lambda repaint: PlanningPage(
                DesktopController(app), PlanningPageState(plan_id=first['plan_id']),
                button, repaint, AsyncMock(), AsyncMock()))
            search, category = field(root, '搜索规划'), field(root, '分类筛选')
            search.value, category.value = 'match', 'favorites'
            sidebar, detail = styled(root, 'tw-list-sidebar'), styled(root, 'tw-content')
            cards = [item for item in root.descendants() if 'tw-plan-list-card' in item.classes]
            target = next(item for item in cards if any(getattr(child, 'text', '') == 'match second' for child in item.descendants()))
            await click(target)
            self.assertFalse(sidebar.is_deleted, 'selection must retain the directory container')
            self.assertFalse(detail.is_deleted, 'selection must retain the detail container')
            self.assertTrue(all(not card.is_deleted for card in cards), 'selection must retain directory rows')
            self.assertEqual(field(root, '规划名称').value, 'match second')
            self.assertEqual(category.value, 'favorites')
            await click(control(root, '复制规划'))
            self.assertFalse(sidebar.is_deleted)
            self.assertEqual(search.value, 'match')
            self.assertEqual(subject.state.search, 'match')
            self.assertEqual(category.value, 'favorites')
            self.assertNotEqual(subject.state.plan_id, second['plan_id'])

    async def test_environment_selection_and_save_keep_directory_and_live_form(self):
        app = self.application
        first = app.dispatch('environment.save', {'name': 'match first', 'public_config': {}})
        second = app.dispatch('environment.save', {'name': 'match second', 'public_config': {}})
        with self.client:
            root, subject = await self.mount(lambda repaint: EnvironmentPage(
                DesktopController(app), button, repaint, AsyncMock()))
            search = field(root, '搜索环境')
            search.value = 'match'
            sidebar, detail = styled(root, 'tw-list-sidebar'), styled(root, 'tw-environment-detail')
            rows = [item for item in root.descendants() if 'tw-environment-list-item' in item.classes]
            await click(control(root, 'match second'))
            self.assertFalse(sidebar.is_deleted, 'switching must retain the directory')
            self.assertFalse(detail.is_deleted)
            self.assertTrue(all(not row.is_deleted for row in rows))
            self.assertEqual(subject.selected_environment_id, second['environment_id'])
            name = field(root, '环境名称')
            name.value = 'match renamed'
            await click(control(root, '保存环境'))
            self.assertFalse(name.is_deleted, 'saving must retain the focused input and draft')
            self.assertEqual(field(root, '环境名称').value, 'match renamed')
            self.assertEqual(control(root, 'match renamed').text, 'match renamed')
            self.assertEqual(search.value, 'match')
            self.assertFalse(subject.interaction.draft.dirty)

    async def test_plugin_selection_and_toggle_keep_directory_and_filters(self):
        with self.client:
            root, subject = await self.mount(lambda repaint: PluginsPage(PluginController(), button, repaint))
            search, status = field(root, '搜索插件'), field(root, '启用状态')
            search.value, status.value = 'plugin', 'enabled'
            sidebar, detail = styled(root, 'tw-list-sidebar'), styled(root, 'tw-plugin-detail')
            first, second = control(root, 'plugin_a'), control(root, 'plugin_b')
            await click(second)
            self.assertFalse(first.is_deleted, 'selection must update rows in place')
            self.assertFalse(second.is_deleted)
            self.assertEqual(subject.selected_plugin_id, 'plugin_b')
            await click(control(root, '停用'))
            self.assertFalse(sidebar.is_deleted, 'toggle must preserve filters and directory container')
            self.assertFalse(detail.is_deleted)
            self.assertFalse(first.is_deleted)
            self.assertEqual(search.value, 'plugin')
            self.assertEqual(status.value, 'enabled')
            self.assertEqual(subject.selected_plugin_id, 'plugin_a')
            self.assertTrue(any(getattr(item, 'text', '') == 'plugin_a' for item in detail.descendants()))

    async def test_plan_late_detail_cannot_replace_a_new_selection(self):
        plans = [self.application.dispatch('plan.create', {'name': name}) for name in ('first', 'second', 'third')]
        controller = DesktopController(self.application)
        original_call = controller.call
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(operation, **params):
            if operation == 'plan.get' and params['plan_id'] == plans[1]['plan_id']:
                entered.set()
                await release.wait()
            return await original_call(operation, **params)
        controller.call = delayed
        with self.client:
            root, subject = await self.mount(lambda repaint: PlanningPage(controller,
                PlanningPageState(plan_id=plans[0]['plan_id']), button, repaint, AsyncMock(), AsyncMock()))
            cards = {next(item.text for item in card.descendants() if 'tw-plan-list-name' in item.classes): card
                     for card in root.descendants() if 'tw-plan-list-card' in card.classes}
            pending = asyncio.create_task(click(cards['second']))
            await asyncio.wait_for(entered.wait(), 2)
            try:
                await click(cards['third'])
                name = field(root, '规划名称')
                name.value = 'third draft'
            finally:
                release.set()
                await pending
            self.assertEqual(subject.state.plan_id, plans[2]['plan_id'])
            self.assertFalse(name.is_deleted)
            self.assertEqual(name.value, 'third draft')
            self.assertEqual(styled(root, 'tw-detail-title').text, 'third')

    async def test_plan_failed_leave_save_retains_draft_and_create_delete_keep_filter(self):
        first = self.application.dispatch('plan.create', {'name': 'first'})
        second = self.application.dispatch('plan.create', {'name': 'second'})
        controller = DesktopController(self.application)
        with self.client:
            root, subject = await self.mount(lambda repaint: PlanningPage(controller,
                PlanningPageState(plan_id=first['plan_id']), button, repaint, AsyncMock(), AsyncMock()))
            name = field(root, '规划名称')
            name.value = 'draft first'
            call = controller.call
            async def failed(operation, **params):
                if operation == 'plan.update':
                    raise TaskError('PLAN_REVISION_CONFLICT', 'save conflict')
                return await call(operation, **params)
            controller.call = failed
            target = next(item for item in root.descendants() if 'tw-plan-list-card' in item.classes
                          and any(getattr(child, 'text', '') == 'second' for child in item.descendants()))
            with self.assertRaisesRegex(TaskError, 'save conflict'):
                await click(target)
            self.assertFalse(name.is_deleted)
            self.assertEqual(name.value, 'draft first')
            self.assertEqual(subject.state.plan_id, first['plan_id'])
            controller.call = call
            sidebar, detail = styled(root, 'tw-list-sidebar'), styled(root, 'tw-content')
            search, category = field(root, '搜索规划'), field(root, '分类筛选')
            search.value, category.value = 'first', 'favorites'
            await click(control(root, '新建'))
            created = subject.state.plan_id
            self.assertEqual(field(root, '规划名称').value, '新规划')
            await self.decide(control(root, '删除规划'), '确认删除')
            self.assertNotIn(created, {item['plan_id'] for item in self.application.dispatch('plan.list', {})})
            self.assertFalse(sidebar.is_deleted)
            self.assertFalse(detail.is_deleted)
            self.assertEqual(search.value, 'first')
            self.assertEqual(category.value, 'favorites')
            self.assertEqual(self.application.planning.get(first['plan_id'])['name'], 'draft first')

    async def test_environment_save_retains_edits_typed_during_request(self):
        self.application.dispatch('environment.save', {'name': 'original', 'public_config': {}})
        controller = DesktopController(self.application)
        with self.client:
            root, subject = await self.mount(lambda repaint: EnvironmentPage(controller, button, repaint, AsyncMock()))
            name = field(root, '环境名称')
            name.value = 'saved name'
            entered, release = asyncio.Event(), asyncio.Event()
            call = controller.call
            async def delayed(operation, **params):
                if operation == 'environment.save':
                    entered.set()
                    await release.wait()
                return await call(operation, **params)
            controller.call = delayed
            pending = asyncio.create_task(click(control(root, '保存环境')))
            await asyncio.wait_for(entered.wait(), 2)
            name.value = 'newer draft'
            release.set()
            await pending
            self.assertFalse(name.is_deleted)
            self.assertEqual(name.value, 'newer draft')
            self.assertTrue(subject.interaction.draft.dirty)
            self.assertEqual(control(root, 'saved name').text, 'saved name')
            self.assertEqual(self.application.dispatch('environment.list', {})[0]['name'], 'saved name')

    async def test_environment_late_selection_and_create_delete_retain_directory(self):
        records = [self.application.dispatch('environment.save', {'name': name, 'public_config': {}})
                   for name in ('first', 'second', 'third')]
        controller = DesktopController(self.application)
        with self.client:
            root, subject = await self.mount(lambda repaint: EnvironmentPage(controller, button, repaint, AsyncMock()))
            sidebar, detail = styled(root, 'tw-list-sidebar'), styled(root, 'tw-environment-detail')
            search = field(root, '搜索环境')
            entered, release = asyncio.Event(), asyncio.Event()
            call = controller.call
            async def delayed(operation, **params):
                if operation == 'environment.list' and not entered.is_set():
                    entered.set()
                    await release.wait()
                return await call(operation, **params)
            controller.call = delayed
            pending = asyncio.create_task(click(control(root, 'second')))
            await asyncio.wait_for(entered.wait(), 2)
            try:
                await click(control(root, 'third'))
                name = field(root, '环境名称')
                self.assertEqual(name.value, 'third')
            finally:
                release.set()
                await pending
            self.assertEqual(subject.selected_environment_id, records[2]['environment_id'])
            self.assertFalse(name.is_deleted)
            search.value = 'third'
            await click(control(root, '新建'))
            name = field(root, '环境名称')
            name.value = 'created'
            await click(control(root, '保存环境'))
            created = subject.selected_environment_id
            self.assertFalse(name.is_deleted)
            self.assertTrue(control(root, '删除环境').visible)
            await self.decide(control(root, '删除环境'), '确认删除环境')
            self.assertNotIn(created, {item['environment_id'] for item in self.application.dispatch('environment.list', {})})
            self.assertFalse(sidebar.is_deleted)
            self.assertFalse(detail.is_deleted)
            self.assertEqual(search.value, 'third')

    async def test_plugin_late_toggle_keeps_new_detail_and_failed_toggle_keeps_state(self):
        controller = PluginController()
        entered, release = asyncio.Event(), asyncio.Event()
        call = controller.call
        async def delayed(operation, **params):
            if operation == 'plugin.configure':
                entered.set()
                await release.wait()
            return await call(operation, **params)
        controller.call = delayed
        with self.client:
            root, subject = await self.mount(lambda repaint: PluginsPage(controller, button, repaint))
            pending = asyncio.create_task(click(control(root, '停用')))
            await asyncio.wait_for(entered.wait(), 2)
            try:
                await click(control(root, 'plugin_b'))
                heading = styled(root, 'tw-plugin-detail-heading')
            finally:
                release.set()
                await pending
            self.assertEqual(subject.selected_plugin_id, 'plugin_b')
            self.assertFalse(heading.is_deleted, 'an old plugin response must not rebuild the new detail')
            async def failed(operation, **params):
                if operation == 'plugin.configure':
                    raise TaskError('PLUGIN_CONFIGURATION_FAILED', 'toggle failed')
                return await call(operation, **params)
            controller.call = failed
            with self.assertRaisesRegex(TaskError, 'toggle failed'):
                await click(control(root, '停用'))
            self.assertFalse(heading.is_deleted)
            self.assertTrue(next(item for item in subject.selection.installed if item['id'] == 'plugin_b')['enabled'])
