"""Packaged desktop resources and first-launch plugin configuration."""

import json
import os
from pathlib import Path
import sys


BUNDLED_PLUGINS = (
    'playwright', 'ocr', 'tidb', 'redis', 'utility', 'file', 'process', 'ssh',
    'bt_panel', 'wordpress', 'uniapp', 'miniprogram', 'pdf', 'dataset', 'excel', 'nacos', 'xxl_job',
)


def bundled_browser_path() -> Path | None:
    if not getattr(sys, 'frozen', False):
        return None
    roots = [Path(sys.executable).resolve().parent]
    if sys.platform == 'darwin':
        roots.insert(0, Path(sys.executable).resolve().parent.parent / 'Resources')
    if hasattr(sys, '_MEIPASS'):
        roots.insert(0, Path(sys._MEIPASS))
    return next((root / 'browsers' for root in roots if (root / 'browsers').is_dir()), None)


def initialize_bundled_plugins(home: Path, plugin_ids: tuple[str, ...]) -> bool:
    from taskweave.infrastructure.locking import InstanceLock
    from taskweave.plugins.manager import PluginManager

    manager = PluginManager(home)
    if manager.path.exists() or manager.path.is_symlink():
        manager.enabled()  # Report malformed existing configuration without replacing it.
        return False
    lock = InstanceLock(home / 'coordinator.lock')
    try:
        manager.registry(list(plugin_ids))  # Missing dependencies cannot produce a partial config.
        try:
            fd = os.open(manager.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            manager.enabled()
            return False
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'format': 1, 'enabled': list(plugin_ids)}, stream)
        return True
    finally:
        lock.close()


def record_startup_failure(home: Path, exc: Exception) -> Path | None:
    """Record public diagnostics even when GUI/server logging never initialized."""
    import logging
    from taskweave.core.validation import TaskError
    from taskweave.desktop.server_logs import ServerLogs

    code = exc.code if isinstance(exc, TaskError) else type(exc).__name__
    try:
        logs = ServerLogs(home)
        try:
            record = logging.LogRecord('taskweave.startup', logging.ERROR, __file__, 0,
                                       'startup failed [%s]', (code,), None)
            logs.handle(record)
            return logs.path
        finally:
            logs.close()
    except OSError:
        return None


def windows_main(argv=None):
    """Windows GUI entry with visible startup diagnostics and no console."""
    import argparse
    from taskweave.infrastructure.sqlite_storage import default_home

    parser = argparse.ArgumentParser(description='TaskWeave Windows')
    parser.add_argument('--home')
    parser.add_argument('--port', type=int)
    parser.add_argument('--browser', action='store_true')
    args = parser.parse_args(argv)
    home = Path(args.home or default_home()).expanduser().resolve()
    try:
        from taskweave.desktop.launcher import launch
        launch(home=home, port=args.port, browser=args.browser)
    except Exception as exc:
        import ctypes
        from taskweave.core.validation import TaskError

        code = exc.code if isinstance(exc, TaskError) else type(exc).__name__
        log = record_startup_failure(home, exc)
        if code == 'INSTANCE_RUNNING':
            detail = 'TaskWeave 已在运行，请切回已打开的窗口。'
        elif code == 'WEBVIEW2_RUNTIME_MISSING':
            detail = '未找到可用的 WebView2，请完整解压包含 webview2 目录的程序包。'
        elif isinstance(exc, OSError):
            detail = '无法访问工作空间，请确认目标磁盘存在、目录可写。可通过 TASKWEAVE_HOME 或 --home 指定目录。'
        else:
            detail = '启动失败，请查看启动日志。'
        diagnostic = f'日志：{log}' if log else '启动日志无法写入，请检查工作空间目录权限。'
        ctypes.windll.user32.MessageBoxW(None, f'{detail}\n错误：{code}\n工作空间：{home}\n{diagnostic}',
                                        'TaskWeave 无法启动', 0x10)
        return 1
    return 0


def main(argv=None):
    """macOS app entry after PyInstaller's child-process dispatch."""
    import argparse
    from taskweave.infrastructure.sqlite_storage import default_home

    parser = argparse.ArgumentParser(description='TaskWeave macOS')
    parser.add_argument('--home')
    parser.add_argument('--diagnose', action='store_true')
    args = parser.parse_args(argv)
    browsers = bundled_browser_path()
    if browsers is not None:
        os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(browsers)
    if args.diagnose:
        from importlib.metadata import entry_points
        from taskweave.plugins.manager import PluginManager
        registry = PluginManager(Path('.')).registry(list(BUNDLED_PLUGINS))
        print(json.dumps({
            'frozen': bool(getattr(sys, 'frozen', False)),
            'plugins': sorted(registry.versions),
            'entry_points': sorted(e.name for e in entry_points(group='taskweave.plugins')),
            'browser_bundled': browsers is not None,
        }))
        return 0
    home = Path(args.home or default_home()).expanduser().resolve()
    try:
        initialize_bundled_plugins(home, BUNDLED_PLUGINS)
        from taskweave.desktop.launcher import launch
        launch(home=home)
    except Exception as exc:
        # A native alert remains visible even when Finder has no terminal attached.
        from taskweave.core.validation import TaskError
        code = exc.code if isinstance(exc, TaskError) else type(exc).__name__
        log = record_startup_failure(home, exc)
        from AppKit import NSAlert
        alert = NSAlert.alloc().init()
        alert.setMessageText_('TaskWeave 无法启动')
        detail = f'日志：{log}' if log else '启动日志无法写入，请检查工作空间目录权限。'
        alert.setInformativeText_(f'错误：{code}\n工作空间：{home}\n{detail}\n已有数据保留。')
        alert.runModal()
        return 1
    return 0
