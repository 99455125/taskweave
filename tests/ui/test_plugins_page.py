"""Plugin page interactions use controller and navigation callbacks."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from taskweave.desktop.pages.plugins import PluginsPage, filter_plugins


class PluginsPageTests(unittest.TestCase):
    def test_plugin_search_and_status_filters(self):
        plugins = [
            {"id": "playwright", "enabled": True},
            {"id": "ocr", "enabled": False},
        ]
        self.assertEqual(filter_plugins(plugins, "play", "all"), [plugins[0]])
        self.assertEqual(filter_plugins(plugins, "", "enabled"), [plugins[0]])
        self.assertEqual(filter_plugins(plugins, "", "disabled"), [plugins[1]])

    def test_toggle_refreshes_capabilities_without_rebuilding_directory(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page as route
        client = Client(route('/plugin-enable'))
        async def scenario():
            with client:
                controller = AsyncMock()
                catalog = {"versions": {}, "load_errors": {}, "actions": [], "tools": [], "manifests": {}}
                controller.call.side_effect = [
                    catalog, [{"id": "sample_plugin", "enabled": False}], {'enabled': True},
                    catalog | {"versions": {"sample_plugin": "1.0"}, "manifests": {"sample_plugin": {'name': 'sample_plugin'}}},
                    [{"id": "sample_plugin", "enabled": True}],
                ]
                callbacks = {}
                def button(title, callback, **kwargs):
                    callbacks[title] = callback
                    return ui.button(title, on_click=callback)
                controller.plugin_contributions = MagicMock(return_value=[])
                repaint = AsyncMock()
                subject = PluginsPage(controller, button, repaint)
                await subject.render()
                sidebar = next(el for el in client.elements.values() if 'tw-list-sidebar' in el.classes)
                search = next(el for el in client.elements.values() if getattr(el, 'label', '') == '搜索插件')
                await callbacks['启用']()
                self.assertFalse(sidebar.is_deleted)
                self.assertFalse(search.is_deleted)
                self.assertIn('停用', callbacks)
                self.assertTrue(any(getattr(el, 'text', '') == '正常加载' for el in client.elements.values()))
                self.assertTrue(subject.selection.installed[0]['enabled'])
                repaint.assert_not_awaited()
        try:
            asyncio.run(scenario())
        finally:
            client.delete()


if __name__ == "__main__":
    unittest.main()
