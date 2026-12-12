"""Browser acceptance for stable page regions during same-page interactions."""

from base64 import b64decode
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import urlopen
from uuid import uuid4
from zipfile import ZipFile

from taskweave.application.service import Application


SERVER = '''
import sys
from nicegui import ui, app as webapp
from taskweave.application.service import Application
from taskweave.desktop.components.step_ai import StepAIEditor
from taskweave.desktop.controller import DesktopController
from taskweave.desktop.theme import STYLE
from taskweave.desktop.workbench import Workbench
application = Application(sys.argv[1])
reads = []
class AuditController(DesktopController):
    async def call(self, operation, **params):
        if operation in {'run.list', 'sequence.run.list', 'run.get', 'result.read', 'run.events', 'run.events.page'}:
            reads.append([operation, params])
        return await super().call(operation, **params)
@webapp.get('/audit/reads')
def take_reads():
    recent = list(reads)
    reads.clear()
    return recent
@webapp.post('/audit/restore-other-run')
def restore_other_run():
    application.storage.execute("UPDATE task_runs SET status='READY' WHERE task_id IN (SELECT task_id FROM tasks WHERE name=?)", ('Audit other execution',))
    return True
@webapp.post('/audit/other-run-fails')
def fail_other_run():
    application.storage.execute("UPDATE task_runs SET status='FAILED' WHERE task_id IN (SELECT task_id FROM tasks WHERE name=?)", ('Audit other execution',))
    return {'updated': True}
@webapp.post('/audit/alert/{state}')
def set_alert(state: str):
    if state == 'fail':
        task = application.tasks.create('Progress alert example')
        step = application.steps.save(task['task_id'], {'name': 'Attention', 'step_content': 'async def run(ctx, inputs): pass'})
        application.confirm_step_manual(step['step_id'], step['content_hash'])
        run = application.create_run(task['task_id'])
        application.storage.execute("UPDATE task_runs SET status='FAILED' WHERE run_id=?", (run['run_id'],))
        return run['run_id']
    application.storage.execute("UPDATE task_runs SET status='CANCELLED' WHERE task_id IN (SELECT task_id FROM tasks WHERE name=?)", ('Progress alert example',))
    return True
@webapp.post('/audit/home-reviews')
def home_reviews():
    with application.storage.transaction():
        task_id = application.tasks.create('首页核对样本')['task_id']
        steps = [application.steps.save(task_id, {'name': name, 'step_content': 'async def run(ctx, inputs): pass'})
                 for name in ('步骤甲', '步骤乙')]
        for step in steps:
            application.confirm_step_manual(step['step_id'], step['content_hash'])
        rid = application.create_run(task_id)['run_id']
        store = application.runs.runs
        ids = [step['step_id'] for step in steps]
        for step in steps:
            aid = step['step_id']
            store.create_attempt(aid, task_id, rid, aid, step['content_hash'], '2026-11-01T00:00:00+00:00')
            store.mark_attempt_unknown(aid, 'WORKER_LOST', 'execute')
        store.set_run_status(rid, 'INTERRUPTED')
    return ids
@webapp.post('/audit/home-reviews/{attempt_id}')
def resolve_home_review(attempt_id: str):
    return application.runs.reconcile(attempt_id, 'not_completed', {}, 'review-' + attempt_id)
@ui.page('/')
async def index(initial: str = 'tasks'):
    workbench = Workbench(AuditController(application))
    await workbench.navigate(initial)
@ui.page('/audit/standalone-candidate')
def standalone_candidate():
    ui.add_css(STYLE)
    controller = AuditController(application)
    editor = StepAIEditor(controller, lambda label, callback, **_: ui.button(label, on_click=callback),
                          None, None, lambda: {'code': None}, lambda: 'step')
    body = 'async def run(ctx, inputs):\\n' + '    value = 0\\n' * 80
    async def show():
        await editor.present_content_candidate(
            {'step_content': body + '    return value\\n'},
            {'proposed_content': body.replace('value = 0', 'value = 1') + '    return "candidate-tail"\\n',
             'explanation': '候选代码说明。' * 22, 'diagnostics': []}, 'step', None)
    ui.button('查看候选', on_click=show)
ui.run(host='127.0.0.1', port=int(sys.argv[2]), show=False, reload=False)
'''


