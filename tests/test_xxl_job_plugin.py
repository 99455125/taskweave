"""XXL-JOB protocol and TaskWeave worker integration over loopback HTTP."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from taskweave.application.service import Application
from taskweave.infrastructure.sqlite_storage import uid
from taskweave.plugins.sdk import PluginError
from taskweave_xxl_job import XxlJobPlugin


TRIGGER = "xxl_job.trigger_job"
START = "xxl_job.start_schedule"
STOP = "xxl_job.stop_schedule"
TOKEN = "test-xxl-token"
PARAM = "private parameter"
SUCCESS = (200, b'{"code":200,"msg":null,"data":null}')


@contextmanager
def scheduler(*responses):
    received = []
    responses = iter(responses)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers["XXL-JOB-APPNAME"],
                             self.headers["XXL-JOB-ACCESS-TOKEN"], body))
            response = next(responses)
            if response is None:
                self.close_connection = True
                return
            if response == "stall":
                server.release.wait(timeout=5)
                return
            status, body = response
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.release = Event()
        thread = Thread(target=server.serve_forever, daemon=True, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/xxl-job-admin/", received
        finally:
            server.release.set()
            server.shutdown()
            thread.join()


def environment(base, **overrides):
    return {"xxl_job_profiles": {"test": {
        "base_url": base, "app_name": "sample-executor", "access_token_ref": "scheduler_token", "allow_http": True,
        **overrides,
    }}}


class XxlJobProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actions = XxlJobPlugin().actions()

    def context(self, base, **overrides):
        return SimpleNamespace(environment=environment(base, **overrides),
                               resolve_secret=lambda reference: TOKEN, cancelled=lambda: False)

    async def test_endpoints_payload_headers_and_acknowledgments(self):
        with scheduler(SUCCESS, SUCCESS, SUCCESS) as (base, received):
            ctx = self.context(base)
            inputs = {"profile": "test", "job_id": 17}
            self.assertEqual(await self.actions[TRIGGER].execute(ctx, {**inputs, "executor_param": ""}),
                             {"job_id": 17, "action": "trigger_job", "status": "submitted"})
            self.assertEqual(await self.actions[START].execute(ctx, inputs),
                             {"job_id": 17, "action": "start_schedule", "status": "enabled"})
            self.assertEqual(await self.actions[STOP].execute(ctx, inputs),
                             {"job_id": 17, "action": "stop_schedule", "status": "disabled"})
        self.assertEqual(received, [
            ("/xxl-job-admin/api/triggerJob", "sample-executor", TOKEN, {"id": 17, "executorParam": ""}),
            ("/xxl-job-admin/api/startJob", "sample-executor", TOKEN, {"id": 17}),
            ("/xxl-job-admin/api/stopJob", "sample-executor", TOKEN, {"id": 17}),
        ])

    async def test_invalid_config_or_missing_secret_stays_in_preflight(self):
        with scheduler() as (base, received):
            inputs = {"profile": "test", "job_id": 17}
            for ctx in [
                self.context(base + "?q=unsafe"),
                self.context(base, allow_http=False),
                self.context(base, timeout_seconds=True),
                self.context(base, app_name="app\r\nX-Forwarded: x"),
                self.context(base, access_token_ref=""),
            ]:
                with self.subTest(config=ctx.environment):
                    with self.assertRaises(PluginError) as raised:
                        await self.actions[START].preflight(ctx, inputs)
                    self.assertEqual(raised.exception.code, "XXL_JOB_CONFIG_INVALID")
            ctx = self.context(base)
            ctx.resolve_secret = lambda reference: ""
            with self.assertRaises(PluginError) as raised:
                await self.actions[START].preflight(ctx, inputs)
            self.assertEqual(raised.exception.code, "XXL_JOB_SECRET_UNAVAILABLE")
            self.assertEqual(received, [])

    async def test_ambiguous_responses_are_never_retried(self):
        scenarios = [
            None, (200, b"not-json"), (200, b'{"code":"200"}'),
            (200, b'{"code":500,"msg":"openapi invoke error: private parameter"}'),
            (502, b"upstream unavailable"), (408, b"request timed out"),
            (404, b"gateway error"), (200, b'{"code":500,"msg":"unknown write failure"}'),
            (200, b'{"code":500,"code":200,"msg":null}'),
            (200, b" " * 65536 + b'{"code":200}'), "stall",
        ]
        for index, response in enumerate(scenarios):
            with self.subTest(response_index=index), scheduler(response) as (base, received):
                with self.assertRaises(PluginError) as error:
                    await self.actions[TRIGGER].execute(self.context(base, timeout_seconds=1), {
                        "profile": "test", "job_id": 17, "executor_param": PARAM,
                    })
                self.assertEqual(error.exception.code, "XXL_JOB_EFFECT_UNKNOWN")
                self.assertNotIn(PARAM, str(error.exception))
                self.assertEqual(len(received), 1)


class XxlJobWorkerTests(unittest.TestCase):
    def trial(self, app, environment_id, source, capabilities):
        task = app.repositories.tasks.create_task("XXL-JOB")["task_id"]
        step = app.repositories.steps.save_step(task, {"step_content": source, "capabilities": capabilities})
        run = app.trial_step(step["step_id"], {}, uid(), environment_id)
        return run, step, app.coordinator.wait(run["run_id"], 20)

    def test_discovery_saved_outputs_and_reconciliation(self):
        rejection = (200, json.dumps({
            "code": 500, "msg": "invalid request, accessToken or appname invalid.",
            "data": f"{TOKEN} {PARAM}",
        }).encode())
        responses = (SUCCESS, SUCCESS, SUCCESS, rejection, SUCCESS, rejection, None)
        with scheduler(*responses) as (base, received), TemporaryDirectory() as home, patch.dict(
            os.environ, {"TASKWEAVE_TEST_XXL_TOKEN": TOKEN}
        ), Application(home) as app:
            self.assertNotIn(TRIGGER, app.registry.actions)
            app.configure_plugin("xxl_job", True)
            self.assertTrue({TRIGGER, START, STOP} <= app.registry.actions.keys())
            environment_id = app.repositories.environments.save_environment(
                "XXL-JOB", environment(base), {"scheduler_token": "env:TASKWEAVE_TEST_XXL_TOKEN"},
            )["environment_id"]
            trigger_line = f'await ctx.call("{TRIGGER}", {{"profile": "test", "job_id": 17, "executor_param": {PARAM!r}}})'
            start_line = f'await ctx.call("{START}", {{"profile": "test", "job_id": 17}})'
            stop_line = f'await ctx.call("{STOP}", {{"profile": "test", "job_id": 17}})'
            task = app.repositories.tasks.create_task("XXL-JOB receipts")["task_id"]
            step = app.repositories.steps.save_step(task, {
                "capabilities": [TRIGGER, START, STOP],
                "step_content": f"""async def run(ctx, inputs):
    trigger = {trigger_line}
    start = {start_line}
    stop = {stop_line}
    return ctx.result(data={{"trigger": trigger, "start": start, "stop": stop}})
