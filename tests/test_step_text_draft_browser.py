"""Exercise local step text against a real browser, editor, and temporary SQLite store."""

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import urlopen

from taskweave.application.service import Application


SERVER = '''
from nicegui import app, ui
from taskweave.application.service import Application
from taskweave.desktop.controller import DesktopController
from taskweave.desktop.workbench import Workbench
from taskweave.desktop.launcher import tab_reload_state
import sys
import asyncio
application = Application(sys.argv[1], registry_factory='tests._plugin_fixture:build_registry')
@ui.page('/')
async def index():
    client = ui.context.client
    controller = DesktopController(application)
    release = asyncio.Event()
    original_save = controller.save_draft
    gate = ui.label('ready').props('data-testid=gate')
    async def save_draft(*args):
        if gate.text == 'armed':
            gate.text = 'saving'
            await release.wait()
        return await original_save(*args)
    controller.save_draft = save_draft
    ui.button('延迟一次保存', on_click=lambda: gate.set_text('armed'))
    ui.button('完成延迟保存', on_click=release.set)
    bench = Workbench(controller)
    await client.connected()
    bench.attach_reload_state(tab_reload_state(app.storage.tab))
    await bench.restore_route('editor', sys.argv[3], sys.argv[4])
    await bench.paint()
    async def apply_candidate():
        await bench.step_editor.flush_text_draft()
        control = bench.edit_controls['code']
        source = control.value + '# program candidate'
        if gate.text == 'armed':
            gate.text = 'candidate ready'
            await release.wait()
        control.value = source
        await bench.save_editor()
        ui.notify('候选已存')
    bench.button('应用测试候选', apply_candidate)
@app.get('/saved')
def saved():
    return application.repositories.steps.step(sys.argv[4])
ui.run(host='127.0.0.1', port=int(sys.argv[2]), show=False, reload=False)
'''


