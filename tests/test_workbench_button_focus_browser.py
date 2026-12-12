"""Workbench busy actions preserve native browser focus without restoring it by script."""
import importlib.util
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import urlopen


SERVER = '''
import asyncio
import sys
from nicegui import ui
from taskweave.desktop.workbench import Workbench
@ui.page('/')
async def index():
    bench = Workbench.__new__(Workbench)
    bench.busy = False
    release = asyncio.Event()
    count = 0
    state = ui.label('idle').props('data-testid=state')
    count_label = ui.label('0').props('data-testid=count')
    async def action():
        nonlocal count
        count += 1
        count_label.text = str(count)
        state.text = 'running'
        await release.wait()
        state.text = 'done'
    bench.button('Select item', action)
    ui.input('Another field')
    ui.button('Release action', on_click=release.set)
ui.run(host='127.0.0.1', port=int(sys.argv[1]), show=False, reload=False)
'''


@unittest.skipUnless(importlib.util.find_spec('playwright'), 'Playwright is not installed')
class WorkbenchButtonFocusBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='taskweave-button-focus-')
        cls.addClassCleanup(cls.temporary.cleanup)
        log_path = Path(cls.temporary.name) / 'server.log'
        log = log_path.open('w')
        cls.addClassCleanup(log.close)
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        cls.url = f'http://127.0.0.1:{port}/'
        cls.process = subprocess.Popen([sys.executable, '-c', SERVER, str(port)], stdout=log, stderr=log)
        cls.addClassCleanup(cls.stop_server)
        deadline = time.monotonic() + 30
        while True:
            try:
                with urlopen(cls.url, timeout=1):
                    break
            except OSError:
                if cls.process.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(log_path.read_text()[-5000:])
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
        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        self.browser = playwright.chromium.launch(headless=True)
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page()
        self.page.goto(self.url)

    def test_busy_button_keeps_focus_and_duplicate_click_submits_once(self):
        from playwright.sync_api import expect
        button = self.page.get_by_role('button', name='Select item', exact=True)
        button.focus()
        button.press('Enter')
        expect(self.page.get_by_test_id('state')).to_have_text('running')
        expect(button).to_be_focused()
        self.assertFalse(button.evaluate('(element) => element.disabled'))
        button.dispatch_event('click')
        self.page.get_by_role('button', name='Release action').dispatch_event('click')
        expect(self.page.get_by_test_id('state')).to_have_text('done')
        expect(self.page.get_by_test_id('count')).to_have_text('1')
        expect(button).to_be_focused()

    def test_completion_does_not_take_focus_back_from_another_field(self):
        from playwright.sync_api import expect
        button = self.page.get_by_role('button', name='Select item', exact=True)
        button.focus()
        button.press('Enter')
        expect(self.page.get_by_test_id('state')).to_have_text('running')
        field = self.page.get_by_label('Another field')
        field.focus()
        self.page.get_by_role('button', name='Release action').dispatch_event('click')
        expect(self.page.get_by_test_id('state')).to_have_text('done')
        expect(field).to_be_focused()
