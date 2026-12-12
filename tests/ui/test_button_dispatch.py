"""Workbench's generic button helper delegates page-specific error handling."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from taskweave.core.validation import TaskError
from taskweave.desktop.workbench import Workbench


class ButtonDispatchTests(unittest.TestCase):
    def test_busy_state_preserves_business_enabled_flags_and_new_buttons(self):
        from nicegui import ui
        from nicegui.client import Client
        from nicegui.page import page
        client = Client(page('/busy-enabled-state'))
        handlers = {}
        native_button = ui.button
        def button(title, on_click, **kwargs):
            handlers[title] = on_click
            return native_button(title, on_click=on_click, **kwargs)
        async def scenario():
            with client, patch('taskweave.desktop.workbench.ui.button', side_effect=button):
                bench = Workbench.__new__(Workbench)
                bench.busy = False
                entered, release = asyncio.Event(), asyncio.Event()
                other_callback = AsyncMock()
                existing = bench.button('existing', other_callback)
                disabled_callback = AsyncMock()
                disabled = bench.button('business-disabled', disabled_callback)
                disabled.disable()
                created = []
                async def callback():
                    created.extend([bench.button('new-enabled', AsyncMock()), bench.button('new-disabled', AsyncMock())])
                    created[1].disable()
                    entered.set()
                    await release.wait()
                    existing.disable()
                action = bench.button('start', callback)
                click = handlers['start']
                other_click = handlers['existing']
                async def click_in_client():
                    with client:
                        await click()
                pending = asyncio.create_task(click_in_client())
                await asyncio.wait_for(entered.wait(), timeout=2)
                try:
                    self.assertTrue(action.enabled)
                    self.assertTrue(existing.enabled)
                    self.assertFalse(disabled.enabled)
                    self.assertTrue(created[0].enabled)
                    self.assertFalse(created[1].enabled)
                    await other_click()
                    other_callback.assert_not_awaited()
                finally:
                    release.set()
                    await pending
                self.assertFalse(bench.busy)
                self.assertFalse(existing.enabled)
                self.assertFalse(disabled.enabled)
                self.assertTrue(created[0].enabled)
                self.assertFalse(created[1].enabled)
                await handlers['business-disabled']()
                disabled_callback.assert_not_awaited()
                for control in (action, existing, disabled, *created):
                    self.assertNotIn('aria-busy', control._props)
                    self.assertNotIn('aria-disabled', control._props)
        try:
            asyncio.run(scenario())
        finally:
            client.delete()

    def test_unexpected_failure_propagates_after_settled_and_busy_cleanup(self):
        async def scenario():
            bench = Workbench.__new__(Workbench)
            bench.busy = False
            control = MagicMock(enabled=True, is_deleted=False)
            control.props.return_value = control
            settled = AsyncMock()
            async def callback():
                control.is_deleted = True
                raise OSError('storage unavailable')
            with patch('taskweave.desktop.workbench.ui') as fake_ui:
                fake_ui.button.return_value = control
                bench.button('fail', callback, on_settled=settled)
                with self.assertRaisesRegex(OSError, 'storage unavailable'):
                    await fake_ui.button.call_args.kwargs['on_click']()
                fake_ui.notify.assert_not_called()
            self.assertFalse(bench.busy)
            settled.assert_awaited_once_with()
            control.set_enabled.assert_not_called()
        asyncio.run(scenario())

    def test_overlapping_clicks_submit_once(self):
        async def scenario():
            workbench = object.__new__(Workbench)
            workbench.busy = False
            workbench._buttons = []
            control = MagicMock()
            control.enabled = True
            control.is_deleted = False
            control.props.return_value = control
            control.style.return_value = control
            calls, entered, release = [], asyncio.Event(), asyncio.Event()
            async def callback():
                calls.append("submit")
                entered.set()
                await release.wait()
            ui = MagicMock()
            ui.button.return_value = control
            with patch("taskweave.desktop.workbench.ui", ui):
                workbench.button("save", callback)
                click = ui.button.call_args.kwargs["on_click"]
                first = asyncio.create_task(click())
                await entered.wait()
                await click()
                release.set()
                await first
            self.assertEqual(calls, ["submit"])
            self.assertFalse(workbench.busy)

        asyncio.run(scenario())

    def test_failure_and_settled_callbacks_are_explicit_and_busy_state_recovers(self):
        async def scenario():
            workbench = object.__new__(Workbench)
            workbench.busy = False
            workbench._buttons = []
            control = MagicMock()
            control.enabled = True
            control.is_deleted = False
            control.props.return_value = control
            control.style.return_value = control
            ui = MagicMock()
            ui.button.return_value = control
            failure = AsyncMock()
            settled = AsyncMock()

            async def callback():
                raise TaskError("STEP_NOT_FOUND")

            with patch("taskweave.desktop.workbench.ui", ui):
                workbench.button("test", callback, on_failure=failure, on_settled=settled)
                await ui.button.call_args.kwargs["on_click"]()

            failure.assert_awaited_once()
            settled.assert_awaited_once_with()
            self.assertFalse(workbench.busy)
            control.set_enabled.assert_not_called()
            control.props.assert_called_with(remove='aria-busy aria-disabled')

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
