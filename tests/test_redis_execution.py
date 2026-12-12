"""Redis integration with real loopback servers and the TaskWeave worker."""

from contextlib import ExitStack
import os
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from taskweave.application.service import Application
from taskweave.infrastructure.sqlite_storage import uid

SERVER = shutil.which("redis-server")
CLI = shutil.which("redis-cli")


def local_ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in sockets]


class RedisFixture:
    def __init__(self, stack, cluster=True):
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        count = 3 if cluster else 1
        ports = local_ports(count * 2)
        self.ports = sorted(ports[:count])
        for port, bus in zip(self.ports, ports[count:]):
            directory = self.home / str(port)
            directory.mkdir()
            options = [
                SERVER, "--bind", "127.0.0.1", "--port", str(port), "--dir", str(directory),
                "--save", "", "--appendonly", "no",
            ]
            if cluster:
                options += ["--cluster-enabled", "yes", "--cluster-port", str(bus),
                            "--cluster-config-file", "nodes.conf"]
            log = stack.enter_context((directory / "server.log").open("wb"))
            process = subprocess.Popen(options, stdout=log, stderr=subprocess.STDOUT)
            stack.callback(self.stop, process)
        for port in self.ports:
            self.wait_for(port, ["PING"], "PONG")
        self.nodes = [f"127.0.0.1:{port}" for port in self.ports]
        if cluster:
            subprocess.run([CLI, "--cluster", "create", *self.nodes, "--cluster-yes"],
                           check=True, capture_output=True, timeout=20)
            for port in self.ports:
                self.wait_for(port, ["CLUSTER", "INFO"], "cluster_state:ok")

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)

    def call(self, port, *tokens):
        return subprocess.run([CLI, "-e", "-h", "127.0.0.1", "-p", str(port), *tokens],
                              check=True, capture_output=True, text=True, timeout=4).stdout.strip()

    def wait_for(self, port, tokens, expected):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if expected in self.call(port, *tokens):
                    return
            except subprocess.CalledProcessError:
                pass
            time.sleep(0.05)
        raise RuntimeError(f"Redis did not become ready on {port}")

    def config(self, **values):
        return {
            "redis_mode": "cluster" if len(self.ports) > 1 else "standalone",
            "redis_tls": False,
            **({"redis_startup_nodes": self.nodes} if len(self.ports) > 1 else
               {"redis_host": "127.0.0.1", "redis_port": self.ports[0]}),
            **values,
        }


