"""Native log viewer configuration across the spawn process boundary."""

import asyncio
from contextlib import ExitStack
import logging
import multiprocessing
from pathlib import Path
import pickle
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from taskweave.desktop import launcher
from taskweave.desktop.server_logs import log_window


def _spawned_log_window(connection, start_args, settings):
    """Run the real entry in a fresh process with only the OS GUI replaced."""
    webview = SimpleNamespace(settings={})
    webview.create_window = lambda *args, **kwargs: connection.send(('create', dict(webview.settings)))
    webview.start = lambda **kwargs: connection.send(('start', kwargs))
    try:
        with patch.dict('sys.modules', {'webview': webview}):
            log_window('fixture-url', start_args=start_args, settings=settings)
    finally:
        connection.close()


class LogWindowSpawnTests(unittest.TestCase):
    def test_fresh_spawn_applies_serialized_runtime_before_creating_window(self):
        context = multiprocessing.get_context('spawn')
        receiver, sender = context.Pipe(duplex=False)
        settings = {'WEBVIEW2_RUNTIME_PATH': '/fixture/webview2'}
        process = context.Process(target=_spawned_log_window, args=(sender, {'gui': 'edgechromium'}, settings))
        process.start()
        sender.close()
        try:
            self.assertTrue(receiver.poll(10), 'Log child did not reach window creation')
            self.assertEqual(receiver.recv(), ('create', {'WEBVIEW2_RUNTIME_PATH': '/fixture/webview2'}))
            self.assertTrue(receiver.poll(10), 'Log child did not reach backend startup')
            self.assertEqual(receiver.recv(), ('start', {'gui': 'edgechromium'}))
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            receiver.close()
            process.close()


class RecordedProcess:
    """Capture serialized spawn inputs without opening a native GUI."""

    def __init__(self, *, target, args, kwargs=None):
        self.target = target
        self.args, self.kwargs = pickle.loads(pickle.dumps((args, kwargs or {})))
        self.alive = False
        self.exitcode = None
        self.joins = []
        self.terminated = False

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def terminate(self):
        self.terminated = True
        self.alive = False
        self.exitcode = -15

    def join(self, timeout=None):
        self.joins.append(timeout)


class LogWindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.native = SimpleNamespace(start_args={}, settings={}, window_args={})
        self.app = SimpleNamespace(
            native=self.native, on_startup=MagicMock(), on_shutdown=MagicMock(),
            add_middleware=MagicMock(),
        )
        self.ui = MagicMock()
        self.ui.page.side_effect = lambda route: lambda function: function
        self.processes = []

        def process(**kwargs):
            child = RecordedProcess(**kwargs)
            self.processes.append(child)
            return child

        self.context = SimpleNamespace(Process=process)
        # Keep application construction, OS windows and server serving out of
        # this configuration test; launch/open_logs/shutdown remain real.
        self.stack.enter_context(patch('nicegui.app', self.app))
        self.stack.enter_context(patch('nicegui.ui', self.ui))
        self.stack.enter_context(patch('taskweave.application.service.Application'))
        self.controller = self.stack.enter_context(patch('taskweave.desktop.controller.DesktopController')).return_value
        self.stack.enter_context(patch('taskweave.infrastructure.agent_connection.AgentHost'))
        self.stack.enter_context(patch('taskweave.infrastructure.model.configured_model', return_value=None))
        self.stack.enter_context(patch('taskweave.desktop.dialogs.install_outside_click_guard'))
        self.stack.enter_context(patch('taskweave.desktop.bundle.bundled_browser_path', return_value=None))
        self.stack.enter_context(patch.object(launcher, 'finish_workspace_migration', return_value=False))
        self.get_context = self.stack.enter_context(patch.object(launcher.multiprocessing, 'get_context', return_value=self.context))
        self.stack.enter_context(patch.object(launcher.secrets, 'token_urlsafe', return_value='fixture-access-token'))
        self.launched = False

    async def asyncTearDown(self):
        if self.launched:
            await self.app.on_shutdown.call_args.args[0]()

    async def launch(self, platform='darwin', browser=False):
        with patch('sys.platform', platform), patch('builtins.print'):
            launcher.launch(home=self.home, port=18080, browser=browser)
        self.launched = True
        await self.app.on_startup.call_args.args[0]()

    async def test_windows_log_child_receives_selected_runtime_before_backend_start(self):
        runtime = self.home / 'webview2'
        runtime.mkdir()
        (runtime / 'msedgewebview2.exe').write_bytes(b'fixture')
        with patch('sys.executable', str(self.home / 'TaskWeave.exe')):
            await self.launch('win32')
        await self.controller.open_logs()
        self.get_context.assert_called_once_with('spawn')
        child = self.processes[0]
        self.assertIs(child.target, log_window)
        self.assertEqual(child.kwargs.get('start_args'), {'gui': 'edgechromium'})
        self.assertEqual(child.kwargs.get('settings'), {'WEBVIEW2_RUNTIME_PATH': str(runtime)})
        self.assertEqual(child.args, ('http://127.0.0.1:18080/logs?access=fixture-access-token',))

        events = []
        webview = SimpleNamespace(settings={})
        webview.create_window = lambda title, url, **kwargs: events.append(('create', dict(webview.settings), url))
        webview.start = lambda **kwargs: events.append(('start', kwargs))
        with patch.dict('sys.modules', {'webview': webview}):
            child.target(*child.args, **child.kwargs)
        self.assertEqual(events, [
            ('create', {'WEBVIEW2_RUNTIME_PATH': str(runtime)}, child.args[0]),
            ('start', {'gui': 'edgechromium'}),
        ])

    async def test_log_child_uses_meipass_runtime_selected_by_main_window(self):
        bundle = self.home / 'bundle'
        runtime = bundle / 'webview2'
        runtime.mkdir(parents=True)
        (runtime / 'msedgewebview2.exe').write_bytes(b'fixture')
        with patch('sys.executable', str(self.home / 'TaskWeave.exe')), patch('sys._MEIPASS', str(bundle), create=True):
            await self.launch('win32')
        await self.controller.open_logs()
        self.assertEqual(self.processes[0].kwargs.get('settings'), {'WEBVIEW2_RUNTIME_PATH': str(runtime)})

    async def test_macos_retains_platform_defaults_and_one_live_viewer(self):
        await self.launch()
        await self.controller.open_logs()
        await self.controller.open_logs()
        self.assertEqual(len(self.processes), 1)
        child = self.processes[0]
        self.assertEqual(child.kwargs.get('start_args'), {})
        self.assertEqual(child.kwargs.get('settings'), {})
        webview = SimpleNamespace(settings={}, create_window=MagicMock(), start=MagicMock())
        with patch.dict('sys.modules', {'webview': webview}):
            child.target(*child.args, **child.kwargs)
        webview.start.assert_called_once_with()
        await self.app.on_shutdown.call_args.args[0]()
        self.launched = False
        self.assertTrue(child.terminated)
        self.assertIn(5, child.joins)

    async def test_browser_mode_opens_log_tab_without_native_process(self):
        await self.launch(browser=True)
        await self.controller.open_logs()
        self.ui.navigate.to.assert_called_once_with('/logs', new_tab=True)
        self.assertEqual(self.processes, [])

    def test_child_backend_failure_propagates(self):
        error = RuntimeError('fixture backend failure')
        webview = SimpleNamespace(settings={}, create_window=MagicMock(), start=MagicMock(side_effect=error))
        with patch.dict('sys.modules', {'webview': webview}):
            with self.assertRaises(RuntimeError) as raised:
                log_window('fixture-url', start_args={'gui': 'edgechromium'}, settings={})
        self.assertIs(raised.exception, error)

    async def test_failed_child_is_reaped_reported_without_url_and_can_reopen(self):
        await self.launch()
        await self.controller.open_logs()
        failed = self.processes[0]
        failed.alive = False
        failed.exitcode = 1
        await self.controller.open_logs()
        self.assertEqual(len(self.processes), 2)
        self.assertTrue(failed.joins)
        rows, _ = self.controller.server_logs.after(minimum=logging.ERROR)
        text = '\n'.join(row for _, row in rows)
        self.assertIn('LOG_WINDOW_EXIT', text)
        self.assertIn('exitcode=1', text)
        self.assertNotIn('fixture-access-token', text)
        self.assertNotIn('http://', text)

    async def test_concurrent_reopen_after_child_exit_starts_only_one_replacement(self):
        await self.launch()
        await self.controller.open_logs()
        await asyncio.sleep(0)  # Let the monitor begin waiting for the live child.
        self.processes[0].alive = False
        self.processes[0].exitcode = 0
        await asyncio.gather(self.controller.open_logs(), self.controller.open_logs())
        self.assertEqual(len(self.processes), 2)

    async def test_shutdown_observes_child_exit_before_monitor_runs(self):
        await self.launch()
        await self.controller.open_logs()
        child = self.processes[0]
        child.alive = False
        child.exitcode = 1
        logs = self.controller.server_logs
        await self.app.on_shutdown.call_args.args[0]()
        self.launched = False
        self.assertTrue(child.joins)
        self.assertIn('LOG_WINDOW_EXIT exitcode=1', logs.path.read_text(encoding='utf-8'))

    async def test_shutdown_and_pending_reopen_finish_without_an_orphan(self):
        await self.launch()
        await self.controller.open_logs()
        await asyncio.sleep(0)
        self.processes[0].alive = False
        self.processes[0].exitcode = 0
        reopening = asyncio.create_task(self.controller.open_logs())
        await asyncio.sleep(0)
        outcomes = await asyncio.gather(reopening, self.app.on_shutdown.call_args.args[0](), return_exceptions=True)
        self.launched = False
        self.assertEqual(outcomes, [None, None])
        self.assertTrue(all(not child.alive for child in self.processes))
        count = len(self.processes)
        await self.controller.open_logs()
        self.assertEqual(len(self.processes), count)
