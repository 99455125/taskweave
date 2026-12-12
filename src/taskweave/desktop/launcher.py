"""Start one loopback server and an optional native window; safe under spawn."""

import asyncio
import json
import logging
import multiprocessing
import os
from pathlib import Path
import secrets
import socket
import sys
from contextlib import suppress
from copy import deepcopy
import time
from uuid import UUID


def install_client_trace(client, workbench, *, native, requested_view):
    """Observe lifecycle events only; never log URLs, form values or exception bodies."""
    logger = logging.getLogger(__name__)
    views = {'home', 'planning', 'tasks', 'editor', 'sequences', 'executions', 'plugins',
             'marketplace', 'environment', 'settings', 'run', 'history'}
    disconnected_at = None
    tab_id = None

    def record(event, *, error=None):
        nonlocal tab_id, disconnected_at
        current_tab = getattr(client, 'tab_id', None)
        if current_tab is not None:
            try:
                tab_id = str(UUID(current_tab))
            except (ValueError, TypeError, AttributeError):
                tab_id = None
        payload = {
            'event': event, 'client_id': client.id, 'tab_id': tab_id,
            'native': bool(native), 'has_socket': client.has_socket_connection,
            'view': workbench.page if workbench.page in views else 'unknown',
            'requested_view': requested_view if requested_view in views else 'unknown',
            'has_task': bool(workbench.task_id), 'has_step': bool(workbench.step_id),
            'debug': bool(getattr(workbench, '_debug_visible', False)),
        }
        if event == 'socket_disconnected':
            disconnected_at = time.monotonic()
        elif event == 'connected' and disconnected_at is not None:
            payload['since_disconnect_ms'] = round((time.monotonic() - disconnected_at) * 1000, 1)
            disconnected_at = None
        if error is not None:
            payload['error_type'] = type(error).__name__
            from taskweave.core.validation import TaskError
            if isinstance(error, TaskError):
                import re
                if isinstance(error.code, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', error.code):
                    payload['error_code'] = error.code
        logger.log(logging.WARNING if error is not None else logging.INFO,
                   'UI_LIFECYCLE %s', json.dumps(payload, ensure_ascii=False))

    client.on_connect(lambda: record('connected'))
    client.on_disconnect(lambda: record('socket_disconnected'))
    client.on_delete(lambda: record('client_deleted'))
    record('page_created')
    return record


def tab_reload_state(storage):
    """Detach copied tab data and use the mapping actually held by storage."""
    storage['workbench_reload'] = deepcopy(storage.get('workbench_reload', {}))
    return storage['workbench_reload']


def select_local_port():
    """Ask the OS for a free IPv4 loopback port, matching the server host."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def finish_workspace_migration(home):
    """Remove the old tree only when this launch uses the configured new tree."""
    from taskweave.infrastructure.sqlite_storage import workspace_location_file
    location = workspace_location_file()
    if not location.exists():
        return False
    location_data = json.loads(location.read_text(encoding='utf-8'))
    configured = Path(location_data.get('workspace_home', '')).expanduser().resolve()
    old_value = location_data.get('remove_after_restart')
    old = Path(old_value).expanduser().resolve() if old_value else None
    if configured != Path(home).resolve() or old is None or old == configured or not old.exists():
        return False
    import shutil
    shutil.rmtree(old)
    location_data.pop('remove_after_restart', None)
    location.write_text(json.dumps(location_data, ensure_ascii=False), encoding='utf-8')
    return True


def configure_windows_webview(native):
    """Forward the selected runtime through NiceGUI's spawned window config."""
    native.start_args["gui"] = "edgechromium"
    candidates = [
        Path(sys.executable).parent / "webview2",
        Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "webview2",
    ]
    fixed = next((path for path in candidates
                  if (path / "msedgewebview2.exe").is_file()), None)
    if fixed is not None:
        native.settings["WEBVIEW2_RUNTIME_PATH"] = str(fixed)
        logging.getLogger(__name__).info('WINDOWS_WEBVIEW2_RUNTIME source=bundled path=%s', fixed)
        return
    from importlib import import_module
    from taskweave.core.validation import TaskError
    if import_module('webview.platforms.winforms').renderer != 'edgechromium':
        raise TaskError('WEBVIEW2_RUNTIME_MISSING', '未找到可用的 WebView2，请完整解压包含 webview2 目录的程序包。')


def launch(home=None, port=None, browser=False):
    multiprocessing.freeze_support()
    from taskweave.desktop.bundle import bundled_browser_path
    bundled_browsers = bundled_browser_path()
    if bundled_browsers is not None:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(bundled_browsers)
    try:
        from nicegui import app, ui

        if not browser:
            import webview  # noqa: F401
    except ImportError as exc:
        from taskweave.core.validation import TaskError

        raise TaskError(
            "GUI_DEPENDENCY_MISSING",
            "使用 uv run --extra gui taskweave workbench 安装并运行界面",
        ) from exc
    if not browser and sys.platform == 'win32':
        configure_windows_webview(app.native)
    from taskweave.application.service import Application
    from taskweave.desktop.controller import DesktopController
    from taskweave.desktop.security import LocalAccess
    from taskweave.desktop.workbench import Workbench
    from taskweave.infrastructure.model import HttpModel, configured_model
    from taskweave.infrastructure.sqlite_storage import default_home

    home = Path(home or default_home()).resolve()
    if home is not None:
        try:
            finish_workspace_migration(home)
        except (OSError, ValueError):
            logging.getLogger(__name__).warning('旧工作空间将在下次启动继续清理')
    port = port if port is not None else select_local_port()
    token = secrets.token_urlsafe(32)
    url = f"http://127.0.0.1:{port}/?access={token}"
    holder = {}
    from taskweave.desktop.server_logs import ServerLogs, log_window, render_logs
    logs = ServerLogs(home)
    logs.protect(token)
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(logs)
    viewer = None
    viewer_monitor = None
    viewer_lock = asyncio.Lock()
    closing = False

    async def monitor_log_window(process):
        while process.is_alive():
            await asyncio.sleep(0.2)
        process.join()
        if process.exitcode:
            logging.getLogger(__name__).error('LOG_WINDOW_EXIT exitcode=%s', process.exitcode)

    async def open_logs():
        nonlocal viewer, viewer_monitor
        if browser:
            ui.navigate.to('/logs', new_tab=True)
            return
        async with viewer_lock:
            if closing or (viewer is not None and viewer.is_alive()):
                return
            if viewer_monitor is not None:
                await viewer_monitor
            viewer = multiprocessing.get_context('spawn').Process(
                target=log_window, args=(f'http://127.0.0.1:{port}/logs?access={token}',),
                kwargs={'start_args': dict(app.native.start_args), 'settings': dict(app.native.settings)},
            )
            viewer.start()
            viewer_monitor = asyncio.create_task(monitor_log_window(viewer))

    async def startup():
        if 'application' not in holder:
            model = workbench_model()
            logs.protect(getattr(model, 'api_key', None))
            holder["application"] = await asyncio.to_thread(Application, home, model)
        holder["controller"] = DesktopController(holder["application"])
        holder["controller"].native = not browser
        holder["controller"].open_logs = open_logs
        holder["controller"].server_logs = logs
        from taskweave.infrastructure.agent_connection import AgentHost
        holder['agent_host'] = AgentHost(holder['application'])
        holder['agent_host'].__enter__()
        loop = asyncio.get_running_loop()
        clients = holder.setdefault('review_clients', {})
        async def show_review(kind, identity):
            from taskweave.core.validation import TaskError
            current = next((client for client in reversed(list(clients.values())) if client.has_socket_connection), None)
            if current is None:
                raise TaskError('REVIEW_UI_UNAVAILABLE', '请打开工作台后重试')
            with current:
                await holder['controller'].open_review(kind, identity)
        def open_review(kind, identity):
            from concurrent.futures import TimeoutError as FutureTimeout
            from taskweave.core.validation import TaskError
            future = asyncio.run_coroutine_threadsafe(show_review(kind, identity), loop)
            try:
                future.result(timeout=10)
            except FutureTimeout as exc:
                future.cancel()
                raise TaskError('REVIEW_UI_UNAVAILABLE', '工作台暂未响应，请在执行列表查看验收') from exc
        holder['application'].agent.review_opener = open_review
        logging.getLogger(__name__).info('服务启动，监听 127.0.0.1:%s', port)

    def workbench_model():
        model = configured_model()
        settings_path = home / "model.json"
        if settings_path.exists():
            settings = json.loads(settings_path.read_text())
            if settings.get("url") and settings.get("model"):
                model = HttpModel(
                    settings["url"],
                    settings["model"],
                    settings.get("api_key") or os.getenv(settings.get("key_env", "")),
                )
        return model

    async def shutdown():
        nonlocal closing
        async with viewer_lock:
            closing = True
            if viewer and viewer.is_alive():
                if viewer_monitor is not None:
                    viewer_monitor.cancel()
                    with suppress(asyncio.CancelledError):
                        await viewer_monitor
                viewer.terminate()
                await asyncio.to_thread(viewer.join, 5)
            elif viewer_monitor is not None:
                await viewer_monitor
        if holder.get('agent_host'):
            await asyncio.to_thread(holder.pop('agent_host').__exit__, None, None, None)
        if holder.get("application"):
            await asyncio.to_thread(holder.pop("application").close)
        root_logger.removeHandler(logs)
        root_logger.setLevel(previous_level)
        logs.close()

    # Frozen desktop failures must reach the outer native alert before opening
    # a window; NiceGUI reports asynchronous startup failures in the background.
    if getattr(sys, 'frozen', False):
        try:
            model = workbench_model()
            logs.protect(getattr(model, 'api_key', None))
            holder['application'] = Application(home, model)
        except Exception:
            root_logger.removeHandler(logs)
            root_logger.setLevel(previous_level)
            logs.close()
            raise

    app.on_startup(startup)
    app.on_shutdown(shutdown)
    app.add_middleware(LocalAccess, token=token, port=port)

    @ui.page('/logs')
    async def log_page():
        render_logs(logs, holder["controller"].open_path)

    @ui.page("/")
    async def index(view: str = "home", task_id: str | None = None, step_id: str | None = None, debug: bool = False):
        client = ui.context.client
        holder['review_clients'][client.id] = client
        client.on_delete(lambda: holder['review_clients'].pop(client.id, None))
        def write_route(payload):
            import json
            client.run_javascript("""
                const url = new URL(window.location.href);
                for (const [key, value] of Object.entries(PAYLOAD)) {
                    if (value) url.searchParams.set(key, value); else url.searchParams.delete(key);
                }
                window.history.replaceState(null, '', url);
            """.replace("PAYLOAD", json.dumps(payload)))
        workbench = Workbench(holder["controller"], route_writer=write_route)
        trace = install_client_trace(ui.context.client, workbench, native=not browser, requested_view=view)
        # Register shell connection handlers before the handshake, then bind
        # this tab's volatile recovery data before building any editable form.
        await ui.context.client.connected()
        workbench.attach_reload_state(tab_reload_state(app.storage.tab))
        try:
            await workbench.restore_route(view, task_id, step_id, debug)
        except Exception as exc:
            trace('route_restore_failed', error=exc)
            logging.getLogger(__name__).exception("无法恢复上次页面")
            ui.notify("上次页面已不可用，已返回工作台。", type="warning")
        await workbench.paint()
        trace('page_ready')
        if not browser:

            async def native_ready():
                try:
                    size = await asyncio.wait_for(app.native.main_window.get_size(), 10)
                    print(
                        json.dumps(
                            {
                                "native_window_ready": True,
                                "size": size,
                                "platform": sys.platform,
                            }
                        ),
                        flush=True,
                    )
                except (TimeoutError, RuntimeError):
                    print(
                        json.dumps(
                            {"native_window_ready": False, "platform": sys.platform}
                        ),
                        flush=True,
                    )

            ui.context.client.on_connect(native_ready)
            if ui.context.client.has_socket_connection:
                asyncio.create_task(native_ready())

    if not browser:
        app.native.window_args.update(url=url, min_size=(860, 600))
    from taskweave.desktop.dialogs import install_outside_click_guard

    install_outside_click_guard()
    if not getattr(sys, 'frozen', False):
        print(
            json.dumps({"url": url, "home": str(home), "native": not browser}), flush=True
        )
    ui.run(
        host="127.0.0.1",
        port=port,
        native=not browser,
        window_size=None if browser else (1280, 850),
        title="TaskWeave · 任务织流",
        show=False,
        reload=False,
        language="zh-CN",
        show_welcome_message=False,
        fastapi_docs=False,
    )