class StepTextDraftBrowserTests(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright
        home = tempfile.TemporaryDirectory(prefix='tw-step-text-')
        self.addCleanup(home.cleanup)
        with Application(home.name, registry_factory='tests._plugin_fixture:build_registry') as app:
            task = app.repositories.tasks.create_task('Drafts')
            step = app.repositories.steps.save_step(task['task_id'], {'name': 'Original',
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={})\n'})
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        self.url = f'http://127.0.0.1:{port}'
        log_path = Path(home.name) / 'service.log'
        log = log_path.open('w')
        self.addCleanup(log.close)
        process = subprocess.Popen([sys.executable, '-c', SERVER, home.name, str(port),
                                    task['task_id'], step['step_id']], stdout=log, stderr=log)
        def stop():
            process.terminate()
            process.wait(timeout=10)
        self.addCleanup(stop)
        deadline = time.monotonic() + 30
        while True:
            try:
                with urlopen(self.url + '/saved', timeout=1):
                    break
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    self.fail(log_path.read_text()[-5000:])
                time.sleep(.05)
        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        self.browser = playwright.chromium.launch()
        self.addCleanup(self.browser.close)
        self.context = self.browser.new_context()
        self.page = self.open_tab()

    def open_tab(self):
        from playwright.sync_api import expect
        page = self.context.new_page()
        page.goto(self.url)
        expect(page.get_by_label('步骤名称', exact=True)).to_have_value('Original')
        return page

    def saved(self):
        with urlopen(self.url + '/saved') as response:
            return json.load(response)

    def test_typing_stays_local_and_reload_recovers_newest_text(self):
        from playwright.sync_api import expect
        page = self.page
        name = page.get_by_label('步骤名称', exact=True)
        page.evaluate("""() => {
            window.draftEvents = [];
            socket.onAnyOutgoing((type, msg) => { if (type === 'event') draftEvents.push(msg.id); });
        }""")
        name.fill('')
        name.press_sequentially('fast-name')
        name.press('End')
        page.keyboard.insert_text('汉字')
        field_id = name.evaluate("el => Number(el.id.slice(1))")
        self.assertNotIn(field_id, page.evaluate('draftEvents'))
        expect(page.locator('.tw-step-config-title')).to_have_text('fast-name汉字')
        description = page.get_by_placeholder('描述本步骤的前置状态、操作、成功标准、输出和展示要求')
        notes = page.get_by_label('步骤说明', exact=True)
        for field, text in ((description, 'draft description'), (notes, 'draft notes')):
            field.press_sequentially(text)
            self.assertNotIn(field.evaluate("el => Number(el.id.slice(1))"), page.evaluate('draftEvents'))
        page.get_by_role('tab', name='步骤代码', exact=True).click()
        code = page.locator('.cm-content').first
        code.press('ControlOrMeta+End')
        code.press_sequentially('# typed-code')
        code_id = code.evaluate("el => Number(el.closest('.nicegui-codemirror').id.slice(1))")
        self.assertNotIn(code_id, page.evaluate('draftEvents'))
        self.assertEqual(self.saved()['name'], 'Original')
        page.reload()
        expect(name).to_have_value('fast-name汉字')
        expect(description).to_have_value('draft description')
        expect(notes).to_have_value('draft notes')
        page.get_by_role('tab', name='步骤代码', exact=True).click()
        expect(code).to_contain_text('# typed-code')
        code.press('ControlOrMeta+End')
        code.press_sequentially('-last')
        page.get_by_role('button', name='保存步骤', exact=True).dispatch_event('click')
        expect(page.get_by_text('步骤已保存', exact=True)).to_be_visible()
        saved = self.saved()
        self.assertEqual(saved['name'], 'fast-name汉字')
        self.assertEqual(saved['step_description'], 'draft description')
        self.assertEqual(saved['step_notes'], 'draft notes')
        self.assertTrue(saved['step_content'].rstrip().endswith('# typed-code-last'), saved['step_content'])

    def test_programmatic_code_update_precedes_immediate_save(self):
        from playwright.sync_api import expect
        self.page.get_by_role('tab', name='步骤代码', exact=True).click()
        self.page.get_by_role('button', name='应用测试候选').click()
        expect(self.page.get_by_text('候选已存', exact=True)).to_be_visible()
        expect(self.page.locator('.cm-content').first).to_contain_text('# program candidate')
        self.assertTrue(self.saved()['step_content'].endswith('# program candidate'))

    def test_edit_during_save_is_kept_on_reload(self):
        from playwright.sync_api import expect
        page = self.page
        name = page.get_by_label('步骤名称', exact=True)
        name.fill('submitted')
        page.get_by_role('button', name='延迟一次保存').click()
        page.get_by_role('button', name='保存步骤', exact=True).dispatch_event('click')
        expect(page.get_by_test_id('gate')).to_have_text('saving')
        name.fill('typed during save')
        page.get_by_role('button', name='完成延迟保存').dispatch_event('click')
        expect(page.get_by_text('步骤已保存', exact=True)).to_be_visible()
        self.assertEqual(self.saved()['name'], 'submitted')
        page.reload()
        expect(name).to_have_value('typed during save')
        page.get_by_role('button', name='保存步骤', exact=True).dispatch_event('click')
        expect(page.get_by_text('步骤已保存', exact=True)).to_be_visible()
        self.assertEqual(self.saved()['name'], 'typed during save')

    def test_action_waits_for_chinese_composition_commit(self):
        from playwright.sync_api import expect
        page = self.page
        name = page.get_by_label('步骤名称', exact=True)
        name.focus()
        cdp = self.context.new_cdp_session(page)
        cdp.send('Input.imeSetComposition', {'text': 'pin', 'selectionStart': 3, 'selectionEnd': 3})
        page.get_by_role('button', name='保存步骤', exact=True).dispatch_event('click')
        expect(page.get_by_role('button', name='保存步骤', exact=True)).to_have_attribute('aria-busy', 'true')
        self.assertEqual(self.saved()['name'], 'Original')
        cdp.send('Input.insertText', {'text': '拼'})
        expect(page.get_by_text('步骤已保存', exact=True)).to_be_visible()
        self.assertEqual(self.saved()['name'], name.input_value())
        self.assertIn('拼', self.saved()['name'])

    def test_late_candidate_keeps_new_browser_edits(self):
        from playwright.sync_api import expect
        page = self.page
        page.get_by_role('tab', name='步骤代码', exact=True).click()
        page.get_by_role('button', name='延迟一次保存').click()
        page.get_by_role('button', name='应用测试候选').click()
        expect(page.get_by_test_id('gate')).to_have_text('candidate ready')
        code = page.locator('.cm-content').first
        code.press('ControlOrMeta+End')
        code.press_sequentially('# keep this edit')
        page.get_by_role('button', name='完成延迟保存').dispatch_event('click')
        expect(page.get_by_text('内容已被修改，请重新打开步骤。', exact=True)).to_be_visible()
        expect(code).to_contain_text('# keep this edit')
        self.assertNotIn('# program candidate', self.saved()['step_content'])
        page.get_by_role('button', name='保存步骤', exact=True).click()
        expect(page.get_by_text('步骤已保存', exact=True)).to_be_visible()
        self.assertIn('# keep this edit', self.saved()['step_content'])

    def test_task_tab_switch_checks_the_text_before_leaving(self):
        from playwright.sync_api import expect
        page = self.page
        name = page.get_by_label('步骤名称', exact=True)
        name.fill('leave draft')
        page.get_by_role('tab', name='任务概览', exact=True).click()
        expect(page.get_by_text('步骤有未保存的更改', exact=True)).to_be_visible()
        page.get_by_role('button', name='丢弃并离开', exact=True).click()
        expect(page.get_by_role('tab', name='任务概览', exact=True)).to_have_attribute('aria-selected', 'true')
        page.get_by_role('tab', name='步骤管理', exact=True).click()
        expect(name).to_have_value('Original')