class UIRefreshBrowserTests(unittest.TestCase):
    def test_home_counts_step_reviews_and_updates_after_each_decision(self):
        from playwright.sync_api import expect
        self.page.goto(self.url + '?initial=home')
        cards = self.page.locator('.tw-home-stat')
        expect(cards).to_have_count(4)
        self.assertEqual(cards.locator('.tw-home-stat-label').all_text_contents(),
                         ['任务总数', '活跃执行', '今日执行', '待处理'])
        for text in ['本地任务', '当前可操作实例', '按本地日期统计', '需要人工核对']:
            expect(cards.get_by_text(text, exact=True)).to_have_count(0)
        counter = cards.last.locator('.tw-home-stat-value')
        expect(counter).to_have_text('0')
        self.page.request.get(self.url + 'audit/reads')
        response = self.page.request.post(self.url + 'audit/home-reviews')
        self.assertTrue(response.ok)
        first, second = response.json()
        expect(counter).to_have_text('2')
        expect(self.page.locator('.tw-home-pending')).to_have_count(2)
        self.assertTrue(self.page.request.post(self.url + 'audit/home-reviews/' + first).ok)
        expect(counter).to_have_text('1')
        expect(self.page.locator('.tw-home-pending')).to_contain_text('步骤乙')
        self.assertTrue(self.page.request.post(self.url + 'audit/home-reviews/' + second).ok)
        expect(counter).to_have_text('0')
        expect(self.page.locator('.tw-home-pending')).to_have_count(0)
        self.assertFalse(any(op == 'run.get' for op, _ in self.page.request.get(self.url + 'audit/reads').json()))
        self.assertEqual(self.errors, [])

    def test_execution_status_catches_up_after_socket_reconnect(self):
        from playwright.sync_api import expect
        self.page.goto(self.url + '?initial=executions')
        row = self.page.locator('.tw-run-list .tw-run-card').filter(has_text='Audit other execution')
        expect(row).to_contain_text('就绪')
        self.page.wait_for_function('window.socket?.connected && window.did_handshake')
        self.assertEqual(self.page.evaluate('window.socket.io.engine.transport.name'), 'websocket')
        self.page.evaluate('window.socket.disconnect(); true')
        self.addCleanup(self.page.request.post, self.url + 'audit/restore-other-run')
        self.assertTrue(self.page.request.post(self.url + 'audit/other-run-fails').ok)
        expect(row).to_contain_text('就绪')
        self.page.evaluate('window.socket.connect(); true')
        expect(row).to_contain_text('失败')
        self.assertEqual(self.errors, [])

    def test_cross_page_run_alert_opens_run_and_clears_after_resolution(self):
        from playwright.sync_api import expect
        self.page.goto(self.url)
        expect(self.page.locator('.tw-task-sidebar')).to_be_visible()
        badge = self.page.locator('.tw-run-attention')
        before = int(badge.text_content())
        response = self.page.request.post(self.url + 'audit/alert/fail')
        self.assertTrue(response.ok)
        alert = self.page.locator('.tw-run-alert')
        expect(alert).to_contain_text('Progress alert example · 失败')
        expect(badge).to_have_text(str(before + 1))
        alert.get_by_role('button', name='关闭').click()
        badge.click()
        expect(self.page.locator('.tw-task-sidebar')).to_be_visible()
        self.page.locator('.tw-run-attention-menu').get_by_text('Progress alert example · 失败', exact=False).click()
        expect(self.page.locator('.tw-executions-toolbar')).to_be_visible()
        expect(self.page.locator('.tw-run-list')).to_contain_text('Progress alert example')
        self.assertTrue(self.page.request.post(self.url + 'audit/alert/resolve').ok)
        expect(badge).to_have_text(str(before))
        self.assertEqual(self.errors, [])

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='taskweave-refresh-browser-')
        cls.addClassCleanup(cls.temporary.cleanup)
        home = cls.temporary.name
        with Application(home) as app:
            cls.debug_task_id = app.tasks.create('Debug draft version')['task_id']
            app.steps.save(cls.debug_task_id, {
                'name': 'Debug draft version',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={})\n',
            })
            tasks = []
            for index in range(24):
                task = app.tasks.create(f'Audit task {index:02d}')
                step = app.steps.save(task['task_id'], {
                    'name': f'Action {index:02d}',
                    'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={})\n',
                })
                app.confirm_step_manual(step['step_id'], step['content_hash'])
                app.organization.set_metadata('task', task['task_id'], True, None)
                tasks.append(task)
                plan = app.planning.create(f'Audit plan {index:02d}')
                app.organization.set_metadata('plan', plan['plan_id'], True, None)
                app.environments.save(f'Audit env {index:02d}', {})
            for index in range(3):
                app.sequences.save(f'Audit combination {index:02d}', [{
                    'node_id': 'only', 'task_id': tasks[index]['task_id'],
                    'environment_id': None, 'inputs': {}, 'step_inputs': {},
                }], {'type': 'object', 'properties': {}})
            run_task = app.tasks.create('Audit execution task')
            run_step = app.steps.save(run_task['task_id'], {'name': 'Return',
                'step_content': 'async def run(ctx, inputs):\n'
                                '    return ctx.result(data={"summary": "ok", "rows": [0] * 160 + ["result-tail"]})\n'})
            app.confirm_step_manual(run_step['step_id'], run_step['content_hash'])
            run_id = app.create_run(run_task['task_id'])['run_id']
            app.runs.start(run_id, str(uuid4()))
            assert app.runs.wait(run_id)['status'] == 'SUCCEEDED'
            # Attach a tiny local image to the real worker result, keeping the
            # renderer acceptance independent of optional browser plugins.
            data_ref = next(ref for ref in app.runs.get(run_id)['results'] if ref['locator'] == 'data')
            cls.data_result_id = data_ref['result_id']
            cls.image_result_id = str(uuid4())
            task_db = app.storage.task_path(run_task['task_id'])
            image_locator = f'artifacts/{run_id}/{data_ref["attempt_id"]}/capture'
            asset = task_db.parent / image_locator
            asset.parent.mkdir(parents=True, exist_ok=True)
            asset.write_bytes(b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l2sAAAAASUVORK5CYII='))
            views = [{'title': '数据摘要', 'renderer': 'core.json', 'pointer': '/summary'},
                     {'title': '完整列表', 'renderer': 'core.json', 'pointer': '/rows'},
                     {'title': '保存的截图', 'renderer': 'core.image', 'output': 'capture'}]
            with closing(sqlite3.connect(task_db)) as db:
                db.execute('INSERT OR REPLACE INTO step_outputs '
                           '(attempt_id,name,payload_json,run_id,step_id,created_at) VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)',
                           (data_ref['attempt_id'], '__views', json.dumps({'items': views}), run_id, run_step['step_id']))
                db.commit()
            app.storage.execute(
                'INSERT INTO result_refs(result_id,task_id,run_id,step_id,attempt_id,handler_id,kind,locator,media_type) '
                'VALUES (?,?,?,?,?,?,?,?,?)',
                (cls.image_result_id, run_task['task_id'], run_id, run_step['step_id'],
                 data_ref['attempt_id'], 'test.image', 'file', image_locator, 'image/png'))
            other_task = app.tasks.create('Audit other execution')
            other_step = app.steps.save(other_task['task_id'], {'name': 'Return',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={})\n'})
            app.confirm_step_manual(other_step['step_id'], other_step['content_hash'])
            other = app.create_run(other_task['task_id'])
            app.storage.execute("UPDATE task_runs SET started_at='2021-01-01' WHERE run_id=?", (other['run_id'],))
            paged_task = app.tasks.create('Paged history')['task_id']
            with app.storage.transaction() as db:
                db.executemany("INSERT INTO task_runs(run_id,task_id,mode,status,definition_hash,started_at) "
                    "VALUES (?,?,'EXECUTION','SUCCEEDED','test','2020-01-01')",
                    [(f'paged-run-{i:03d}', paged_task) for i in range(60)])
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        cls.url = f'http://127.0.0.1:{port}/'
        cls.log_path = Path(home) / 'browser-server.log'
        output = cls.log_path.open('w')
        cls.addClassCleanup(output.close)
        cls.process = subprocess.Popen(
            [sys.executable, '-c', SERVER, home, str(port)], stdout=output, stderr=output,
        )
        cls.addClassCleanup(cls.stop_server)
        deadline = time.monotonic() + 30
        while True:
            try:
                with urlopen(cls.url, timeout=1):
                    break
            except OSError:
                if cls.process.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(cls.log_path.read_text()[-5000:])
                time.sleep(.1)

    @classmethod
    def stop_server(cls):
        if cls.process.poll() is None:
            cls.process.terminate()
            try:
                cls.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.process.kill()
                cls.process.wait(timeout=10)

    def setUp(self):
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch(headless=True)
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page(viewport={'width': 1440, 'height': 850})
        self.errors = []
        self.page.on('pageerror', lambda error: self.errors.append(str(error)))

    def remember_sidebar(self, sidebar):
        sidebar.evaluate('(element) => { window.__auditSidebar = element; }')

    def assert_sidebar_kept(self, sidebar):
        self.assertTrue(sidebar.evaluate('(element) => element === window.__auditSidebar'))
        self.assertEqual(self.errors, [])

    def open_debug_editor(self, page, task_name):
        from playwright.sync_api import expect
        page.goto(self.url)
        page.locator('.tw-task-nav-card').filter(has_text=task_name).click()
        expect(page.locator('.tw-task-heading')).to_contain_text(task_name)
        page.get_by_role('tab', name='步骤管理', exact=True).click()
        page.get_by_role('tab', name='调试', exact=True).click()
        expect(page.get_by_role('button', name='调试此步骤', exact=True)).to_be_visible()

    def type_code_and_trigger_on_last_key(self, page, source, action):
        from playwright.sync_api import expect
        expect(action).not_to_have_attribute('aria-busy', 'true')
        editor = page.locator('.cm-content:visible')
        editor.click()
        editor.press('ControlOrMeta+A')
        page.keyboard.insert_text(source[:-1])
        # Activate on the final key in the browser, while CodeMirror still has focus.
        action.evaluate('button => document.addEventListener("keyup", () => button.click(), {once: true})')
        page.keyboard.press(source[-1])

    def test_trial_and_chat_repair_use_the_last_code_editor_keystroke(self):
        from playwright.sync_api import expect
        page = self.page
        task = 'Debug draft version'
        self.open_debug_editor(page, task)
        failed = 'async def run(ctx, inputs):\n    raise ValueError("test failure")\n# failed revision x'
        self.type_code_and_trigger_on_last_key(page, failed, page.get_by_role('button', name='调试此步骤', exact=True))
        expect(page.locator('.tw-debug-run-status')).to_have_text('所选调试记录：失败', timeout=30000)
        expect(page.locator('.tw-repair-evidence')).to_contain_text('失败依据')
        with closing(sqlite3.connect(Path(self.temporary.name) / 'taskweave.db')) as db:
            runs = db.execute("SELECT definition_json FROM task_runs WHERE task_id=? AND mode='TRIAL'",
                              (self.debug_task_id,)).fetchall()
        self.assertEqual(len(runs), 1)
        self.assertEqual(json.loads(runs[0][0])['steps'][0]['step_content'], failed)

        difference = page.locator('.tw-repair-baseline')
        expect(difference).to_be_hidden()
        code = page.locator('.cm-content:visible')
        code.press('ControlOrMeta+End')
        page.keyboard.insert_text('z')
        expect(difference).to_be_visible(timeout=3000)
        code.press('Backspace')
        expect(difference).to_be_hidden()

        page.locator('.tw-debug-drawer').get_by_label('生成方式', exact=True).click()
        page.get_by_role('option', name='网页 Chat', exact=True).click()
        current = 'async def run(ctx, inputs):\n    return ctx.result(data={"updated": True})\n# current revision y'
        self.type_code_and_trigger_on_last_key(page, current, page.get_by_role('button', name='生成修复建议', exact=True))
        expect(page.get_by_label('复制到网页 AI 的内容', exact=True)).to_be_visible(timeout=15000)
        with page.expect_download() as downloaded:
            page.get_by_role('button', name='下载全部（ZIP）', exact=True).click()
        with ZipFile(downloaded.value.path()) as bundle:
            messages = json.loads(bundle.read('messages.json'))
        repair = json.loads(messages[-1]['content'])
        self.assertEqual(repair['step_content'], current)
        self.assertEqual(repair['feedback']['executed_step_content'], failed)
        self.assertEqual(self.errors, [])

    def test_invalid_input_schema_keeps_draft_and_does_not_start_trial(self):
        from playwright.sync_api import expect
        page = self.page
        task = 'Audit task 00'
        self.open_debug_editor(page, task)
        inputs = page.get_by_role('tab', name='输入输出', exact=True)
        inputs.click()
        page.locator('.tw-step-input-schema').get_by_role('button', name='高级 JSON', exact=True).click()
        schema = page.get_by_label('输入 Schema JSON', exact=True)
        original = json.loads(schema.input_value())
        incomplete = '{"type":'
        schema.fill(incomplete)
        page.get_by_role('tab', name='调试', exact=True).click()
        page.get_by_role('button', name='调试此步骤', exact=True).click()
        expect(page.get_by_text('Schema JSON 格式不正确，请修正后保存。', exact=True)).to_be_visible()
        expect(page.get_by_text('正在等待执行器和插件响应…', exact=True)).to_be_hidden(timeout=500)
        inputs.click()
        expect(schema).to_have_value(incomplete)
        with closing(sqlite3.connect(Path(self.temporary.name) / 'taskweave.db')) as db:
            task_id, stored = db.execute(
                'SELECT t.task_id,s.input_schema_json FROM tasks t JOIN steps s USING(task_id) WHERE t.name=?',
                (task,)).fetchone()
            self.assertEqual(json.loads(stored), original)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM task_runs WHERE task_id=?', (task_id,)).fetchone()[0], 0)
        self.assertEqual(self.errors, [])

    def test_task_switch_keeps_sidebar_filter_and_scroll(self):
        from playwright.sync_api import expect
        self.page.goto(self.url)
        sidebar = self.page.locator('.tw-task-sidebar')
        expect(sidebar).to_be_visible()
        search = self.page.get_by_label('搜索任务', exact=True)
        search.fill('Audit task')
        expect(sidebar.locator('.tw-task-nav-card:visible')).to_have_count(24)
        scope = self.page.get_by_label('任务范围', exact=True)
        scope.click()
        self.page.get_by_role('option', name='仅收藏', exact=True).click()
        expect(sidebar.locator('.tw-task-nav-card:visible')).to_have_count(24)
        target = sidebar.locator('.tw-task-nav-card').filter(has_text='Audit task 06')
        target.scroll_into_view_if_needed()
        before = sidebar.evaluate('(element) => element.scrollTop')
        self.assertGreater(before, 0)
        self.remember_sidebar(sidebar)
        target.click()
        expect(self.page.locator('.tw-task-heading')).to_contain_text('Audit task 06')
        self.assert_sidebar_kept(sidebar)
        expect(search).to_have_value('Audit task')
        expect(sidebar).to_contain_text('仅收藏')
        self.assertAlmostEqual(sidebar.evaluate('(element) => element.scrollTop'), before, delta=2)
        expect(sidebar.locator('.tw-selected')).to_contain_text('Audit task 06')

    def test_plan_switch_keeps_sidebar_and_search(self):
        from playwright.sync_api import expect
        self.page.goto(self.url + '?initial=planning')
        search = self.page.get_by_label('搜索规划', exact=True)
        expect(search).to_be_visible()
        search.fill('Audit plan')
        sidebar = self.page.locator('.tw-list-sidebar')
        expect(sidebar.locator('.tw-plan-list-card')).to_have_count(24)
        self.remember_sidebar(sidebar)
        sidebar.locator('.tw-plan-list-card').filter(has_text='Audit plan 06').click()
        expect(self.page.locator('.tw-detail-title')).to_have_text('Audit plan 06')
        self.assert_sidebar_kept(sidebar)
        expect(search).to_have_value('Audit plan')
        expect(sidebar.locator('.tw-selected')).to_contain_text('Audit plan 06')

    def test_environment_switch_keeps_sidebar_and_search(self):
        from playwright.sync_api import expect
        self.page.goto(self.url + '?initial=environment')
        search = self.page.get_by_label('搜索环境', exact=True)
        expect(search).to_be_visible()
        search.fill('Audit env')
        sidebar = self.page.locator('.tw-list-sidebar')
        expect(sidebar.locator('.tw-environment-list-item')).to_have_count(24)
        self.remember_sidebar(sidebar)
        sidebar.get_by_role('button', name='Audit env 06', exact=True).click()
        expect(self.page.get_by_label('环境名称', exact=True)).to_have_value('Audit env 06')
        self.assert_sidebar_kept(sidebar)
        expect(search).to_have_value('Audit env')
        expect(sidebar.locator('.tw-selected')).to_contain_text('Audit env 06')

    def test_combination_switch_and_save_keep_sidebar(self):
        from playwright.sync_api import expect
        self.page.goto(self.url + '?initial=sequences')
        sidebar = self.page.locator('.tw-sequence-sidebar')
        expect(sidebar).to_be_visible()
        self.remember_sidebar(sidebar)
        sidebar.get_by_role('button', name='Audit combination 00', exact=True).click()
        self.page.get_by_role('tab', name='基础配置', exact=True).click()
        name = self.page.get_by_label('组合名称', exact=True)
        expect(name).to_have_value('Audit combination 00')
        self.assert_sidebar_kept(sidebar)
        name.fill('Audit combination renamed')
        self.page.get_by_role('button', name='保存组合', exact=True).click()
        expect(sidebar).to_contain_text('Audit combination renamed')
        self.assert_sidebar_kept(sidebar)
        expect(name).to_have_value('Audit combination renamed')


    def test_step_tools_are_unique_and_tab_changes_preserve_code_draft(self):
        from playwright.sync_api import expect
        self.page.goto(self.url)
        self.page.get_by_role('tab', name='步骤管理', exact=True).click()
        self.page.get_by_role('tab', name='步骤代码', exact=True).click()
        expect(self.page.get_by_role('button', name='AI 编写', exact=True)).to_have_count(1)
        expect(self.page.get_by_role('button', name='确认此版本', exact=True)).to_have_count(1)
        expect(self.page.get_by_role('button', name='调试', exact=True)).to_have_count(0)
        expect(self.page.get_by_role('button', name='批量确认步骤', exact=True)).to_have_count(1)
        expect(self.page.get_by_role('button', name='确认全部步骤', exact=True)).to_have_count(0)
        content = self.page.locator('.cm-content').first
        content.click()
        self.page.keyboard.press('ControlOrMeta+End')
        self.page.keyboard.insert_text('\n# browser draft')
        expect(content).to_contain_text('# browser draft')
        self.page.get_by_role('button', name='检查代码', exact=True).click()
        expect(self.page.get_by_text('代码检查通过', exact=True)).to_be_visible()
        content.evaluate('(element) => { window.__auditCode = element; }')
        self.page.get_by_role('tab', name='调试', exact=True).click()
        expect(self.page.locator('.tw-debug-session-toolbar')).to_be_visible()
        expect(content).to_be_visible()
        self.assertTrue(content.evaluate('(element) => element === window.__auditCode'))
        content.press('ControlOrMeta+End')
        self.page.keyboard.insert_text(' edited in debug')
        code_tab = self.page.get_by_role('tab', name='步骤代码', exact=True)
        code_tab.click()
        expect(code_tab).to_have_attribute('aria-selected', 'true')
        expect(self.page.locator('.tw-debug-session-toolbar')).to_be_hidden()
        expect(content).to_be_visible()
        expect(content).to_contain_text('# browser draft edited in debug')
        self.assertTrue(content.evaluate('(element) => element === window.__auditCode'))
        with closing(sqlite3.connect(Path(self.temporary.name) / 'taskweave.db')) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM steps WHERE step_content LIKE '%# browser draft%'").fetchone()[0], 0)
        self.page.get_by_role('button', name='确认此版本', exact=True).click()
        self.page.get_by_role('button', name='人工确认此版本', exact=True).click()
        expect(self.page.get_by_text('已人工确认此步骤版本', exact=True)).to_be_visible()
        expect(self.page.get_by_text('已保存版本确认：人工确认', exact=True)).to_be_visible()
        expect(self.page.get_by_text('已保存版本调试：暂无有效尝试', exact=True)).to_be_visible()
        self.assertEqual(self.errors, [])

    def test_execution_filters_do_not_mount_duplicate_toolbars(self):
        from playwright.sync_api import expect
        self.page.goto(self.url + '?initial=executions')
        search = self.page.get_by_label('搜索任务、组合或运行', exact=True)
        expect(search).to_be_visible()
        toolbar = self.page.locator('.tw-executions-toolbar')
        expect(toolbar).to_have_count(1)
        toolbar.evaluate('(element) => { window.__auditToolbar = element; }')
        search.fill('no-such-execution-for-audit')
        expect(self.page.locator('.tw-run-list')).not_to_contain_text('Audit execution task')
        # Wait for the server-side debounced query, using its empty-state result.
        expect(self.page.locator('.tw-run-list').get_by_text('暂无执行', exact=True)).to_be_visible()
        expect(toolbar).to_have_count(1)
        self.assertTrue(toolbar.evaluate('(element) => element === window.__auditToolbar'))
        self.page.get_by_role('button', name='清除筛选', exact=True).click()
        expect(search).to_have_value('')
        expect(self.page.locator('.tw-run-list')).to_contain_text('Audit execution task')
        expect(toolbar).to_have_count(1)
        self.assertEqual(self.errors, [])


    def test_execution_history_page_size_more_and_search_past_loaded_rows(self):
        from playwright.sync_api import expect
        page = self.page
        page.goto(self.url + '?initial=executions')
        rows = page.locator('.tw-run-list .tw-run-card')
        expect(rows).to_have_count(50)
        page.get_by_label('搜索任务、组合或运行', exact=True).fill('Paged history')
        expect(rows.first).to_contain_text('Paged history')
        page.get_by_role('button', name='批量删除', exact=True).click()
        page.get_by_role('button', name='全选已加载', exact=True).click()
        expect(page.get_by_text('已选 50 条', exact=True)).to_be_visible()
        page.get_by_role('button', name='删除所选', exact=True).click()
        batch = page.get_by_role('dialog').filter(has_text='删除 50 条执行记录？')
        expect(batch.get_by_role('listitem')).to_have_count(50)
        expect(batch.get_by_text('Paged history · #paged-run-000', exact=True)).to_have_count(0)
        batch.get_by_role('button', name='取消', exact=True).click()
        page.get_by_role('button', name='查看更多执行', exact=True).click()
        expect(rows).to_have_count(60)
        expect(page.get_by_text('已选 50 条', exact=True)).to_be_visible()
        page.get_by_role('button', name='全选已加载', exact=True).click()
        expect(page.get_by_text('已选 60 条', exact=True)).to_be_visible()
        page.get_by_label('搜索任务、组合或运行', exact=True).fill('paged-run-000')
        expect(rows).to_have_count(1)
        expect(page.get_by_text('已选 0 条', exact=True)).to_be_visible()
        page.reload()
        expect(rows).to_have_count(50)
        page.get_by_label('搜索任务、组合或运行', exact=True).fill('paged-run-000')
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text('Paged history')

    def test_result_snapshot_and_image_reads_follow_browser_actions(self):
        from playwright.sync_api import expect
        page = self.page
        reads = lambda: page.request.get(self.url + 'audit/reads').json()
        reads()
        page.goto(self.url + '?initial=executions')
        page.get_by_role('button', name='Audit execution task', exact=True).click()
        expect(page.locator('.tw-run-summary-card')).to_contain_text('Audit execution task')
        expect(page.locator('.tw-run-progress-card').get_by_text('已完成 1/1 步', exact=True)).to_be_visible()
        page.get_by_role('tab', name='结果', exact=True).click()
        result = page.locator('.q-tab-panel:visible').get_by_role('button', name='查看结果', exact=True).first
        expect(result).to_be_visible()
        initial = reads()
        self.assertFalse(any(op == 'result.read' or p.get('projection') == 'snapshot' for op, p in initial))
        result.click()
        expect(page.get_by_role('tab', name='数据摘要', exact=True)).to_be_visible()
        self.assertEqual([p['result_id'] for op, p in reads() if op == 'result.read'], [self.data_result_id])
        page.get_by_role('tab', name='保存的截图', exact=True).click()
        expect(page.locator('.q-dialog .q-img:visible')).to_be_visible()
        self.assertEqual([p['result_id'] for op, p in reads() if op == 'result.read'], [self.image_result_id])
        page.get_by_role('button', name='关闭', exact=True).click()
        page.get_by_role('tab', name='执行快照', exact=True).click()
        expect(page.get_by_text('完整原始定义', exact=True)).to_be_visible()
        self.assertEqual(sum(p.get('projection') == 'snapshot' for op, p in reads()), 1)
        self.assertEqual(self.errors, [])

    def test_long_step_result_tabs_scroll_to_the_end(self):
        from playwright.sync_api import expect
        page = self.page
        page.set_viewport_size({'width': 1240, 'height': 735})
        page.goto(self.url + '?initial=executions')
        page.get_by_role('button', name='Audit execution task', exact=True).click()
        page.get_by_role('tab', name='结果', exact=True).click()
        page.locator('.q-tab-panel:visible').get_by_role('button', name='查看结果', exact=True).first.click()

        dialog = page.get_by_role('dialog')
        summary = dialog.get_by_role('tab', name='数据摘要', exact=True)
        close = dialog.get_by_role('button', name='关闭', exact=True)
        code = dialog.locator('pre:visible')
        for title in ('完整列表', '原始数据'):
            summary.click()
            expect(code).to_have_text(['"ok"'])
            dialog.get_by_role('tab', name=title, exact=True).click()
            tail = code.get_by_text('"result-tail"', exact=True)
            expect(tail).to_be_attached()
            expect(code).to_have_count(1)
            expect(tail).not_to_be_in_viewport()
            code.hover(position={'x': 40, 'y': 30})
            page.mouse.wheel(0, 10000)
            expect(tail).to_be_in_viewport(ratio=1)
            expect(summary).to_be_in_viewport(ratio=1)
            expect(close).to_be_in_viewport(ratio=1)

        close.click()
        expect(dialog).to_be_hidden()
        self.assertEqual(self.errors, [])

    def test_standalone_ai_candidate_code_and_diff_scroll_to_end(self):
        from playwright.sync_api import expect
        page = self.page
        page.set_viewport_size({'width': 860, 'height': 600})
        page.goto(self.url + 'audit/standalone-candidate')
        page.get_by_role('button', name='查看候选', exact=True).click()
        dialog = page.get_by_role('dialog')
        for tab, token_class in (('代码对比', 's2'), ('变更差异', 'gi')):
            dialog.get_by_role('tab', name=tab, exact=True).click()
            token = page.locator(f'.{token_class}').filter(has_text='"candidate-tail"')
            tail = dialog.locator('pre').locator(token)
            code = dialog.locator('pre').filter(has=token)
            expect(tail).to_be_attached()
            expect(tail).not_to_be_in_viewport()
            code.hover(position={'x': 40, 'y': 25}, timeout=3000)
            page.mouse.wheel(0, 10000)
            expect(tail).to_be_in_viewport(ratio=1)
        dialog.get_by_role('button', name='舍弃', exact=True).click()
        expect(dialog).to_be_hidden()
        self.assertEqual(self.errors, [])

    def test_other_run_push_keeps_focused_execution_row(self):
        from playwright.sync_api import expect
        self.page.goto(self.url + '?initial=executions')
        rows = self.page.locator('.tw-run-list')
        button = rows.get_by_role('button', name='Audit execution task', exact=True)
        expect(button).to_be_visible()
        card = rows.locator('.tw-run-card').filter(has_text='Audit execution task')
        row_handle = card.element_handle()
        button_handle = button.element_handle()
        button.click()
        expect(self.page.locator('.tw-run-summary-card')).to_contain_text('Audit execution task')
        button.focus()
        expect(button).to_be_focused()
        self.page.request.get(self.url + 'audit/reads')
        # Cover the old 1 s active and 5 s idle discovery intervals.
        self.page.wait_for_timeout(5200)
        self.assertEqual(self.page.request.get(self.url + 'audit/reads').json(), [])
        self.addCleanup(self.page.request.post, self.url + 'audit/restore-other-run')
        response = self.page.request.post(self.url + 'audit/other-run-fails')
        self.assertTrue(response.ok)
        expect(rows.locator('.tw-run-card').filter(has_text='Audit other execution')).to_contain_text('失败')
        delta = self.page.request.get(self.url + 'audit/reads').json()
        self.assertEqual([op for op, _ in delta], ['run.list'])
        self.assertEqual(len(delta[0][1]['run_ids']), 1)
        self.assertTrue(row_handle.evaluate('(element) => element.isConnected'))
        self.assertTrue(button_handle.evaluate('(element) => element === document.activeElement'))
        self.assertEqual(self.errors, [])


if __name__ == '__main__':
    unittest.main()
