"""One-line scene selection and explicit history selection feed actual trials."""
import asyncio
import json
import tempfile
import unittest
from nicegui import ui
from nicegui.client import Client
from nicegui.page import page as page_route
from taskweave.application.service import Application
from taskweave.desktop.controller import DesktopController
from taskweave.presentation.state import DebugState


class DebugSources(unittest.TestCase):
    def test_new_or_existing_scene_is_an_explicit_selection(self):
        from taskweave.desktop.components.debug_sources import DebugSources
        async def scenario():
            with tempfile.TemporaryDirectory() as home, Application(home) as app:
                a = app.tasks.create('A')['task_id']
                step = app.steps.save(a, {'name': 'step'})
                state = DebugState()
                with Client(page_route('/debug-sources')):
                    sources = DebugSources(DesktopController(app), state, step, lambda: None, lambda: True)
                    await sources.render()
                    self.assertEqual(state.scene, {})
                    self.assertIn('新建现场', sources.scene.options.values())
        asyncio.run(scenario())

    def test_expired_selection_is_visible_and_is_not_silently_new(self):
        from taskweave.desktop.components.debug_sources import DebugSources
        async def scenario():
            with tempfile.TemporaryDirectory() as home, Application(home) as app:
                task = app.tasks.create('A')['task_id']
                step = app.steps.save(task, {'name': 'step'})
                state = DebugState(scene={'run_id': 'old', 'session_id': 'expired'})
                with Client(page_route('/debug-sources')):
                    sources = DebugSources(DesktopController(app), state, step, lambda: None, lambda: True)
                    await sources.render()
                    self.assertEqual(sources.scene.value, 'expired')
                    self.assertIn('已结束', sources.scene.options['expired'])
                    self.assertEqual(state.scene['run_id'], 'old')
        asyncio.run(scenario())


    def test_loop_result_selection_is_visible_after_restore(self):
        from taskweave.desktop.components.debug_sources import DebugSources
        class Metadata:
            async def dependency_sources(self, *args):
                return {'producer': {'name': '循环生产步骤', 'candidates': [
                    {'run_id': 'source', 'execution_path': '/root/loop/0/producer', 'label': '第一轮'},
                    {'run_id': 'source', 'execution_path': '/root/loop/1/producer', 'label': '第二轮'}]}}
        async def scenario():
            state = DebugState(result_sources={'producer': {'run_id': 'source', 'execution_path': '/root/loop/1/producer'}})
            step = {'step_id': 'consumer', 'task_id': 'task',
                    'bindings': {'x': {'ref': {'source': 'step', 'step_id': 'producer', 'pointer': ''}}}}
            client = Client(page_route('/debug-loop-result'))
            try:
                with client:
                    sources = DebugSources(Metadata(), state, step, lambda: None, lambda: True)
                    await sources.render_results()
                    control = next(el for el in client.elements.values() if isinstance(el, ui.select)
                                   and (el._props.get('label') or '').startswith('循环生产步骤'))
                    self.assertEqual(control.value, 1)
            finally:
                client.delete()
        asyncio.run(scenario())

    def test_unique_dependencies_require_no_result_selection(self):
        from taskweave.desktop.components.debug_sources import DebugSources
        class Metadata:
            async def dependency_sources(self, *args):
                return {
                    'a': {'name': '登录', 'candidates': [{'run_id': 'first', 'execution_path': None, 'label': 'first'}]},
                    'b': {'name': '编号', 'candidates': [{'run_id': 'second', 'execution_path': None, 'label': 'second'}]}}
        async def scenario():
            client = Client(page_route('/automatic-dependencies'))
            try:
                with client:
                    sources = DebugSources(Metadata(), DebugState(), {}, lambda: None, lambda: True)
                    await sources.render_results()
                    self.assertFalse(any(isinstance(el, ui.select) for el in sources.results.descendants()))
                    labels = [el.text for el in sources.results.descendants() if isinstance(el, ui.label)]
                    self.assertEqual(len(labels), 2)
                    self.assertTrue(all('自动使用' in text for text in labels))
            finally:
                client.delete()
        asyncio.run(scenario())

    def test_late_result_refresh_cannot_replace_newer_dependency_choices(self):
        from taskweave.desktop.components.debug_sources import DebugSources
        class Metadata:
            def __init__(self):
                self.started, self.release = asyncio.Event(), asyncio.Event()
                self.calls = 0
            async def dependency_sources(self, *args):
                self.calls += 1
                call = self.calls
                if call == 1:
                    self.started.set()
                    await self.release.wait()
                return {'producer': {'name': '旧结果' if call == 1 else '新结果', 'candidates': []}}
        async def scenario():
            metadata = Metadata()
            client = Client(page_route('/dependency-refresh-race'))
            try:
                with client:
                    sources = DebugSources(metadata, DebugState(), {}, lambda: None, lambda: True)
                    sources.results = ui.column()
                    pending = asyncio.create_task(sources.render_results())
                    await asyncio.wait_for(metadata.started.wait(), 2)
                    await sources.render_results()
                    metadata.release.set()
                    await pending
                    labels = [el.text for el in sources.results.descendants() if isinstance(el, ui.label)]
                    self.assertEqual(len(labels), 1)
                    self.assertTrue(labels[0].startswith('新结果'))
            finally:
                metadata.release.set()
                client.delete()
        asyncio.run(scenario())

    def test_manual_override_does_not_hide_other_output_candidates(self):
        from taskweave.desktop.components.debug_sources import DebugSources
        class Metadata:
            async def dependency_sources(self, step, *args):
                # A missing named output must not filter the data source after it is overridden.
                if 'manual' in step['bindings']:
                    return {'producer': {'name': '生产步骤', 'candidates': []}}
                return {'producer': {'name': '生产步骤', 'candidates': [
                    {'run_id': 'one', 'execution_path': '/', 'label': 'one'},
                    {'run_id': 'two', 'execution_path': '/', 'label': 'two'}]}}
        async def scenario():
            client = Client(page_route('/dependency-overrides'))
            try:
                with client:
                    step = {'bindings': {'manual': {'ref': {'source': 'step', 'step_id': 'producer', 'output': 'absent'}},
                                         'automatic': {'ref': {'source': 'step', 'step_id': 'producer'}}}}
                    sources = DebugSources(Metadata(), DebugState(), step, lambda: None, lambda: True)
                    sources.input_values = lambda: {'manual': False}
                    await sources.render_results()
                    controls = [el for el in sources.results.descendants() if isinstance(el, ui.select)]
                    self.assertEqual(len(controls), 1)
                    self.assertEqual(len(controls[0].options), 2)
            finally:
                client.delete()
        asyncio.run(scenario())


if __name__ == '__main__': unittest.main()
