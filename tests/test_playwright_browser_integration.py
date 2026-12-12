"""Plugin contracts and real Chromium tests against a loopback site."""

import asyncio
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from taskweave.application.service import Application
from taskweave.core.ports import (
    ModelReply,
    Scope,
)
from taskweave.core.validation import TaskError
from taskweave.infrastructure.storage import Results
from taskweave.infrastructure.sqlite_storage import uid
from taskweave.plugins.registry import Registry
from tests._plugin_fixture import TextPlugin
from tests.fixtures.browser_site import make_site


@unittest.skipUnless(
    importlib.util.find_spec("taskweave_playwright"),
    "Install browser extra to run Chromium integration tests",
)
class BrowserTests(unittest.TestCase):
    def test_page_steps_save_only_declared_screenshot_views(self):
        open_page = f'''async def run(ctx, inputs):
    await ctx.call("playwright.page_open", {{"url": {self.url!r}}})
'''
        plain = self.step(open_page + '    return ctx.result(data=[1, 2])', ['playwright.page_open'])
        explicit = self.step(open_page + '''    capture = await ctx.call("playwright.page_screenshot", {})
    output = ctx.output("playwright.image", "capture", capture)
    views = [{"title": "页面截图", "renderer": "playwright.screenshot", "output": "capture"}]
    return ctx.result(data=[1, 2], outputs=[output], views=views)
''', ['playwright.page_open', 'playwright.page_screenshot', 'playwright.image'])
        for trial, step in ((True, plain), (False, plain), (True, explicit), (False, explicit)):
            if trial:
                done = self.trial(step)
            else:
                self.app.steps.confirm_manual(step['step_id'], step['content_hash'])
                run = self.app.runs.create(step['task_id'], environment_id=self.env)
                self.app.runs.start(run['run_id'], uid())
                done = self.app.coordinator.wait(run['run_id'])
            self.assertEqual(done['status'], 'SUCCEEDED', done)
            self.assertEqual(self.app.runs.output(done['run_id'], step['step_id']), [1, 2])
            saved = [self.app.runs.read_result(ref['result_id']) for ref in done['results']]
            data = next(item for item in saved if item.get('name') == 'data')
            self.assertEqual(data['data'], [1, 2])
            views = data.get('views', [])
            if step is not explicit:
                self.assertEqual(saved, [data])
                self.assertEqual(views, [])
                continue
            self.assertEqual(views, [{'title': '页面截图', 'renderer': 'playwright.screenshot', 'output': 'capture'}])
            picture = next(item for item in saved if item.get('name') == 'capture')
            self.assertEqual(picture['media_type'], 'image/png')
            self.assertTrue(Path(picture['path']).read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="taskweave-browser-")
        self.app = Application(self.tmp.name)
        self.app.configure_plugin("playwright", True)
        self.env = self.app.repositories.environments.save_environment(
            "Browser", {"browser": {"headless": True, "timeout_ms": 5000}}
        )["environment_id"]
        self.server, self.state = make_site()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.app.close()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.tmp.cleanup()

    def step(self, source, caps, *, bindings=None):
        task = self.app.repositories.tasks.create_task("Browser test")
        return self.app.repositories.steps.save_step(
            task["task_id"], {"step_content": source, "capabilities": caps, "bindings": bindings or {}}
        )

    def trial(self, step, inputs=None):
        run = self.app.trial_step(step["step_id"], inputs or {}, uid(), self.env)
        return self.app.coordinator.wait(run["run_id"])

    def test_failed_trial_controller_can_close_browser_and_export_logs(self):
        from taskweave.desktop.controller import DesktopController
        step = self.step('async def run(ctx, inputs):\n    await ctx.call("playwright.page_open", {"url": "'+self.url+'"})\n    await ctx.call("playwright.page_click", {"selector": "#absent"})\n    return ctx.result(data={})', ['playwright.page_open','playwright.page_click'])
        run = self.trial(step)
        self.assertEqual(run['status'],'FAILED',run)
        self.assertTrue(self.app.coordinator.process.is_alive())
        controller = DesktopController(self.app)
        feedback = asyncio.run(controller.trial_feedback(run['run_id'],step['step_id']))
        self.assertEqual(feedback['status'],'FAILED')
        self.assertTrue(feedback['trial_logs'])
        pid = self.app.coordinator.process.pid
        revised = asyncio.run(controller.save_draft(step['task_id'], {**step, 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=await ctx.call("playwright.page_title", {}))', 'capabilities': ['playwright.page_title']}, step))
        repeated = asyncio.run(controller.repeat_trial(revised, run['run_id']))
        finished = self.app.coordinator.wait(repeated['run_id'])
        self.assertEqual(finished['status'], 'SUCCEEDED')
        self.assertEqual(self.app.coordinator.process.pid, pid)
        self.assertEqual(self.app.repositories.runs.run_details(run['run_id'])['status'], 'FAILED')
        run = finished
        asyncio.run(controller.call('run.control',run_id=run['run_id'],command_id=uid(),operation='abandon'))
        self.assertIsNone(self.app.coordinator.process)

    def test_trial_and_formal_sessions_retained_until_explicit_end(self):
        task = self.app.repositories.tasks.create_task("Retained browser")["task_id"]
        sources = [
            'async def run(ctx, inputs):\n    return ctx.result(data=await ctx.call("playwright.page_open", {"url": "'+self.url+'"}))',
            'async def run(ctx, inputs):\n    return ctx.result(data=await ctx.call("playwright.page_title", {}))',
        ]
        steps = []
        worker_pid = None
        for index in range(5):
            step = self.app.repositories.steps.save_step(task, {"name":str(index), "step_content":sources[0 if index == 0 else 1], "capabilities":["playwright.page_open", "playwright.page_title"]})
            trial = self.trial(step)
            self.assertEqual(trial["status"], "SUCCEEDED", trial)
            self.assertTrue(self.app.coordinator.process.is_alive())
            if worker_pid is None: worker_pid = self.app.coordinator.process.pid
            self.assertEqual(self.app.coordinator.process.pid, worker_pid)
            if index > 0:
                self.assertEqual(self.app.runs.output(trial["run_id"], step["step_id"]), {"title": "Browser test"})
            step = self.app.confirm_step(step["step_id"], trial["attempts"][0]["attempt_id"], step["content_hash"])
            steps.append(step)
        run = self.app.create_run(task, {}, self.env)
        self.app.coordinator.start(run['run_id'],uid(),mode='UNTIL',target_step_id=steps[2]['step_id'])
        paused = self.app.coordinator.wait(run['run_id'])
        self.assertEqual(paused['status'],'PAUSED')
        self.assertEqual(len(paused['attempts']),3)
        pid = self.app.coordinator.process.pid
        self.app.coordinator.start(run['run_id'],uid(),mode='UNTIL',target_step_id=steps[4]['step_id'])
        completed = self.app.coordinator.wait(run['run_id'])
        self.assertEqual(completed['status'],'SUCCEEDED')
        self.assertEqual(len(completed['attempts']),5)
        self.assertEqual(self.app.coordinator.process.pid,pid)
        self.assertTrue(self.app.coordinator.process.is_alive())
        self.app.coordinator.control(run['run_id'],uid(),'abandon')
        self.assertIsNone(self.app.coordinator.process)
        self.assertEqual(self.app.repositories.runs.run(run['run_id'])['status'],'SUCCEEDED')

    def trial_submission(self):
        step = self.step(
            """async def run(ctx, inputs):
    await ctx.call("playwright.page_open", {"url": inputs["url"]})
    previous = await ctx.call("playwright.page_text", {"selector": "#receipt"})
    if not previous["text"]:
        await ctx.call("playwright.page_fill", {"selector": "#name", "value": "test"})
        await ctx.call("playwright.page_click", {"selector": "#submit"})
    await ctx.call("playwright.page_wait", {"selector": "#receipt:not(:empty)"})
    receipt = await ctx.call("playwright.page_text", {"selector": "#receipt"})
    return ctx.result(data={"receipt": receipt["text"]})
""",
            ["playwright.page_open", "playwright.page_text", "playwright.page_fill",
             "playwright.page_click", "playwright.page_wait"],
            bindings={"url": {"literal": self.url}},
        )
        done = self.trial(step, {"url": self.url})
        self.assertEqual(done["status"], "SUCCEEDED", done)
        self.assertEqual(self.app.runs.output(done["run_id"], step["step_id"]), {"receipt": "1"})
        self.assertEqual(self.state["count"], 1)
        return self.app.confirm_step(step["step_id"], done["attempts"][0]["attempt_id"], step["content_hash"])

    def test_real_browser_workflow_saved_files_and_no_duplicate_submit(self):
        first = self.trial_submission()
        second = self.app.steps.save(first["task_id"], {
            "step_content": """async def run(ctx, inputs):
    await ctx.call("playwright.page_open", {"url": inputs["url"]})
    await ctx.call("playwright.page_assert_text", {"selector": "#receipt", "text": inputs["receipt"]})
    image = await ctx.call("playwright.page_screenshot", {})
    file = await ctx.call("playwright.page_download", {"selector": "#download"})
    return ctx.result(data={"received": inputs["receipt"]}, outputs=[
        ctx.output("playwright.image", "capture", image),
        ctx.output("playwright.download", "download", file),
    ])
""",
            "bindings": {
                "url": {"literal": self.url},
                "receipt": {"ref": {"source": "step", "step_id": first["step_id"], "pointer": "/receipt"}},
            },
            "capabilities": ["playwright.page_open", "playwright.page_assert_text",
                             "playwright.page_screenshot", "playwright.page_download",
                             "playwright.image", "playwright.download"],
        })
        trial = self.trial(second, {"url": self.url, "receipt": "1"})
        self.assertEqual(trial["status"], "SUCCEEDED", trial)
        self.app.confirm_step(second["step_id"], trial["attempts"][0]["attempt_id"], second["content_hash"])
        run_id = self.app.create_run(first["task_id"], environment_id=self.env)["run_id"]
        self.app.runs.start(run_id, uid(), mode="NEXT")
        paused = self.app.runs.wait(run_id)
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(self.app.runs.output(run_id, first["step_id"]), {"receipt": "1"})
        self.app.runs.start(run_id, uid())
        done = self.app.runs.wait(run_id)
        self.assertEqual(done["status"], "SUCCEEDED", done)
        self.assertEqual(self.state["count"], 1)
        self.assertEqual(self.app.runs.output(run_id, second["step_id"]), {"received": "1"})
        self.assertEqual(sum(ref["kind"] == "file" for ref in done["results"]), 2)
        image = self.app.runs.output(run_id, second["step_id"], "capture")
        download = self.app.runs.output(run_id, second["step_id"], "download")
        self.assertEqual(Path(image["path"]).read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(Path(download["path"]).read_text(), "count\n1\n")

    def test_role_isolation_and_session_reused_between_steps(self):
        source = """async def run(ctx, inputs):
    await ctx.call("playwright.page_open", {"url": inputs["url"], "role": "a"})
    await ctx.call("playwright.page_fill", {"selector": "#name", "value": "Role A", "role": "a"})
    await ctx.call("playwright.page_open", {"url": inputs["url"], "role": "b"})
    return ctx.result()
"""
        step = self.step(source, ["playwright.page_open", "playwright.page_fill"])
        done = self.trial(step, {"url": self.url})
        self.assertEqual(done["status"], "SUCCEEDED", done)
        sessions = self.app.coordinator.context_sessions(step['task_id'])
        self.assertEqual([r['run_id'] for r in sessions], [done['run_id']])
        self.app.confirm_step(step['step_id'], done['attempts'][0]['attempt_id'], step['content_hash'])
        following = self.app.repositories.steps.save_step(step['task_id'], {'step_content': 'async def run(ctx, inputs):\n    return ctx.result()', 'capabilities': ['playwright.page_open']})
        observed = self.app.coordinator.collect_context(done['run_id'], following['step_id'], 'playwright.page', {'role': 'a'})
        self.assertTrue(observed)
        # Direct resource test on the public resource provider validates DOM isolation.
        from taskweave.infrastructure.resource_sessions import Resources, PluginContext
        from taskweave.core.ports import Scope

        async def inspect():
            scope = Scope(step["task_id"], uid(), step["step_id"], uid())
            resources = Resources(self.app.registry)
            results = Results(self.tmp.name, scope, self.app.registry)
            pc = PluginContext(
                scope,
                results,
                resources,
                {"browser": {"headless": True}},
                {},
                threading.Event(),
                lambda *a: None,
            )
            resources.context = pc
            try:
                a = await resources.acquire("playwright.session", "a")
                b = await resources.acquire("playwright.session", "b")
                await a["page"].goto(self.url)
                await b["page"].goto(self.url)
                await a["page"].fill("#name", "private A")
                await a["context"].add_cookies(
                    [{"name": "role", "value": "A", "url": self.url}]
                )
                self.assertEqual(await b["page"].input_value("#name"), "")
                self.assertEqual(await b["context"].cookies(), [])
                self.assertIs(await resources.acquire("playwright.session", "a"), a)
            finally:
                await resources.release_all()

        asyncio.run(inspect())

    def test_failure_keeps_page_diagnostics_without_saving_an_image(self):
        # Keep short timeout only for this intentionally absent-element scenario.
        self.app.repositories.environments.save_environment(
            "Browser",
            {"browser": {"headless": True, "timeout_ms": 700}},
            environment_id=self.env,
        )
        source = """async def run(ctx, inputs):
    await ctx.call("playwright.page_open", {"url": inputs["url"]})
    await ctx.call("playwright.page_click", {"selector": "#absent"})
    return ctx.result()
"""
        step = self.step(source, ["playwright.page_open", "playwright.page_click"])
        done = self.trial(step, {"url": self.url})
        self.assertEqual(done["status"], "FAILED", done)
        attempt = done["attempts"][0]
        self.assertEqual(attempt["effect_state"], "UNKNOWN")
        self.assertIsNone(self.app.repositories.results.receipt(attempt))
        self.assertFalse(done['results'])
        events = self.app.repositories.runs.events(done['run_id'])
        self.assertTrue(any(event['kind'] == 'BrowserFailureSnapshot' for event in events), events)
        advice = asyncio.run(self.app.authoring.diagnose(attempt["attempt_id"]))
        self.assertEqual(advice[0]["code"], "CHECK_BROWSER_STATE")
        with self.assertRaises(TaskError):
            self.app.coordinator.start(
                done["run_id"], uid(), retry_step_id=step["step_id"]
            )

    def test_search_snapshot_failure_repair_and_retained_page(self):
        from taskweave.desktop.controller import DesktopController
        controller = DesktopController(self.app)
        caps = [cap for cap in self.app.registry.actions if cap.startswith('playwright.')]
        first = self.step('async def run(ctx, inputs):\n    await ctx.call("playwright.page_open", {"url": inputs["url"]})\n    return ctx.result()', caps)
        opened = self.trial(first, {'url': self.url + '/search'})
        self.assertEqual(opened['status'], 'SUCCEEDED', opened)
        self.app.confirm_step(first['step_id'], opened['attempts'][0]['attempt_id'], first['content_hash'])
        second = self.app.repositories.steps.save_step(first['task_id'], {'capabilities': caps, 'step_content': 'async def run(ctx, inputs):\n    await ctx.call("playwright.page_input_value", {"selector": "#old-query"})\n    return ctx.result()'})
        failed = self.trial(second)
        self.assertEqual(failed['attempts'][0]['error_code'], 'LOCATOR_HIDDEN')
        pid = self.app.coordinator.process.pid
        feedback = asyncio.run(controller.trial_feedback(failed['run_id'], second['step_id']))
        self.assertEqual(feedback['failed_action']['action_id'], 'playwright.page_input_value')
        self.assertEqual(feedback['failed_action']['selector'], '#old-query')
        self.assertTrue(feedback['failure_snapshots'])
        contexts, status = asyncio.run(controller.repair_contexts(second, failed['run_id'], feedback))
        self.assertTrue(status['available'], status)
        data = json.loads(contexts[0]['content'])
        self.assertNotIn('old-query', [item['id'] for item in data['elements']])
        query = next(item for item in data['elements'] if item['id'] == 'search-editor')
        self.assertTrue(query['editable'])
        self.assertEqual(query['match_count'], 1)
        self.assertTrue(data['captured_at'])
        self.assertEqual(data['frames'][1]['frame_selector'], '#embedded')
        source = """async def run(ctx, inputs):
    query = {"kind": "role", "value": "textbox", "name": "Search query"}
    await ctx.call("playwright.page_fill", {"selector": query, "value": "查询文本"})
    actual = await ctx.call("playwright.page_input_value", {"selector": query})
    assert actual["value"] == "查询文本"
    await ctx.call("playwright.page_assert_value", {"selector": query, "value": "查询文本"})
    await ctx.call("playwright.page_click", {"selector": {"kind": "role", "value": "button", "name": "Search"}})
    await ctx.call("playwright.page_assert_title", {"text": "查询文本"})
    await ctx.call("playwright.page_assert_url", {"url": "**/search-results?query=**"})
    await ctx.call("playwright.page_assert_text", {"selector": "#results", "text": "查询文本"})
    return ctx.result(data={"query": actual["value"]})
"""
        class Model:
            requests = []
            def capabilities(self): return {}
            async def complete(model, messages, tools, contract, *, request_limit_bytes=None):
                model.requests.append(json.loads(json.dumps(messages)))
                return ModelReply(source, 'Use observed visible controls')
        model = Model()
        self.app.authoring.model = model
        proposal = asyncio.run(self.app.authoring.generate(second['step_id'], second['content_hash'], feedback=feedback, contexts=[{"captures": [{"items": contexts}]}], use_history=True))
        prompt = json.loads(model.requests[-1][-1]['content'])
        self.assertEqual(json.loads(prompt['contexts'][0]['captures'][0]['items'][0]['content'])['captured_at'], data['captured_at'])
        self.assertIn('不要根据常见网站习惯猜测选择器', json.dumps(model.requests[-1], ensure_ascii=False))
        revised = asyncio.run(controller.save_draft(first['task_id'], {**second, 'step_content': proposal['proposed_content']}, second))
        repeated = asyncio.run(controller.repeat_trial(revised, failed['run_id']))
        done = self.app.coordinator.wait(repeated['run_id'])
        self.assertEqual(done['status'], 'SUCCEEDED', done)
        self.assertEqual(self.app.coordinator.process.pid, pid)
        self.assertEqual(self.app.repositories.runs.run_details(failed['run_id'])['status'], 'FAILED')
        new_contexts, _ = asyncio.run(controller.repair_contexts(revised, repeated['run_id'], feedback))
        self.assertIn('Results', json.loads(new_contexts[0]['content'])['title'])
        self.assertNotEqual(json.loads(new_contexts[0]['content'])['captured_at'], data['captured_at'])

    def test_disable_plugin_leaves_core_usable(self):
        step = self.step(
            'async def run(ctx, inputs):\n    return ctx.result(data=await ctx.call("playwright.page_title", {}))\n',
            ["playwright.page_title"],
        )
        self.app.configure_plugin("playwright", False)
        with self.assertRaisesRegex(TaskError, "playwright.page_title"):
            self.app.validate_step(step["step_id"])
        self.assertNotIn("playwright", self.app.registry.versions)
        plain = self.step('async def run(ctx, inputs):\n    return ctx.result(data={"value": 42})', [])
        trial = self.trial(plain)
        self.assertEqual(trial["status"], "SUCCEEDED", trial)
        self.app.confirm_step(plain["step_id"], trial["attempts"][0]["attempt_id"], plain["content_hash"])
        run_id = self.app.create_run(plain["task_id"])["run_id"]
        self.app.runs.start(run_id, uid())
        done = self.app.runs.wait(run_id)
        self.assertEqual(done["status"], "SUCCEEDED", done)
        self.assertEqual(self.app.runs.output(run_id, plain["step_id"]), {"value": 42})

    def test_page_context_ai_read_tool_and_manual_proposal(self):
        source = 'async def run(ctx, inputs):\n    return ctx.result(data=await ctx.call("playwright.page_inspect", {}))\n'
        step = self.step(source, ["playwright.page_inspect"])
        contexts = asyncio.run(
            self.app.authoring.collect_context(
                step["step_id"], "playwright.page", {"url": self.url}, self.env
            )
        )
        observed = json.loads(contexts["items"][0]["content"])
        self.assertEqual(observed["title"], "Browser test")
        self.assertTrue(observed["elements"])
        self.assertTrue(all("value" not in element for element in observed["elements"]))
        from taskweave.core.ports import ToolCall

        class Model:
            calls = 0

            def capabilities(self):
                return {"tools": True, "images": False}

            async def complete(model, messages, tools, contract, *, request_limit_bytes=None):
                model.calls += 1
                if model.calls == 1:
                    self.assertIn("playwright.page_inspect", [t.id for t in tools])
                    return ModelReply(
                        tool_calls=(
                            ToolCall(
                                "observe", "playwright.page_inspect", {"url": self.url}
                            ),
                        )
                    )
                self.assertIn("Browser test", messages[-1]["content"])
                return ModelReply(source, "Observed title")

        model = Model()
        self.app.authoring.model = model
        proposal = asyncio.run(
            self.app.authoring.generate(
                step["step_id"],
                step["content_hash"],
                contexts=[{"captures": [contexts]}],
                environment_id=self.env,
            )
        )
        self.assertEqual(proposal["proposed_content"], source)
        self.assertEqual(model.calls, 2)
        self.assertEqual(
            self.app.repositories.steps.step(step["step_id"])["validation_state"], "DRAFT"
        )
        self.assertEqual(self.trial(step)["status"], "SUCCEEDED")
        self.assertEqual(model.calls, 2)

    def test_third_party_plugin_contributes_without_core_changes(self):
        registry = Registry([TextPlugin()])
        contributions = registry.contributions(["text.upper"])
        self.assertEqual(len(contributions), 1)
        self.assertTrue(any("text.upper" in c.instructions for c in contributions))

    def test_paused_worker_context_observes_existing_page(self):
        source = 'async def run(ctx, inputs):\n    await ctx.call("playwright.page_open", {"url": inputs["url"]})\n    return ctx.result()\n'
        step = self.step(source, ["playwright.page_open"])
        done = self.trial(step, {"url": self.url})
        self.assertEqual(done["status"], "SUCCEEDED")
        self.app.confirm_step(
            step["step_id"], done["attempts"][0]["attempt_id"], step["content_hash"]
        )
        second = self.app.repositories.steps.save_step(
            step["task_id"],
            {"step_content": "async def run(ctx, inputs):\n    return ctx.result()\n"},
        )
        done = self.trial(second)
        self.app.confirm_step(
            second["step_id"], done["attempts"][0]["attempt_id"], second["content_hash"]
        )
        # Save bindings for the first step and re-confirm current source.
        current = self.app.repositories.steps.step(step["step_id"])
        current = self.app.repositories.steps.save_step(
            step["task_id"],
            {**current, "bindings": {"url": {"literal": self.url}}},
            step["step_id"],
            current["content_hash"],
        )
        done = self.trial(current, {"url": self.url})
        self.app.confirm_step(
            current["step_id"],
            done["attempts"][0]["attempt_id"],
            current["content_hash"],
        )
        run = self.app.create_run(step["task_id"], environment_id=self.env)
        self.app.coordinator.start(run["run_id"], uid(), mode="NEXT")
        self.assertEqual(self.app.coordinator.wait(run["run_id"])["status"], "PAUSED")
        items = self.app.dispatch(
            "context.read",
            {
                "step_id": step["step_id"],
                "provider_id": "playwright.page",
                "run_id": run["run_id"],
            },
        )
        self.assertEqual(json.loads(items["items"][0]["content"])["title"], "Browser test")
        with self.assertRaises(TaskError):
            self.app.configure_plugin("playwright", False)
        self.app.coordinator.start(run["run_id"], uid())
        self.assertEqual(
            self.app.coordinator.wait(run["run_id"])["status"], "SUCCEEDED"
        )

    def test_manual_submission_checked_before_automated_submit(self):
        # Actual browser interaction outside the task represents manual takeover.
        from taskweave.infrastructure.resource_sessions import PluginContext, Resources

        async def human_interaction():
            resources = Resources(self.app.registry)
            scope = Scope(uid(), uid(), uid(), uid())
            pc = PluginContext(
                scope,
                Results(self.tmp.name, scope, self.app.registry),
                resources,
                {"browser": {"headless": False}},
                {},
                threading.Event(),
                lambda *a: None,
            )
            resources.context = pc
            try:
                session = await resources.acquire("playwright.session", "operator")
                page = session["page"]
                await page.goto(self.url)
                await self.app.registry.actions["playwright.page_handoff"].execute(
                    pc, {}
                )
                await page.click("#submit")
                await page.wait_for_selector("#receipt:not(:empty)")
            finally:
                await resources.release_all()

        asyncio.run(human_interaction())
        self.assertEqual(self.state["count"], 1)
        step = self.trial_submission()
        run_id = self.app.create_run(step["task_id"], environment_id=self.env)["run_id"]
        self.app.runs.start(run_id, uid())
        done = self.app.runs.wait(run_id)
        self.assertEqual(done["status"], "SUCCEEDED", done)
        self.assertEqual(self.app.runs.output(run_id, step["step_id"]), {"receipt": "1"})
        self.assertEqual(self.state["count"], 1)

    def test_post_submit_worker_loss_requires_external_query(self):
        source = """async def run(ctx, inputs):
    await ctx.call("playwright.page_open", {"url": inputs["url"]})
    await ctx.call("playwright.page_click", {"selector": "#submit"})
    await ctx.call("playwright.page_wait", {"selector": "#receipt:not(:empty)"})
    await ctx.call("playwright.page_wait", {"selector": "#never", "timeout_ms": 10000})
    return ctx.result()
"""
        step = self.step(
            source,
            [
                "playwright.page_open",
                "playwright.page_click",
                "playwright.page_wait",
                "playwright.page_wait",
            ],
        )
        run = self.app.trial_step(step["step_id"], {"url": self.url}, uid(), self.env)
        deadline = time.monotonic() + 45
        while self.state["count"] == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(
            self.state["count"], 1, self.app.repositories.runs.run_details(run["run_id"])
        )
        self.app.coordinator.process.terminate()
        done = self.app.coordinator.wait(run["run_id"])
        self.assertEqual(done["status"], "INTERRUPTED")
        self.assertEqual(done["attempts"][0]["status"], "UNKNOWN")
        with self.assertRaises(TaskError):
            self.app.coordinator.start(run["run_id"], uid())
        from urllib.request import urlopen

        with urlopen(self.url + "/state") as response:
            state = json.load(response)
        self.assertEqual(state, {"count": 1})
        self.app.coordinator.reconcile(
            done["attempts"][0]["attempt_id"],
            "completed",
            "Confirmed a single submission via /state",
            uid(),
        )
        self.app.coordinator.start(run["run_id"], uid())
        self.assertEqual(
            self.app.coordinator.wait(run["run_id"])["status"], "SUCCEEDED"
        )
        self.assertEqual(self.state["count"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