""",
            })
            follower = app.repositories.steps.save_step(task, {
                "step_content": 'async def run(ctx, inputs):\n    return ctx.result(data=inputs["receipt"])',
                "bindings": {"receipt": {"ref": {
                    "source": "step", "step_id": step["step_id"], "pointer": "/trigger",
                }}},
            })
            for record in (step, follower):
                app.confirm_step_manual(record["step_id"], record["content_hash"], environment_id)
            run = app.create_run(task, environment_id=environment_id)
            app.coordinator.start(run["run_id"], uid(), mode="ALL")
            done = app.coordinator.wait(run["run_id"], 20)
            self.assertEqual(done["status"], "SUCCEEDED", done)
            saved = app.repositories.results.read_output(run["run_id"], step["step_id"], "data", app.registry)
            self.assertEqual([saved[key]["status"] for key in ("trigger", "start", "stop")],
                             ["submitted", "enabled", "disabled"])
            follower_data = app.repositories.results.read_output(
                run["run_id"], follower["step_id"], "data", app.registry,
            )
            self.assertEqual(follower_data, saved["trigger"])
            self.assertNotIn(PARAM, repr(saved))
            self.assertNotIn(TOKEN, repr(saved))
            self.assertEqual(received[0][3], {"id": 17, "executorParam": PARAM})

            for source, code, effect in [
                (f'async def run(ctx, inputs):\n    await ctx.call("{TRIGGER}", {{"profile":"test","job_id":17}})\n    return ctx.result()',
                 "SCHEMA_MISMATCH", "NOT_STARTED"),
                (f"async def run(ctx, inputs):\n    {trigger_line}\n    return ctx.result()",
                 "XXL_JOB_REJECTED", "NOT_STARTED"),
                (f"async def run(ctx, inputs):\n    {start_line}\n    {trigger_line}\n    return ctx.result()",
                 "XXL_JOB_REJECTED", "UNKNOWN"),
                (f"async def run(ctx, inputs):\n    {trigger_line}\n    return ctx.result()",
                 "XXL_JOB_EFFECT_UNKNOWN", "UNKNOWN"),
            ]:
                with self.subTest(code=code, effect=effect):
                    _, _, done = self.trial(app, environment_id, source, [TRIGGER, START])
                    attempt = done["attempts"][0]
                    self.assertEqual(attempt["error_code"], code, attempt)
                    self.assertEqual(attempt["effect_state"], effect, attempt)
                    self.assertNotIn(PARAM, repr(attempt))
                    self.assertNotIn(TOKEN, repr(attempt))
                    self.assertEqual(app.repositories.runs.has_unresolved_attempts(done["run_id"]),
                                     effect == "UNKNOWN")
                    if effect == "UNKNOWN":
                        with self.assertRaisesRegex(PluginError, "RECONCILIATION_REQUIRED"):
                            app.coordinator.start(done["run_id"], uid())
            self.assertEqual(len(received), len(responses))