@unittest.skipUnless(SERVER and CLI, "redis-server and redis-cli are required for live integration")
class RedisExecutionTests(unittest.TestCase):
    def run_step(self, app, environment, capabilities, code, status="SUCCEEDED"):
        task = app.repositories.tasks.create_task("Redis 验收")["task_id"]
        step = app.repositories.steps.save_step(task, {"capabilities": capabilities, "step_content": code})
        run = app.trial_step(step["step_id"], {}, uid(), environment)
        finished = app.coordinator.wait(run["run_id"], 30)
        self.assertEqual(finished["status"], status, finished)
        return run, step, finished

    def test_cluster_worker_data_and_management_with_saved_results(self):
        from redis.crc import key_slot

        with ExitStack() as stack:
            cluster = RedisFixture(stack)
            home = stack.enter_context(tempfile.TemporaryDirectory())
            keys = ["test:{first}", "test:{second}"]
            if key_slot(keys[0].encode()) // 5461 == key_slot(keys[1].encode()) // 5461:
                keys[1] = next(f"test:{{{index}}}" for index in range(20)
                               if key_slot(f"test:{{{index}}}".encode()) // 5461
                               != key_slot(keys[0].encode()) // 5461)
            with Application(home) as app:
                app.configure_plugin("redis", True)
                environment = app.repositories.environments.save_environment("redis", cluster.config())["environment_id"]
                source = f'''async def run(ctx, inputs):
    ping = await ctx.call("redis.test_connection", {{}})
    first = await ctx.call("redis.execute", {{"command": "SET", "args": [{keys[0]!r}, "initial", "EX", 120]}})
    second = await ctx.call("redis.execute", {{"command": "SET", "args": [{keys[1]!r}, "other-node"]}})
    old = await ctx.call("redis.execute", {{"command": "SET", "args": [{keys[0]!r}, "updated", "GET", "KEEPTTL"]}})
    same = await ctx.call("redis.query", {{"command": "MGET", "args": [{keys[0]!r}, {keys[0]!r} + ":missing"]}})
    ttl = await ctx.call("redis.query", {{"command": "TTL", "args": [{keys[0]!r}]}})
    config = await ctx.call("redis.execute", {{"command": "CONFIG", "args": ["SET", "timeout", 42], "target": "node", "node": {cluster.nodes[0]!r}}})
    status = await ctx.call("redis.execute", {{"command": "CLUSTER", "args": ["INFO"], "target": "primaries"}})
    scan = await ctx.call("redis.scan", {{"match": "test:*"}})
    seen = list(scan["keys"])
    while not scan["done"]:
        scan = await ctx.call("redis.scan", {{"match": "test:*", "cursors": scan["cursors"]}})
        seen.extend(scan["keys"])
    report = {{"passed": True, "message": "已核对缓存", "tables": [status["table"]]}}
    return ctx.result(data={{"ping": ping, "first": first, "second": second, "old": old, "same": same, "ttl": ttl,
                            "config": config, "status": status, "seen": seen, "report": report}},
                      views=[{{"title": "集群节点", "renderer": "redis.table", "pointer": "/status/table"}},
                             {{"title": "核对报告", "renderer": "redis.verification", "pointer": "/report"}}])'''
                run, step, finished = self.run_step(app, environment, [
                    "redis.test_connection", "redis.query", "redis.execute", "redis.scan"
                ], source)
                data = app.repositories.results.read_output(run["run_id"], step["step_id"], "data", app.registry)
                self.assertEqual(len(data["ping"]["nodes"]), 3)
                self.assertNotEqual(data["first"]["nodes"][0]["node"], data["second"]["nodes"][0]["node"])
                self.assertEqual(data["old"]["reply"], "initial")
                self.assertEqual(data["same"]["reply"], ["updated", None])
                self.assertGreater(data["ttl"]["reply"], 0)
                self.assertCountEqual(data["seen"], keys)
                self.assertEqual([row["status"] for row in data["status"]["nodes"]], ["SUCCEEDED"] * 3)
                saved = finished["results"][0]["result_id"]
                self.assertEqual(cluster.call(cluster.ports[0], "CONFIG", "GET", "timeout"), "timeout\n42")
                self.assertEqual(cluster.call(cluster.ports[1], "CONFIG", "GET", "timeout"), "timeout\n0")

                _, _, failed = self.run_step(app, environment, ["redis.query"], f'''async def run(ctx, inputs):
    return ctx.result(data=await ctx.call("redis.query", {{"command": "MGET", "args": {keys!r}}}))''', "FAILED")
                self.assertEqual(failed["attempts"][0]["error_code"], "REDIS_CROSS_SLOT")

                _, _, failed = self.run_step(app, environment, ["redis.query"], f'''async def run(ctx, inputs):
    return ctx.result(data=await ctx.call("redis.query", {{"command": "SET", "args": [{keys[0]!r}, "forbidden"]}}))''', "FAILED")
                self.assertEqual(failed["attempts"][0]["error_code"], "REDIS_READ_ONLY_REQUIRED")

                _, _, failed = self.run_step(app, environment, ["redis.execute"], '''async def run(ctx, inputs):
    return ctx.result(data=await ctx.call("redis.execute", {"command": "FLUSHALL"}))''', "FAILED")
                self.assertEqual(failed["attempts"][0]["error_code"], "REDIS_TARGET_REQUIRED")
                self.assertEqual(sum(int(cluster.call(port, "DBSIZE")) for port in cluster.ports), 2)

                _, _, _ = self.run_step(app, environment, ["redis.execute"], f'''async def run(ctx, inputs):
    return ctx.result(data=await ctx.call("redis.execute", {{"command": "FLUSHALL", "target": "node", "node": {data["first"]["nodes"][0]["node"]!r}}}))''')
                self.assertEqual(sum(int(cluster.call(port, "DBSIZE")) for port in cluster.ports), 1)
            with Application(home) as app:
                restored = app.repositories.results.read_result(saved, app.registry)
                self.assertEqual([view["renderer"] for view in restored["views"]], [
                    "redis.table", "redis.verification"])

    def test_partial_management_failure_persists_node_evidence(self):
        with ExitStack() as stack:
            cluster = RedisFixture(stack)
            home = stack.enter_context(tempfile.TemporaryDirectory())
            for port in cluster.ports:
                rules = ["-config"] if port == cluster.ports[1] else []
                cluster.call(port, "ACL", "SETUSER", "worker", "on", ">test-password",
                             "~*", "+@all", *rules)
            with Application(home) as app:
                app.configure_plugin("redis", True)
                environment = app.repositories.environments.save_environment("redis", cluster.config(
                    redis_username="worker", redis_password="test-password"))["environment_id"]
                _, _, failed = self.run_step(app, environment, ["redis.execute"], '''async def run(ctx, inputs):
    return ctx.result(data=await ctx.call("redis.execute", {
        "command": "CONFIG", "args": ["SET", "timeout", 31], "target": "all"}))''', "FAILED")
                attempt = failed["attempts"][0]
                self.assertEqual(attempt["error_code"], "REDIS_EXECUTE_PARTIAL")
                self.assertEqual(attempt["effect_state"], "UNKNOWN")
                refs = app.repositories.results.refs_for_attempt(attempt["attempt_id"])
                self.assertEqual(refs[0]["handler_id"], "redis.command_failure")
                evidence = app.repositories.results.read_result(refs[0]["result_id"], app.registry)["data"]
                self.assertEqual([node["status"] for node in evidence["nodes"]],
                                 ["SUCCEEDED", "FAILED", "SUCCEEDED"])
                self.assertEqual(evidence["nodes"][1]["error_code"], "REDIS_PERMISSION_DENIED")
                self.assertNotIn("test-password", repr(evidence))

    def test_standalone_and_binary_reply(self):
        with ExitStack() as stack:
            server = RedisFixture(stack, cluster=False)
            home = stack.enter_context(tempfile.TemporaryDirectory())
            subprocess.run([CLI, "-h", "127.0.0.1", "-p", str(server.ports[0]),
                            "-x", "SET", "test:binary"], input=b"\xff\x00", check=True, capture_output=True)
            with Application(home) as app:
                app.configure_plugin("redis", True)
                environment = app.repositories.environments.save_environment("redis", server.config())["environment_id"]
                run, step, _ = self.run_step(app, environment, ["redis.query"], '''async def run(ctx, inputs):
    return ctx.result(data=await ctx.call("redis.query", {"command": "GET", "args": ["test:binary"]}))''')
                result = app.repositories.results.read_output(run["run_id"], step["step_id"], "data", app.registry)
                self.assertEqual(result["reply"], {"encoding": "base64", "data": "/wA="})

    def test_real_ask_and_moved_follow_the_current_owner(self):
        from redis.crc import key_slot
        from taskweave_redis.commands import prepare_command
        from taskweave_redis.configuration import configuration
        from taskweave_redis.transport import RedisSession
        from tests.test_redis_plugin import context

        with ExitStack() as stack:
            cluster = RedisFixture(stack)
            ctx = context(cluster.config())
            session = RedisSession(configuration(ctx), stack)
            stack.callback(session.close)
            key = "moving-key"
            command = prepare_command(ctx, {"command": "GET", "args": [key]})
            source = session.route(command)
            destination = next(port for port in cluster.ports if port != source.port)
            source_id = cluster.call(source.port, "CLUSTER", "MYID")
            destination_id = cluster.call(destination, "CLUSTER", "MYID")
            slot = str(key_slot(key.encode()))
            cluster.call(destination, "CLUSTER", "SETSLOT", slot, "IMPORTING", source_id)
            cluster.call(source.port, "CLUSTER", "SETSLOT", slot, "MIGRATING", destination_id)
            actual, result = session.run(source, command, True, True, lambda: None)
            self.assertEqual((actual.port, result), (destination, None))
            for port in [destination, source.port, *(
                port for port in cluster.ports if port not in {destination, source.port}
            )]:
                cluster.call(port, "CLUSTER", "SETSLOT", slot, "NODE", destination_id)
            cluster.call(destination, "SET", key, "new-owner")
            actual, result = session.run(source, command, True, True, lambda: None)
            self.assertEqual((actual.port, result), (destination, b"new-owner"))

    def test_worker_binds_prior_results_and_resolves_acl_password(self):
        with ExitStack() as stack:
            server = RedisFixture(stack, cluster=False)
            home = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(patch.dict(os.environ, {"TASKWEAVE_REDIS_TEST_ACL_PASSWORD": "worker-example-password"}))
            with Application(home) as app:
                app.configure_plugin("redis", True)
                environment = app.repositories.environments.save_environment("redis", server.config(), {
                    "redis-test-password": "env:TASKWEAVE_REDIS_TEST_ACL_PASSWORD",
                })["environment_id"]
                task = app.repositories.tasks.create_task("Redis 输入绑定与 ACL")["task_id"]
                first = app.repositories.steps.save_step(task, {
                    "name": "准备缓存键",
                    "step_content": """async def run(ctx, inputs):
    return ctx.result(data={"key": "cache:绑定", "value": "value with spaces"})
""",
                })
                second = app.repositories.steps.save_step(task, {
                    "name": "写入缓存并创建测试 ACL 用户",
                    "capabilities": ["redis.execute", "redis.query"],
                    "input_schema": {"type": "object", "properties": {
                        "key": {"type": "string"}, "value": {"type": "string"},
                    }, "required": ["key", "value"]},
                    "bindings": {name: {"ref": {"source": "step", "step_id": first["step_id"],
                                                 "output": "data", "pointer": f"/{name}"}}
                                 for name in ("key", "value")},
                    "step_content": """async def run(ctx, inputs):
    await ctx.call("redis.execute", {"command": "SET", "args": [inputs["key"], inputs["value"]]})
    await ctx.call("redis.execute", {"command": "ACL", "args": [
        "SETUSER", "temp-worker", "on", {"secret_ref": "redis-test-password", "prefix": ">"},
        "~cache:*", "+get",
    ]})
    value = await ctx.call("redis.query", {"command": "GET", "args": [inputs["key"]]})
    rules = await ctx.call("redis.execute", {"command": "ACL", "args": ["LIST"]})
    return ctx.result(data={"value": value["reply"], "rules": rules["reply"]})
""",
                })
                for step in (first, second):
                    app.confirm_step_manual(step["step_id"], step["content_hash"], environment_id=environment)
                run = app.create_run(task, environment_id=environment)
                app.coordinator.start(run["run_id"], uid())
                finished = app.coordinator.wait(run["run_id"], 30)
                self.assertEqual(finished["status"], "SUCCEEDED", finished)
                data = app.repositories.results.read_output(run["run_id"], second["step_id"])
                self.assertEqual(data["value"], "value with spaces")
                rule = next(rule for rule in data["rules"] if rule.startswith("user temp-worker "))
                self.assertIn("[REDACTED]", rule)
                self.assertIn("~cache:*", rule)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is required to generate a local TLS certificate")
    def test_tls_validates_certificate_and_hostname(self):
        from taskweave.plugins.sdk import PluginError
        from taskweave_redis.configuration import configuration
        from taskweave_redis.discovery import discover
        from tests.test_redis_plugin import context

        if "--tls" not in subprocess.check_output([CLI, "--help"], text=True):
            self.skipTest("redis-cli and redis-server must be compiled with TLS")
        with ExitStack() as stack:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            certificate = directory / "localhost.pem"
            private_key = directory / "localhost.key"
            extensions = directory / "openssl.cnf"
            extensions.write_text("""[req]
distinguished_name = dn
[dn]
[v3]
subjectAltName = DNS:localhost
basicConstraints = critical,CA:TRUE
""")
            subprocess.run(["openssl", "req", "-new", "-x509", "-nodes", "-newkey", "rsa:2048",
                            "-days", "1", "-subj", "/CN=localhost", "-config", str(extensions),
                            "-extensions", "v3", "-keyout", str(private_key), "-out", str(certificate)],
                           check=True, capture_output=True, timeout=10)
            port = local_ports(1)[0]
            log = stack.enter_context((directory / "redis.log").open("wb"))
            process = subprocess.Popen(
                [SERVER, "--bind", "127.0.0.1", "--port", "0", "--tls-port", str(port),
                 "--tls-cert-file", str(certificate), "--tls-key-file", str(private_key),
                 "--tls-ca-cert-file", str(certificate), "--tls-auth-clients", "no",
                 "--dir", str(directory), "--save", "", "--appendonly", "no"],
                stdout=log, stderr=subprocess.STDOUT,
            )
            stack.callback(RedisFixture.stop, process)
            ctx = context({"redis_host": "localhost", "redis_port": port, "redis_ssl_ca": str(certificate)})
            config = configuration(ctx)
            deadline = time.monotonic() + 5
            while True:
                try:
                    result = discover(ctx, config, "test_connection", {})
                    break
                except PluginError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            self.assertEqual(result["tested_node"], f"localhost:{port}")
            for bad_context in [
                context({"redis_host": "localhost", "redis_port": port}),
                context({"redis_host": "127.0.0.1", "redis_port": port, "redis_ssl_ca": str(certificate)}),
            ]:
                with self.assertRaises(PluginError) as failure:
                    discover(bad_context, configuration(bad_context), "test_connection", {})
                self.assertEqual(failure.exception.code, "REDIS_CONNECTION_FAILED")
