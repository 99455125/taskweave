"""Windows workspace selection, mandatory locks and native startup diagnostics."""
import json
import os
from pathlib import Path
import pickle
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

from taskweave.core.validation import TaskError
from taskweave.infrastructure.locking import InstanceLock
from taskweave.infrastructure.sqlite_storage import default_home


class WindowsStartupTests(unittest.TestCase):
    def test_windows_default_workspace_is_on_d_drive(self):
        with tempfile.TemporaryDirectory() as local:
            with patch('sys.platform', 'win32'), patch.dict(os.environ, {'LOCALAPPDATA': local, 'TASKWEAVE_HOME': ''}):
                self.assertEqual(str(default_home()), r'D:\taskweave\workspace')

    def test_explicit_environment_and_saved_location_keep_priority(self):
        with tempfile.TemporaryDirectory() as local:
            marker = Path(local) / 'taskweave-location.json'
            marker.write_text(json.dumps({'workspace_home': str(Path(local) / 'selected')}))
            with patch('sys.platform', 'win32'), patch.dict(os.environ, {'LOCALAPPDATA': local, 'TASKWEAVE_HOME': ''}):
                self.assertEqual(default_home(), (Path(local) / 'selected').resolve())
                with patch.dict(os.environ, {'TASKWEAVE_HOME': str(Path(local) / 'explicit')}):
                    self.assertEqual(default_home(), Path(local) / 'explicit')

    def test_competing_process_is_reported_and_lock_can_be_reacquired(self):
        script = """import json,sys
from pathlib import Path
from taskweave.infrastructure.locking import InstanceLock
from taskweave.core.validation import TaskError
try:
    lock = InstanceLock(Path(sys.argv[1]))
except TaskError as e:
    print(json.dumps({'error': e.code}))
except Exception as e:
    print(json.dumps({'unexpected': type(e).__name__}))
else:
    lock.close()
    print(json.dumps({'acquired': True}))
"""
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / 'coordinator.lock'
            owner = InstanceLock(path)
            try:
                outcome = subprocess.check_output([sys.executable, '-c', script, str(path)], text=True)
                self.assertEqual(json.loads(outcome), {'error': 'INSTANCE_RUNNING'})
            finally:
                owner.close()
            outcome = subprocess.check_output([sys.executable, '-c', script, str(path)], text=True)
            self.assertEqual(json.loads(outcome), {'acquired': True})

    def test_bundled_webview_path_reaches_serialized_window_settings(self):
        from taskweave.desktop.launcher import configure_windows_webview
        with tempfile.TemporaryDirectory() as root:
            runtime = Path(root) / 'webview2'
            runtime.mkdir()
            (runtime / 'msedgewebview2.exe').write_bytes(b'fixture')
            native = SimpleNamespace(start_args={}, settings={})
            with patch('sys.executable', str(Path(root) / 'TaskWeave.exe')):
                configure_windows_webview(native)
            child_settings = pickle.loads(pickle.dumps(native.settings))
            self.assertEqual(child_settings['WEBVIEW2_RUNTIME_PATH'], str(runtime))
            self.assertEqual(native.start_args['gui'], 'edgechromium')

    def test_windows_permission_error_is_visible_without_traceback(self):
        from taskweave.desktop.bundle import windows_main
        with tempfile.TemporaryDirectory() as home:
            dialog = MagicMock()
            with patch('taskweave.desktop.launcher.launch', side_effect=PermissionError('denied')), patch('ctypes.windll', dialog, create=True):
                self.assertEqual(windows_main(['--home', home]), 1)
            message = dialog.user32.MessageBoxW.call_args.args[1]
            self.assertIn(home, message)
            self.assertIn('PermissionError', message)
            self.assertNotIn('Traceback', message)
            self.assertTrue((Path(home) / 'logs/server.log').is_file())

    def test_existing_instance_gets_a_specific_native_message(self):
        from taskweave.desktop.bundle import windows_main
        with tempfile.TemporaryDirectory() as home:
            dialog = MagicMock()
            with patch('taskweave.desktop.launcher.launch', side_effect=TaskError('INSTANCE_RUNNING')), patch('ctypes.windll', dialog, create=True):
                self.assertEqual(windows_main(['--home', home]), 1)
            message = dialog.user32.MessageBoxW.call_args.args[1]
            self.assertIn('已在运行', message)
            self.assertIn(home, message)

    def test_windows_child_dispatch_precedes_desktop_import(self):
        class Dispatched(Exception):
            pass
        path = Path(__file__).resolve().parents[1] / 'packaging/windows/taskweave_launcher.py'
        with patch('multiprocessing.freeze_support', side_effect=Dispatched):
            with self.assertRaises(Dispatched):
                runpy.run_path(str(path), run_name='__main__')
