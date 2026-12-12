"""Playwright step images are saved through explicit outputs."""
import importlib.util
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


@unittest.skipUnless(importlib.util.find_spec('taskweave_playwright'), 'Browser extra is unavailable')
class PlaywrightResultArtifactsTests(unittest.IsolatedAsyncioTestCase):
    async def test_plugin_does_not_append_success_artifacts(self):
        from taskweave_playwright.plugin import PlaywrightPlugin

        self.assertFalse(hasattr(PlaywrightPlugin(), 'result_artifacts'))

    async def test_failure_records_touched_popup_state_without_capturing_an_image(self):
        from taskweave_playwright.results import failure_results

        popup = SimpleNamespace(screenshot=AsyncMock(), is_closed=lambda: False)
        ctx = SimpleNamespace(_playwright_result_pages=[('operator', popup)],
                              allocate_file=AsyncMock(), emit=Mock())
        page_state = {'title': 'Popup'}
        with patch('taskweave_playwright.results.snapshot', AsyncMock(return_value=page_state)) as observe:
            artifacts = await failure_results(ctx, None)

        observe.assert_awaited_once_with(popup)
        ctx.emit.assert_called_once_with('BrowserFailureSnapshot', {'role': 'operator', 'snapshot': page_state})
        popup.screenshot.assert_not_awaited()
        ctx.allocate_file.assert_not_awaited()
        self.assertEqual(artifacts, [])
