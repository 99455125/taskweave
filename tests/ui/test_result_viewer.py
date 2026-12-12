"""ResultViewer keeps table validation and display wiring isolated."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
from nicegui import ui
from nicegui.client import Client
from nicegui.page import page
from taskweave.core.validation import TaskError

from taskweave.desktop.components.result_viewer import ResultViewer


class ResultViewerTests(unittest.TestCase):
    def test_stale_render_deletes_unopened_result_dialog(self):
        client = Client(page('/result-stale-render'))
        async def scenario():
            with client:
                async def call(operation, **params):
                    if operation == 'run.get':
                        return {'results': [{'attempt_id': 'attempt', 'result_id': 'data', 'locator': 'data'}]}
                    return {'name': 'data', 'data': {'message': 'saved'}, 'views': [
                        {'title': '摘要', 'renderer': 'json', 'pointer': ''}]}
                viewer = ResultViewer(SimpleNamespace(call=call, result_renderers={}), ui.button)
                held, release = asyncio.Event(), asyncio.Event()
                current = True
                render = viewer.render_result_view
                async def delayed(*args):
                    await render(*args)
                    held.set()
                    await release.wait()
                async def open_result():
                    with client:
                        await viewer.step_result_dialog({'run_id': 'run'}, {'name': '步骤'}, 'attempt',
                            is_current=lambda: current)
                with patch.object(viewer, 'render_result_view', side_effect=delayed):
                    pending = asyncio.create_task(open_result())
                    try:
                        await asyncio.wait_for(held.wait(), 3)
                        self.assertTrue(any(isinstance(e, ui.dialog) for e in client.elements.values()))
                        current = False
                    finally:
                        release.set()
                    await pending
                self.assertFalse(any(isinstance(e, ui.dialog) for e in client.elements.values()))
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_default_result_lifecycle_opens_dialog_and_read_errors_propagate(self):
        client = Client(page('/result-default-lifecycle'))
        async def scenario():
            with client:
                async def call(operation, **params):
                    if operation == 'run.get':
                        return {'results': [{'attempt_id': 'attempt', 'result_id': 'data', 'locator': 'data'}]}
                    return {'name': 'data', 'data': {'message': 'saved'}}
                controller = SimpleNamespace(call=call, result_renderers={})
                viewer = ResultViewer(controller, ui.button)
                await viewer.step_result_dialog({'run_id': 'run'}, {'name': '步骤'}, 'attempt')
                dialogs = [e for e in client.elements.values() if isinstance(e, ui.dialog)]
                self.assertEqual(len(dialogs), 1)
                self.assertTrue(dialogs[0].value)
                self.assertTrue(any('saved' in (getattr(e, 'content', '') or '') for e in dialogs[0].descendants()))
                async def fail_read(operation, **params):
                    if operation == 'run.get':
                        return await call(operation, **params)
                    raise TaskError('RESULT_READ_FAILED')
                with patch.object(controller, 'call', side_effect=fail_read):
                    with self.assertRaises(TaskError) as failure:
                        await viewer.step_result_dialog({'run_id': 'run'}, {'name': '步骤'}, 'attempt')
                self.assertEqual(failure.exception.code, 'RESULT_READ_FAILED')
                self.assertEqual([e for e in client.elements.values() if isinstance(e, ui.dialog)], dialogs)
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_output_backed_image_view_uses_saved_file_without_reading_business_pointer(self):
        async def scenario():
            async def call(operation, **params):
                if operation == 'run.get':
                    return {'results': [{'attempt_id': 'attempt', 'result_id': 'data', 'locator': 'data'},
                                        {'attempt_id': 'attempt', 'result_id': 'image', 'locator': 'capture'}]}
                if params['result_id'] == 'data':
                    return {'name': 'data', 'data': [1, 2], 'views': [
                        {'title': '步骤截图', 'renderer': 'playwright.screenshot', 'output': 'capture'}]}
                return {'name': 'capture', 'path': '/saved/capture.png', 'media_type': 'image/png'}
            viewer = ResultViewer(SimpleNamespace(call=call, result_renderers={
                'playwright.screenshot': {'type': 'image'}}), MagicMock())
            viewer.render_result_view = AsyncMock()
            test_ui = MagicMock()
            test_ui.dialog.return_value.is_deleted = False
            with patch('taskweave.desktop.components.result_viewer.ui', test_ui):
                await viewer.step_result_dialog({'run_id': 'run'}, {'name': 'Step'}, 'attempt')
            args = viewer.render_result_view.await_args.args
            self.assertEqual(args[:2], ('image', {'output': 'capture'}))
            self.assertEqual(args[2]['capture']['path'], '/saved/capture.png')
        asyncio.run(scenario())

    def test_table_renderer_builds_columns_and_rows(self):
        async def scenario():
            ui = MagicMock()
            viewer = ResultViewer(MagicMock(), MagicMock())
            payload = {"columns": [{"key": "name", "label": "名称"}], "rows": [{"name": "alpha"}]}
            with patch("taskweave.desktop.components.result_viewer.ui", ui):
                await viewer.render_result_view("table", payload, {})
            kwargs = ui.table.call_args.kwargs
            self.assertEqual(kwargs["columns"][0]["label"], "名称")
            self.assertEqual(kwargs["rows"][0]["name"], "alpha")

        asyncio.run(scenario())

    def test_invalid_table_shape_fails_before_render(self):
        async def scenario():
            ui = MagicMock()
            viewer = ResultViewer(MagicMock(), MagicMock())
            with patch("taskweave.desktop.components.result_viewer.ui", ui):
                with self.assertRaisesRegex(ValueError, "columns 和 rows"):
                    await viewer.render_result_view("table", {"rows": "bad"}, {})
            ui.table.assert_not_called()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
