"""Redis plugin contract and failure semantics."""
from types import SimpleNamespace
import unittest

from taskweave.plugins.registry import Registry
from taskweave.plugins.sdk import PluginError
from taskweave_redis import RedisPlugin
from taskweave_redis.configuration import configuration
from taskweave_redis.commands import prepare_command


def context(environment=None, task=None):
    return SimpleNamespace(environment=environment or {}, task_parameters=task or {},
                           resolve_secret=lambda reference: "resolved-secret",
                           cancelled=lambda: False)


class RedisContractTests(unittest.TestCase):
    def test_registry_and_effects(self):
        registry = Registry([RedisPlugin()])
        self.assertEqual(registry.actions["redis.query"].spec.effect, "READ")
        self.assertEqual(registry.actions["redis.execute"].spec.effect, "WRITE")
        self.assertFalse(registry.actions["redis.execute"].spec.retry_safe)
        self.assertIn("redis.table", registry.views)
        self.assertIn("redis.verification", registry.views)

    def test_cluster_seeds_and_task_override(self):
        config = configuration(context(
            {"redis_mode": "cluster", "redis_startup_nodes": ["redis-a:7000", "[::1]:7001"],
             "redis_tls": True, "redis_password_ref": "redis-auth"},
            {"redis_timeout_seconds": 2},
        ))
        self.assertEqual(config.nodes, (("redis-a", 7000), ("::1", 7001)))
        self.assertEqual(config.timeout, 2)
        self.assertEqual(config.password, "resolved-secret")

    def test_cluster_rejects_nonzero_db_and_url_options(self):
        for url in ("redis://localhost/1", "redis://localhost/0?retry_on_timeout=true"):
            with self.subTest(url=url), self.assertRaises(PluginError):
                configuration(context({"redis_mode": "cluster", "redis_connection_url": url}))

    def test_tokens_pass_verbatim_and_block_session_commands(self):
        command = prepare_command(context(), {"command": "config", "args": ["SET", "key", "a b\n$c"]})
        self.assertEqual(command.parts, ("CONFIG", "SET", "key", "a b\n$c"))
        with self.assertRaises(PluginError):
            prepare_command(context(), {"command": "MULTI"})

    def test_discoverable_optional_package_and_isolated_driver(self):
        from importlib.metadata import entry_points
        import subprocess
        import sys

        entries = entry_points(group="taskweave.plugins", name="redis")
        self.assertEqual(next(iter(entries)).load(), RedisPlugin)
        command = """import sys
from taskweave.plugins.registry import Registry
from taskweave_redis import RedisPlugin
Registry([RedisPlugin()])
assert 'redis' not in sys.modules
"""
        result = subprocess.run([sys.executable, "-c", command], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_sent_write_timeout_is_unknown_and_is_never_replayed(self):
        from unittest.mock import patch
        from redis.exceptions import TimeoutError
        from taskweave_redis.transport import Node, PacketFailure, RedisFailure, RedisSession, run_command

        ctx = context({"redis_host": "localhost", "redis_tls": False})
        config = configuration(ctx)
        command = prepare_command(ctx, {"command": "INCR", "args": ["private-key"]})
        node = Node("localhost", 6379, "standalone")
        error = PacketFailure(TimeoutError("private-driver-details"), True, node)
        with patch.object(RedisSession, "raw", side_effect=error) as raw:
            with self.assertRaises(RedisFailure) as failure:
                run_command(ctx, config, command, False)
        raw.assert_called_once()
        self.assertEqual(failure.exception.code, "REDIS_EXECUTE_UNKNOWN")
        self.assertEqual(failure.exception.result["nodes"][0]["status"], "UNKNOWN")
        self.assertNotIn("private", repr(failure.exception.result) + str(failure.exception))

    def test_unstarted_targets_are_preserved_after_cancellation(self):
        from unittest.mock import patch
        from taskweave_redis.transport import Node, RedisFailure, RedisSession, run_command

        ctx = context({"redis_host": "localhost", "redis_tls": False})
        config = configuration(ctx)
        command = prepare_command(ctx, {"command": "FLUSHALL", "target": "all"})
        nodes = [Node("localhost", i, "primary") for i in (7001, 7002, 7003)]

        def send(node, *args):
            ctx.cancelled = lambda: True
            return node, b"OK"

        with patch.object(RedisSession, "targets", return_value=(nodes, False)), \
             patch.object(RedisSession, "run", side_effect=send) as run:
            with self.assertRaises(RedisFailure) as failure:
                run_command(ctx, config, command, False)
        run.assert_called_once()
        self.assertEqual(failure.exception.code, "REDIS_EXECUTE_PARTIAL")
        self.assertEqual([row["status"] for row in failure.exception.result["nodes"]],
                         ["SUCCEEDED", "NOT_STARTED", "NOT_STARTED"])

    def test_results_omit_secrets_and_mark_truncation(self):
        from taskweave_redis.results import WireValues, public_reply

        ctx = context()
        command = prepare_command(ctx, {"command": "CONFIG", "args": ["GET", "*"]})
        encoded = WireValues(("test-secret",)).encode(public_reply(command, [
            b"masterauth", b"unknown-password", b"requirepass", b"other-password",
            b"maxmemory", b"0", b"other", b"test-secret",
        ]))
        self.assertEqual(encoded, [
            "masterauth", "[REDACTED]", "requirepass", "[REDACTED]",
            "maxmemory", "0", "other", "[REDACTED]",
        ])
        values = WireValues(max_items=3, max_bytes=32)
        self.assertEqual(values.encode([b"123", b"456", b"789"]), ["123", "456"])
        self.assertTrue(values.truncated)

    def test_topology_includes_slotless_and_failed_members(self):
        from taskweave_redis.transport import parse_topology

        nodes = parse_topology(b"""a 127.0.0.1:7000@17000 master - 0 0 1 connected 0-1000
b 127.0.0.1:7001@17001 master - 0 0 1 connected
c 127.0.0.1:7002@17002 slave,fail a 0 0 1 disconnected
d :0@0 handshake,noaddr - 0 0 0 disconnected
""")
        self.assertEqual([(node.label, node.role) for node in nodes], [
            ("127.0.0.1:7000", "primary"), ("127.0.0.1:7001", "primary"),
            ("127.0.0.1:7002", "replica"),
        ])

    def test_malformed_routing_does_not_expose_driver_arguments(self):
        from contextlib import ExitStack
        from unittest.mock import MagicMock, patch
        from taskweave_redis.transport import RedisSession

        ctx = context({"redis_mode": "cluster", "redis_host": "localhost"})
        config = configuration(ctx)
        command = prepare_command(ctx, {"command": "GET", "args": ["business-key"]})
        cluster = MagicMock()
        cluster.determine_slot.side_effect = ValueError("driver repeated a secret")
        with ExitStack() as stack, patch.object(RedisSession, "_cluster_client", return_value=cluster):
            with self.assertRaises(PluginError) as failure:
                RedisSession(config, stack).route(command)
        self.assertEqual(failure.exception.code, "REDIS_COMMAND_INVALID")
        self.assertNotIn("a secret", str(failure.exception))

    def test_script_key_count_must_fit_the_arguments(self):
        for count in (-1, 1.1, "two", 2):
            with self.subTest(count=count), self.assertRaises(PluginError):
                prepare_command(context(), {"command": "EVAL", "args": ["return 1", count, "only-key"]})

    def test_script_write_is_not_replayed_on_redirect_response(self):
        from unittest.mock import patch
        from redis.exceptions import MovedError
        from taskweave_redis.transport import Node, PacketFailure, RedisFailure, RedisSession, run_command

        ctx = context({"redis_mode": "cluster", "redis_host": "localhost", "redis_tls": False})
        config = configuration(ctx)
        command = prepare_command(ctx, {"command": "EVAL", "args": ["return 1", 1, "key"]})
        node = Node("localhost", 7000, "primary")
        error = PacketFailure(MovedError("50 localhost:7001"), True, node)
        with patch.object(RedisSession, "targets", return_value=([node], True)), \
             patch.object(RedisSession, "raw", side_effect=error) as raw:
            with self.assertRaises(RedisFailure) as failure:
                run_command(ctx, config, command, False)
        raw.assert_called_once()
        self.assertEqual(failure.exception.code, "REDIS_EXECUTE_UNKNOWN")

    def test_relative_redirect_and_announced_tls_hostname(self):
        from contextlib import ExitStack
        from unittest.mock import patch
        from redis.exceptions import AskError
        from taskweave_redis.transport import Node, PacketFailure, RedisSession, parse_topology

        topology = parse_topology(
            b"a 127.0.0.1:7000@17000,cache.example.test master - 0 0 1 connected 0-1000",
            prefer_hostname=True,
        )
        ctx = context({"redis_host": "localhost"})
        config = configuration(ctx)
        command = prepare_command(ctx, {"command": "GET", "args": ["key"]})
        error = PacketFailure(AskError("50 :7001"), True, topology[0])
        with ExitStack() as stack, patch.object(RedisSession, "raw", side_effect=[error, b"OK"]) as raw:
            destination, value = RedisSession(config, stack).run(
                topology[0], command, True, False, lambda: None)
        self.assertEqual(destination, Node("cache.example.test", 7001, "primary"))
        self.assertEqual(value, b"OK")
        self.assertTrue(raw.call_args.kwargs["asking"])

    def test_acl_rules_remain_visible_without_password_hashes(self):
        from taskweave_redis.results import WireValues, public_reply

        ctx = context()
        command = prepare_command(ctx, {"command": "ACL", "args": ["LIST"]})
        encoded = WireValues().encode(public_reply(command, [b"user worker on #secret-hash ~test:* +get"]))
        self.assertEqual(encoded, ["user worker on [REDACTED] ~test:* +get"])
        command = prepare_command(ctx, {"command": "ACL", "args": ["GETUSER", "worker"]})
        encoded = WireValues().encode(public_reply(command, [
            b"flags", [b"on"], b"passwords", [b"secret-hash"], b"commands", b"+get",
        ]))
        self.assertEqual(encoded, ["flags", ["on"], "passwords", ["[REDACTED]"], "commands", "+get"])
