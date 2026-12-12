"""Real workbench checks for dependency choices and staged human inputs."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import urlopen
from taskweave.application.service import Application
from taskweave.infrastructure.sqlite_storage import uid


class InputUi(unittest.TestCase):
    def test_dependency_picker_and_task_then_step_input(self):
        from playwright.sync_api import sync_playwright, expect
        with tempfile.TemporaryDirectory(prefix='taskweave-input-ui-') as home:
            with Application(home) as app:
                app.repositories.environments.save_environment('dev', {'url':'dev'})
                app.repositories.environments.save_environment('uat', {'url':'uat'}, descriptions={'url':'业务系统地址'})
                app.repositories.environments.save_environment('stage', {'url':'stage','org':'stage-org'})
                task=app.repositories.tasks.create_task('输入验收',{'type':'object','properties':{'org':{'type':'string','description':'机构代码'},'settings':{'type':'object'}},'required':['org']})['task_id']
                first=app.repositories.steps.save_step(task,{'name':'前一步','step_content':'async def run(ctx, inputs):\n    return ctx.result(data={"image_base64":"sample"})'})
                second=app.repositories.steps.save_step(task,{'name':'当前步骤','input_schema':{'type':'object','properties':{'number':{'type':'integer','description':'本次核对数量'}},'required':['number']},'step_content':'async def run(ctx, inputs):\n    return ctx.result(data={"number": inputs["number"], "report": {"passed": True, "message": "核对通过", "tables": [{"title": "核对明细", "columns": [{"key": "number", "label": "录入值"}], "rows": [{"number": inputs["number"]}]}]}}, views=[{"title": "核对报告", "renderer": "core.report", "pointer": "/report"}, {"title": "输入摘要", "renderer": "core.json", "pointer": "/number"}])'})
                for step in [first,second]:
                    app.confirm_step_manual(step['step_id'],step['content_hash'])
                run=app.trial_step(first['step_id'],{'org':'seed'},uid())
                app.coordinator.wait(run['run_id'])
            with socket.socket() as reserve:
                reserve.bind(('127.0.0.1',0));port=reserve.getsockname()[1]
            output=Path(home)/'server.log'
            with output.open('w') as log:
                process=subprocess.Popen([sys.executable,'-m','taskweave','--home',home,'workbench','--browser','--port',str(port)],stdout=log,stderr=log)
                try:
                    url=None
                    deadline=time.monotonic()+60
                    while time.monotonic()<deadline:
                        for line in output.read_text().splitlines():
                            if line.startswith('{"url":'):
                                url=json.loads(line)['url']
                        if url:
                            try:
                                urlopen(url,timeout=1).close();break
                            except OSError:
                                pass
                        if process.poll() is not None:
                            self.fail(output.read_text())
                        time.sleep(.1)
                    self.assertIsNotNone(url)
                    with sync_playwright() as runtime:
                        browser=runtime.chromium.launch(headless=True)
                        page=browser.new_page(viewport={'width':1280,'height':950})
                        errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                        page.goto(url)
                        page.get_by_role('button',name='打开',exact=True).click()
                        first_button=page.get_by_role('button',name='1. 前一步',exact=True)
                        expect(first_button).to_be_visible()
                        self.assertEqual(first_button.evaluate('e=>getComputedStyle(e).backgroundColor'),'rgb(22, 163, 74)')
                        self.assertEqual(first_button.locator('.q-icon').inner_text(),'check_circle')
                        self.assertEqual(first_button.evaluate('e=>getComputedStyle(e).color'),'rgb(255, 255, 255)')
                        page.get_by_role('button',name='2. 当前步骤',exact=True).click()
                        expect(page.get_by_label('步骤名称',exact=True)).to_have_value('当前步骤')
                        page.get_by_role('tab',name='输入依赖',exact=True).click()
                        page.get_by_label('默认值', exact=True).fill('23')
                        page.get_by_role('button',name='添加绑定',exact=True).click()
                        source=page.locator('.q-select').filter(has=page.get_by_text('来源',exact=True))
                        source.click()
                        options=page.get_by_role('option')
                        self.assertEqual(options.nth(0).inner_text(),'固定值')
                        self.assertEqual(options.nth(1).inner_text(),'前序结果')
                        page.get_by_role('option',name='前序结果',exact=True).click()
                        expect(page.get_by_label('固定值（文本或 JSON 值）',exact=True)).not_to_be_visible()
                        previous=page.locator('.q-select').filter(has=page.get_by_text('前序步骤',exact=True))
                        previous.click();page.get_by_role('option',name='前一步',exact=True).click()
                        expect(page.get_by_text('字段与示例值来自最近成功运行；执行仍读取本次运行结果。',exact=True)).to_be_visible()
                        field=page.locator('.q-select').filter(has=page.get_by_text('结果字段（可选择或填写 /字段名）',exact=True))
                        field.click();page.get_by_role('option',name='/image_base64 · sample',exact=True).click()
                        expect(page.get_by_label('步骤输入名称',exact=True)).to_have_value('image_base64')
                        # Inspect only, then remove the binding so this flow tests unbound input.
                        page.get_by_role('button',name='移除此绑定',exact=True).click()
                        evidence=Path(__file__).resolve().parents[1]/'.runtime/req005-ui-evidence'
                        evidence.mkdir(parents=True,exist_ok=True)
                        page.screenshot(path=str(evidence/'dependency-picker.png'),full_page=True)
                        page.get_by_role('tab',name='步骤详情',exact=True).click()
                        env=page.locator('.q-select').filter(has=page.get_by_text('运行 / 调试环境',exact=True))
                        if not env.is_visible():
                            page.get_by_role('button', name='展开调试', exact=True).click()
                        env.click();page.get_by_role('option',name='uat',exact=True).click()
                        page.get_by_label('settings',exact=True).fill('{"unfinished":')
                        env.click();page.get_by_role('option',name='stage',exact=True).click()
                        expect(page.get_by_label('org · 必录',exact=True)).to_have_value('')
                        expect(page.get_by_label('settings',exact=True)).to_have_value('{"unfinished":')
                        env.click();page.get_by_role('option',name='uat',exact=True).click()
                        page.get_by_text('环境变量 · 只读',exact=True).click()
                        try:
                            expect(page.get_by_text('业务系统地址',exact=True)).to_be_visible()
                        except AssertionError:
                            self.fail('Environment details were not rendered after selection: ' + page.locator('body').inner_text())
                        expect(page.get_by_text('机构代码',exact=True)).to_be_visible()
                        expect(page.get_by_text('本次核对数量',exact=True)).to_be_visible()
                        expect(page.get_by_label('org · 必录',exact=True)).to_have_attribute('placeholder','未配置默认值，请录入')
                        expect(page.get_by_label('org · 必录',exact=True)).to_have_value('')
                        expect(page.get_by_label('settings',exact=True)).to_have_value('{"unfinished":')
                        expect(page.get_by_label('number · 必录',exact=True)).to_have_value('23')
                        page.get_by_label('org · 必录',exact=True).fill('draft-org')
                        env.click();page.get_by_role('option',name='stage',exact=True).click()
                        env.click();page.get_by_role('option',name='uat',exact=True).click()
                        expect(page.get_by_label('org · 必录',exact=True)).to_have_value('draft-org')
                        expect(page.get_by_label('settings',exact=True)).to_have_value('{"unfinished":')
                        page.get_by_label('settings',exact=True).fill('{"ready": true}')
                        page.get_by_label('org · 必录',exact=True).fill('uat-org')
                        page.get_by_label('number · 必录',exact=True).fill('17')
                        page.get_by_role('button',name='调试此步骤',exact=True).click()
                        expect(page.get_by_text('所选调试记录：成功',exact=True)).to_be_visible(timeout=15000)
                        self.assertEqual(page.get_by_role('button',name='调试此步骤',exact=True).evaluate('e=>getComputedStyle(e).backgroundColor'),'rgb(240, 253, 250)')
                        expect(page.get_by_label('org · 必录',exact=True)).to_have_value('uat-org')
                        expect(page.get_by_label('number · 必录',exact=True)).to_have_value('17')
                        actions=[page.get_by_role('button',name=title,exact=True).bounding_box() for title in ['调试此步骤','从选定步骤调试','结束调试']]
                        self.assertLess(max(b['y'] for b in actions)-min(b['y'] for b in actions),2)
                        page.screenshot(path=str(evidence/'trial-actions.png'),full_page=True)
                        self.assertEqual(page.get_by_role('button',name='结束调试',exact=True).count(),1)
                        env=page.locator('.q-select').filter(has=page.get_by_text('运行 / 调试环境',exact=True))
                        expect(env).to_contain_text('uat')
                        page.get_by_role('button',name='调试此步骤',exact=True).click()
                        expect(page.get_by_role('button',name='调试此步骤',exact=True)).to_be_enabled(timeout=15000)
                        expect(page.get_by_text('所选调试记录：成功',exact=True)).to_be_visible(timeout=15000)
                        end_debug=page.get_by_role('button',name='结束调试',exact=True)
                        end_debug.click()
                        confirm_end=page.get_by_role('button',name='确认结束',exact=True)
                        try:
                            expect(confirm_end).to_be_visible(timeout=3000)
                        except AssertionError:
                            # A completed local step may release its debug lease
                            # before the end-confirmation dialog is needed.
                            expect(end_debug).to_be_disabled(timeout=10000)
                        else:
                            confirm_end.click()
                        expect(end_debug).to_be_disabled(timeout=10000)
                        page.get_by_role('tab',name='步骤详情',exact=True).click()
                        page.get_by_role('button',name='确认此版本',exact=True).click()
                        page.get_by_role('button',name='执行',exact=True).click()
                        page.get_by_role('button',name='新建执行',exact=True).click()
                        self.assertEqual(page.get_by_label('org · 必录',exact=True).count(),0)
                        page.get_by_role('button',name='创建并执行',exact=True).click()
                        try:
                            expect(page.get_by_text('任务运行输入 · 补充必录参数',exact=True)).to_be_visible(timeout=15000)
                        except Exception:
                            page.screenshot(path=str(evidence/'input-failure.png'),full_page=True)
                            (evidence/'input-failure-server.log').write_text(output.read_text())
                            (evidence/'input-failure-body.txt').write_text(page.locator('body').inner_text())
                            raise
                        footer=[page.get_by_role('button',name=title,exact=True).evaluate('e=>e.parentElement.id') for title in ['提交输入并继续','稍后填写']]
                        self.assertEqual(footer[0],footer[1])
                        self.assertEqual(page.get_by_role('button',name='提交输入并继续',exact=True).evaluate('e=>getComputedStyle(e.parentElement).flexDirection'),'row')
                        page.get_by_label('org · 必录',exact=True).fill('one')
                        page.get_by_role('button',name='提交输入并继续',exact=True).click()
                        expect(page.get_by_text('运行状态：成功',exact=True)).to_be_visible(timeout=15000)
                        expect(page.get_by_text('执行 · 未开始',exact=False)).to_have_count(0)
                        evidence=Path(__file__).resolve().parents[1]/'.runtime/req005-ui-evidence'
                        evidence.mkdir(parents=True,exist_ok=True)
                        page.screenshot(path=str(evidence/'staged-inputs.png'),full_page=True)
                        page.get_by_role('button',name='2. 当前步骤',exact=True).click()
                        expect(page.get_by_text('开始步骤',exact=True)).to_be_visible()
                        page.get_by_role('button',name='从所选步骤重新执行到此步',exact=True).click()
                        expect(page.get_by_text('运行状态：成功',exact=True)).to_be_visible(timeout=15000)
                        expect(page.get_by_role('button',name='收起详情',exact=True)).to_be_visible()
                        self.assertEqual(page.get_by_role('button',name='查看步骤结果',exact=True).count(),2)
                        page.get_by_role('button',name='查看步骤结果',exact=True).nth(1).click()
                        result_modal=page.get_by_role('dialog')
                        expect(result_modal.get_by_role('tab',name='核对报告',exact=True)).to_be_visible()
                        expect(result_modal.get_by_role('columnheader',name='录入值',exact=True)).to_be_visible()
                        expect(result_modal.get_by_text('核对通过',exact=True)).to_be_visible()
                        result_modal.get_by_role('tab',name='输入摘要',exact=True).click()
                        expect(result_modal.get_by_role('code').get_by_text('23',exact=True)).to_be_visible()
                        result_modal.get_by_role('tab',name='原始数据',exact=True).click()
                        expect(result_modal.get_by_text('"number": 23',exact=False)).to_be_visible()
                        result_modal.get_by_role('tab',name='核对报告',exact=True).click()
                        expect(result_modal.get_by_role('columnheader',name='录入值',exact=True)).to_be_visible()
                        page.wait_for_timeout(400)
                        page.screenshot(path=str(evidence/'result-views.png'),full_page=True)
                        result_modal.get_by_role('button',name='关闭',exact=True).click()
                        # The detail panel belongs to this execution card.
                        state=page.get_by_text('运行状态：成功',exact=True)
                        self.assertEqual(state.evaluate('e=>e.closest(".tw-panel").parentElement.closest(".tw-panel")!==null'),True)
                        page.get_by_role('button',name='删除执行',exact=True).click()
                        page.get_by_role('button',name='确认删除执行',exact=True).click()
                        expect(page.get_by_role('button',name='2. 当前步骤',exact=True)).to_have_count(0)
                        self.assertFalse(page.locator('.tw-panel').evaluate_all('nodes=>nodes.some(e=>!e.textContent.trim())'))
                        self.assertFalse(page.locator('button').evaluate_all('nodes=>nodes.some(e=>getComputedStyle(e).backgroundColor==="rgb(52, 90, 219)")'))
                        page.get_by_role('button',name='任务',exact=True).click()
                        expect(page.get_by_role('button',name='删除',exact=True)).to_be_visible()
                        page.get_by_role('button',name='导出',exact=True).click()
                        export_dialog=page.get_by_role('dialog')
                        package=export_dialog.get_by_label('任务 JSON',exact=True).input_value()
                        self.assertEqual(json.loads(package)['format'],'taskweave-task-3')
                        expect(export_dialog.get_by_role('button',name='复制 JSON',exact=True)).to_be_visible()
                        export_dialog.get_by_role('button',name='关闭',exact=True).click()
                        page.get_by_role('button',name='导入任务',exact=True).click()
                        page.get_by_role('dialog').get_by_label('任务 JSON',exact=True).fill(package)
                        page.get_by_role('button',name='导入为新任务',exact=True).click()
                        expect(page.get_by_role('button',name='打开',exact=True)).to_have_count(2)
                        page.get_by_role('button',name='环境',exact=True).click()
                        uat=page.locator('.tw-panel').filter(has=page.get_by_text('uat',exact=True))
                        uat.get_by_role('button',name='删除环境',exact=True).click()
                        page.get_by_role('button',name='确认删除环境',exact=True).click()
                        expect(page.get_by_text('uat',exact=True)).to_have_count(0)

                        self.assertFalse(errors,errors)
                        browser.close()
                    self.assertNotIn('Traceback',output.read_text())
                finally:
                    evidence=Path(__file__).resolve().parents[1]/'.runtime/req005-ui-evidence'
                    evidence.mkdir(parents=True,exist_ok=True)
                    (evidence/'latest-input-server.log').write_text(output.read_text())
                    if process.poll() is None:
                        process.send_signal(signal.SIGINT if os.name!='nt' else signal.SIGTERM)
                        try:process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill();process.wait()


class SchemaJsonUi(unittest.TestCase):
    def test_hidden_json_editors_are_readable_and_editable(self):
        from playwright.sync_api import sync_playwright, expect
        server = '''
import json, sys
from nicegui import ui
from taskweave.desktop.forms import StepSchemaEditor
from taskweave.desktop.theme import STYLE
@ui.page('/')
def index():
 ui.add_css(STYLE)
 for title in ('输入 Schema', '输出 Schema'):
  with ui.column().classes('tw-panel w-full'):
   editor=StepSchemaEditor(title, {'type':'object','properties':{'count':{'type':'integer'}}})
   ui.button('读取 '+title, on_click=lambda e=editor: ui.label(json.dumps(e.schema(),ensure_ascii=False)).classes('saved'))
ui.run(host='127.0.0.1',port=int(sys.argv[1]),show=False,reload=False)
'''
        with tempfile.TemporaryDirectory() as tmp:
         with socket.socket() as sock:
          sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
         with open(Path(tmp)/'server.log','w') as log:
          proc=subprocess.Popen([sys.executable,'-c',server,str(port)],stdout=log,stderr=log)
          try:
           for _ in range(150):
            try: urlopen(f'http://127.0.0.1:{port}',timeout=1).close(); break
            except OSError: time.sleep(.1)
           with sync_playwright() as p:
            browser=p.chromium.launch(headless=True)
            page=browser.new_page(viewport={'width':1280,'height':900})
            page.goto(f'http://127.0.0.1:{port}')
            for panel in page.locator('.tw-panel').all():
             panel.get_by_role('button',name='高级 JSON',exact=True).click()
             field=panel.locator('textarea')
             expect(field).to_be_visible()
             height=field.bounding_box()['height']
             self.assertGreaterEqual(height, 200, f'JSON textarea height={height}')
             value='{"type":"object","properties":{"edited":{"type":"integer"}}}'
             field.fill(value)
             panel.get_by_role('button',name='读取 ').click()
             expect(panel.locator('.saved')).to_contain_text('edited')
             panel.get_by_role('button',name='字段表单',exact=True).click()
             expect(panel.get_by_label('名称',exact=True)).to_have_value('edited')
            browser.close()
          finally:
           proc.terminate();proc.wait(timeout=10)
