"""Browser regression for directory scroll and focus in the three catalog pages."""

import importlib.util
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from taskweave.application.service import Application


def failure_log(path):
    return re.sub(r'([?&]access=)[^"&\s]+', r'\1<redacted>', path.read_text()[-10000:])


@unittest.skipUnless(importlib.util.find_spec('playwright'), 'Playwright is not installed')
class CatalogPagesBrowserTests(unittest.TestCase):
    def test_selection_and_save_keep_scroll_focus_and_filter_controls(self):
        from playwright.sync_api import sync_playwright, expect

        with tempfile.TemporaryDirectory(prefix='taskweave-catalog-browser-') as home:
            with Application(home) as app:
                for index in range(24):
                    plan = app.dispatch('plan.create', {'name': f'Plan {index:02}'})
                    app.dispatch('organization.metadata.set', {'entity': 'plan', 'entity_id': plan['plan_id'],
                                                               'is_favorite': True, 'category_id': None})
                    app.dispatch('environment.save', {'name': f'Environment {index:02}', 'public_config': {}})
                plugins = [item['id'] for item in app.dispatch('plugin.list', {})]
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1', 0))
                port = reservation.getsockname()[1]
            log_path = Path(home) / 'browser.log'
            with log_path.open('w') as log:
                process = subprocess.Popen([sys.executable, '-m', 'taskweave', '--home', home,
                    'workbench', '--browser', '--port', str(port)], stdout=log, stderr=log)
                try:
                    url = None
                    deadline = time.monotonic() + 35
                    while time.monotonic() < deadline and not url:
                        for line in log_path.read_text().splitlines():
                            if line.startswith('{"url":'):
                                url = json.loads(line)['url']
                        if process.poll() is not None:
                            self.fail(failure_log(log_path))
                        time.sleep(.1)
                    self.assertIsNotNone(url, failure_log(log_path))
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True, channel='chromium')
                        try:
                            page = browser.new_page(viewport={'width': 600, 'height': 950})
                            page.set_default_timeout(10000)
                            errors = []
                            page.on('pageerror', lambda error: errors.append(str(error)))
                            page.goto(url)
                            page.get_by_role('button', name='规划', exact=True).click()
                            search = page.get_by_label('搜索规划', exact=True)
                            search.fill('Plan')
                            page.get_by_label('分类筛选', exact=True).click()
                            page.get_by_role('option', name='仅收藏', exact=True).click()
                            target = page.locator('.tw-plan-list-card').filter(has_text='Plan 12')
                            target.scroll_into_view_if_needed()
                            target.focus()
                            sidebar = page.locator('.tw-list-sidebar').element_handle()
                            row = target.element_handle()
                            offset = sidebar.evaluate('(element) => element.scrollTop')
                            self.assertGreater(offset, 0)
                            target.press('Enter')
                            expect(page.get_by_label('规划名称', exact=True)).to_have_value('Plan 12')
                            self.assertTrue(sidebar.evaluate('(element) => element.isConnected'))
                            self.assertTrue(row.evaluate('(element) => element === document.activeElement'))
                            self.assertAlmostEqual(sidebar.evaluate('(element) => element.scrollTop'), offset, delta=2)
                            expect(search).to_have_value('Plan')
                            expect(page.get_by_label('分类筛选', exact=True)).to_have_value('仅收藏')
                            name = page.get_by_label('规划名称', exact=True)
                            name.fill('Plan renamed')
                            input_handle = name.element_handle()
                            page.get_by_role('button', name='保存', exact=True).dispatch_event('click')
                            expect(page.locator('.tw-detail-title')).to_have_text('Plan renamed')
                            self.assertTrue(input_handle.evaluate('(element) => element === document.activeElement'))

                            page.get_by_role('button', name='环境', exact=True).click()
                            search = page.get_by_label('搜索环境', exact=True)
                            search.fill('Environment')
                            target = page.get_by_role('button', name='Environment 12', exact=True)
                            target.scroll_into_view_if_needed()
                            target.focus()
                            sidebar = page.locator('.tw-list-sidebar').element_handle()
                            row = target.element_handle()
                            offset = sidebar.evaluate('(element) => element.scrollTop')
                            self.assertGreater(offset, 0)
                            target.press('Enter')
                            expect(page.get_by_label('环境名称', exact=True)).to_have_value('Environment 12')
                            self.assertTrue(sidebar.evaluate('(element) => element.isConnected'))
                            self.assertTrue(row.evaluate('(element) => element.isConnected'))
                            self.assertTrue(row.evaluate('(element) => element === document.activeElement'))
                            self.assertAlmostEqual(sidebar.evaluate('(element) => element.scrollTop'), offset, delta=2)
                            expect(search).to_have_value('Environment')
                            name = page.get_by_label('环境名称', exact=True)
                            name.fill('Environment renamed')
                            input_handle = name.element_handle()
                            page.get_by_role('button', name='保存环境', exact=True).dispatch_event('click')
                            expect(page.get_by_role('button', name='Environment renamed', exact=True)).to_be_attached()
                            self.assertTrue(input_handle.evaluate('(element) => element === document.activeElement'))

                            if len(plugins) >= 2:
                                page.get_by_role('button', name='插件', exact=True).click()
                                target = page.locator('.tw-list-sidebar').get_by_role('button', name=sorted(plugins)[-2], exact=True)
                                target.scroll_into_view_if_needed()
                                target.focus()
                                sidebar = page.locator('.tw-list-sidebar').element_handle()
                                row = target.element_handle()
                                offset = sidebar.evaluate('(element) => element.scrollTop')
                                target.press('Enter')
                                expect(page.locator('.tw-plugin-detail-heading')).to_contain_text(sorted(plugins)[-2])
                                self.assertTrue(row.evaluate('(element) => element.isConnected'))
                                self.assertTrue(row.evaluate('(element) => element === document.activeElement'))
                                self.assertAlmostEqual(sidebar.evaluate('(element) => element.scrollTop'), offset, delta=2)
                                search = page.get_by_label('搜索插件', exact=True)
                                search.fill(sorted(plugins)[-2])
                                expect(search).to_be_focused()
                                expect(page.locator('.tw-list-sidebar button:visible')).to_have_count(1)
                                toggle = page.locator('.tw-plugin-detail-heading').get_by_role('button')
                                next_action = '启用' if toggle.inner_text().strip() == '停用' else '停用'
                                toggle.dispatch_event('click')
                                expect(page.locator('.tw-plugin-detail-heading').get_by_role('button', name=next_action, exact=True)).to_be_visible()
                                self.assertTrue(sidebar.evaluate('(element) => element.isConnected'))
                                expect(search).to_have_value(sorted(plugins)[-2])
                                expect(search).to_be_focused()
                            self.assertFalse(errors, errors)
                        except Exception as exc:
                            raise AssertionError(failure_log(log_path)) from exc
                        finally:
                            browser.close()
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)
