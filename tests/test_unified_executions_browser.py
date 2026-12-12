"""Real local browser: formal launch, nested children, isolated debug, scoped deletion."""
import importlib.util
import json
import re
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from taskweave.application.service import Application


@unittest.skipUnless(importlib.util.find_spec('playwright'), 'Playwright is not installed')
class UnifiedExecutionsBrowserTests(unittest.TestCase):
    def test_single_step_controls_in_execution_summary(self):
        from playwright.sync_api import sync_playwright, expect

        with tempfile.TemporaryDirectory(prefix='taskweave-single-step-browser-') as home:
            with Application(home) as app:
                task = app.tasks.create('单步模式验收')['task_id']
                for index in range(4):
                    step = app.steps.save(task, {
                        'name': f'步骤 {index + 1}',
                        'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={})',
                        'delay_after_previous_seconds': 4 if index == 2 else 0,
                    })
                    app.steps.confirm_manual(step['step_id'], step['content_hash'])
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1', 0))
                port = reservation.getsockname()[1]
            log_path = Path(home) / 'browser.log'
            with log_path.open('w') as log:
                process = subprocess.Popen([sys.executable, '-m', 'taskweave', '--home', home,
                    'workbench', '--browser', '--port', str(port)], stdout=log, stderr=log)
                try:
                    url = None
                    deadline = time.monotonic() + 30
                    while not url and time.monotonic() < deadline and process.poll() is None:
                        for line in log_path.read_text().splitlines():
                            if line.startswith('{"url":'):
                                url = json.loads(line)['url']
                        time.sleep(.1)
                    self.assertIsNotNone(url, log_path.read_text())
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True, channel='chromium')
                        page = browser.new_page(viewport={'width': 1280, 'height': 920})
                        page.goto(url)
                        page.get_by_role('button', name='执行', exact=True).click()
                        page.locator('.tw-executions-toolbar').get_by_role('button', name='新建执行', exact=True).click()
                        dialog = page.get_by_role('dialog')
                        dialog.get_by_role('checkbox', name='单步模式').click()
                        dialog.get_by_role('button', name='创建并执行', exact=True).click()
                        summary = page.locator('.tw-run-summary-card')
                        progress = page.locator('.tw-run-progress-card')
                        mode = summary.get_by_role('checkbox', name='单步模式')
                        next_step = summary.get_by_role('button', name='下一步', exact=True)
                        expect(summary.get_by_text('已暂停', exact=True)).to_be_visible()
                        expect(mode).to_have_attribute('aria-checked', 'true')
                        expect(progress.get_by_text('已完成 1/4 步', exact=True)).to_be_visible()
                        self.assertLess(mode.bounding_box()['x'], next_step.bounding_box()['x'])
                        page.get_by_role('tab', name='日志', exact=True).click()
                        next_step.click()
                        page.get_by_role('tab', name='执行进度', exact=True).click()
                        expect(progress.get_by_text('已完成 2/4 步', exact=True)).to_be_visible()
                        expect(next_step).to_be_enabled()
                        mode.click()
                        expect(next_step).to_have_count(0)
                        expect(summary.get_by_text('已暂停', exact=True)).to_be_visible()
                        summary.get_by_role('button', name='继续执行', exact=True).click()
                        expect(summary.get_by_text('执行中', exact=True)).to_be_visible()
                        mode.click()
                        expect(next_step).to_be_visible()
                        expect(next_step).to_be_disabled()
                        expect(summary.get_by_text('已暂停', exact=True)).to_be_visible(timeout=10000)
                        expect(progress.get_by_text('已完成 3/4 步', exact=True)).to_be_visible()
                        next_step.click()
                        expect(summary.get_by_text('成功', exact=True)).to_be_visible()
                        expect(next_step).to_have_count(0)
                        browser.close()
                finally:
                    process.terminate()
                    process.wait(timeout=10)

    def test_formal_and_debug_combinations_have_separate_records_and_controls(self):
        from playwright.sync_api import sync_playwright, expect
        with tempfile.TemporaryDirectory(prefix='taskweave-unified-browser-') as home:
            with Application(home) as app:
                task = app.tasks.create('Nested task')['task_id']
                step = app.steps.save(task, {'name': 'Return business result',
                    'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={"checked": True})'})
                app.steps.confirm_manual(step['step_id'], step['content_hash'])
                def group(key, *children):
                    return {'id': key, 'kind': 'sequence', 'children': list(children)}

                def action(key):
                    return {'id': key, 'kind': 'action', 'step_id': key}

                loop = {'id': 'repeat', 'kind': 'foreach', 'name': '列表遍历', 'items': {'literal': [1, 2]},
                        'body': group('loop-body', action('first'))}
                choice = {'id': 'choice', 'kind': 'if', 'name': '条件分支', 'cases': [
                    {'id': 'matched', 'name': '分支 1', 'condition': {'op': 'eq', 'left': {'literal': 1}, 'right': {'literal': 1}},
                     'body': group('chosen', loop)}],
                    'default': {'id': 'fallback', 'name': '否则', 'body': group('otherwise', action('skipped'))}}
                definition = app.sequences.save('Browser combination', [
                    {'node_id': key, 'task_id': task, 'environment_id': None,
                     'inputs': {}, 'step_inputs': {}} for key in ('first', 'skipped', 'second')], {},
                    flow={'version': 2, 'root': group('root', choice, action('second'))})
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1', 0))
                port = reservation.getsockname()[1]
            log_path = Path(home) / 'browser.log'
            with log_path.open('w') as log:
                process = subprocess.Popen([sys.executable, '-m', 'taskweave', '--home', home,
                    'workbench', '--browser', '--port', str(port)], stdout=log, stderr=log)
                try:
                    url = None
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline and not url:
                        for line in log_path.read_text().splitlines():
                            if line.startswith('{"url":'):
                                url = json.loads(line)['url']
                        if process.poll() is not None:
                            self.fail(log_path.read_text())
                        time.sleep(.1)
                    self.assertIsNotNone(url, log_path.read_text())
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True, channel='chromium')
                        try:
                            page = browser.new_page(viewport={'width': 1440, 'height': 1000})
                            page.set_default_timeout(10000)
                            errors = []
                            page.on('pageerror', lambda exc: errors.append(str(exc)))
                            page.goto(url)
                            page.get_by_role('button', name='新建执行', exact=True).first.click()
                            page.get_by_label('选择任务', exact=True).click()
                            page.get_by_role('option', name='任务组合 · Browser combination', exact=True).click()
                            page.get_by_role('button', name='执行整个组合', exact=True).click()
                            expect(page.locator('.tw-sequence-execution-detail').get_by_text('状态：成功', exact=True)).to_be_visible(timeout=20000)
                            expect(page.locator('.tw-run-card')).to_have_count(1)
                            canvas = page.locator('.tw-sequence-execution-detail .tw-flow-canvas')
                            expect(canvas.locator('.tw-run-flow-node.is-succeeded')).to_have_count(2)
                            expect(canvas.locator('[data-node-id="skipped"]')).to_have_class(
                                re.compile(r'\bis-path-skipped\b'))
                            first = canvas.locator('[data-node-id="first"]')
                            first.get_by_role('button', name='查看各次调用').click()
                            calls = page.get_by_role('dialog')
                            expect(calls.get_by_text('遍历列表 1 · 第 2 轮 · 成功', exact=True)).to_be_visible()
                            calls.get_by_role('button', name='关闭', exact=True).click()
                            page.get_by_text('全部轮次（汇总）', exact=True).click()
                            page.get_by_role('option', name='遍历列表 1 · 第 2 轮', exact=True).click()
                            first.get_by_role('button', name='查看执行').click()
                            child = page.get_by_role('dialog').filter(has=page.get_by_text('任务执行', exact=True))
                            expect(child.get_by_text('Nested task', exact=True)).to_be_visible()
                            with sqlite3.connect(Path(home) / 'taskweave.db') as db:
                                second_round_run, = db.execute(
                                    'SELECT run_id FROM sequence_instances WHERE execution_path=?',
                                    ('/root/choice/matched/chosen/repeat/1/loop-body/first',)).fetchone()
                            expect(child.get_by_text(f'#{second_round_run[:8]} · 默认环境', exact=True)).to_be_visible()
                            expect(child.locator('.tw-flow-canvas .tw-run-flow-node.is-succeeded')).to_have_count(1)
                            child.locator('.tw-flow-canvas').get_by_role('button', name='查看结果', exact=True).click()
                            expect(page.get_by_role('dialog').get_by_text('Return business result · 运行结果')).to_be_visible()
                            page.get_by_role('dialog').filter(has_text='Return business result · 运行结果').get_by_role(
                                'button', name='关闭', exact=True).click()
                            child.get_by_role('button', name='关闭', exact=True).click()
                            page.get_by_role('button', name='任务组合', exact=True).click()
                            page.get_by_role('button', name='Browser combination', exact=True).click()
                            expect(page.get_by_role('button', name='调试组合', exact=True)).to_be_visible()
                            expect(page.get_by_role('button', name='执行组合', exact=True)).to_have_count(0)
                            page.get_by_role('button', name='调试组合', exact=True).click()
                            page.get_by_role('button', name='开始调试', exact=True).click()
                            expect(page.locator('.tw-sequence-execution-detail').get_by_text('状态：成功', exact=True)).to_be_visible(timeout=20000)
                            with sqlite3.connect(Path(home) / 'taskweave.db') as db:
                                modes = [json.loads(row[0]).get('mode', 'EXECUTION') for row in db.execute('SELECT snapshot_json FROM sequence_runs')]
                                self.assertCountEqual(modes, ['EXECUTION', 'TRIAL'])
                                self.assertEqual(db.execute("SELECT count(*) FROM task_runs WHERE mode='EXECUTION'").fetchone()[0], 3)
                                self.assertEqual(db.execute("SELECT count(*) FROM task_runs WHERE mode='TRIAL'").fetchone()[0], 3)
                            page.get_by_role('button', name='执行', exact=True).click()
                            expect(page.locator('.tw-run-card')).to_have_count(1)
                            page.get_by_role('button', name='删除执行', exact=True).click()
                            page.get_by_role('button', name='确认删除执行', exact=True).click()
                            expect(page.locator('.tw-run-card')).to_have_count(0)
                            page.get_by_role('button', name='新建执行', exact=True).click()
                            page.get_by_label('选择任务', exact=True).click()
                            page.get_by_role('option', name='任务组合 · Browser combination', exact=True).click()
                            page.get_by_role('button', name='执行整个组合', exact=True).click()
                            expect(page.locator('.tw-sequence-execution-detail').get_by_text('状态：成功', exact=True)).to_be_visible(timeout=20000)
                            page.get_by_role('button', name='新建执行', exact=True).click()
                            page.get_by_label('选择任务', exact=True).click()
                            page.get_by_role('option', name='Nested task', exact=True).click()
                            page.get_by_role('button', name='创建并执行', exact=True).click()
                            expect(page.locator('.tw-run-card')).to_have_count(2)
                            task_row = page.locator('.tw-run-card').filter(has_text='Nested task')
                            expect(task_row.get_by_text('成功', exact=True)).to_be_visible(timeout=20000)
                            page.get_by_role('button', name='批量删除', exact=True).click()
                            checkbox = task_row.get_by_role('checkbox', name=re.compile(r'^选择 Nested task · #'))
                            checkbox.focus()
                            checkbox.press('Space')
                            expect(checkbox).to_have_attribute('aria-checked', 'true')
                            page.get_by_role('button', name='全选已加载', exact=True).click()
                            page.get_by_role('button', name='删除所选', exact=True).click()
                            batch = page.get_by_role('dialog').filter(has_text='删除 2 条执行记录？')
                            expect(batch.get_by_role('listitem')).to_have_count(2)
                            batch.get_by_role('button', name='确认批量删除', exact=True).click()
                            expect(page.locator('.tw-run-card')).to_have_count(0)
                            expect(page.get_by_text('已删除 2 条', exact=True)).to_be_visible()
                            with sqlite3.connect(Path(home) / 'taskweave.db') as db:
                                self.assertEqual(db.execute('SELECT count(*) FROM task_sequences WHERE sequence_id=?', (definition['sequence_id'],)).fetchone()[0], 1)
                                self.assertEqual(db.execute("SELECT count(*) FROM task_runs WHERE mode='EXECUTION'").fetchone()[0], 0)
                                self.assertEqual(db.execute("SELECT count(*) FROM task_runs WHERE mode='TRIAL'").fetchone()[0], 3)
                            self.assertFalse(errors, errors)
                        finally:
                            browser.close()
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)
