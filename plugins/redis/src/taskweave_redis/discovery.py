"""Connection inspection and cursor pages across cluster primary nodes."""

from contextlib import ExitStack
import re
import time

from taskweave.plugins.sdk import PluginError

from .results import WireValues
from .transport import (
    EXECUTION_SECONDS, MAX_NODES, Node, PacketFailure, RedisSession, aborted, error_code,
)

CURSOR = re.compile(r"0|[1-9][0-9]{0,19}", re.ASCII)


def validate_scan(inputs):
    count = inputs.get("count", 100)
    if type(count) is not int or not 1 <= count <= 1000:
        raise PluginError("REDIS_SCAN_INVALID", "count 须为 1 至 1000")
    pattern = inputs.get("match")
    if pattern is not None and (not isinstance(pattern, str) or len(pattern) > 1024):
        raise PluginError("REDIS_SCAN_INVALID", "match 须为至多 1024 字符的字符串")
    cursors = inputs.get("cursors")
    if cursors is not None:
        if not isinstance(cursors, dict) or not 1 <= len(cursors) <= MAX_NODES:
            raise PluginError("REDIS_SCAN_INVALID", "cursors 应使用上一次扫描返回的节点游标")
        for cursor in cursors.values():
            if cursor is not None and (not isinstance(cursor, str) or not CURSOR.fullmatch(cursor)
                                       or int(cursor) >= 2**64):
                raise PluginError("REDIS_SCAN_INVALID", "节点游标须为无符号 64 位整数的十进制字符串")


def discover(ctx, config, operation, inputs):
    from redis import exceptions as errors

    deadline = time.monotonic() + EXECUTION_SECONDS

    def check():
        return aborted(ctx, deadline)

    if code := check():
        raise PluginError(code)
    with ExitStack() as stack:
        try:
            session = RedisSession(config, stack)
            stack.callback(session.close)
            nodes = session.nodes(check)
            if not 1 <= len(nodes) <= MAX_NODES:
                raise PluginError("REDIS_TARGET_INVALID", f"拓扑须包含 1 至 {MAX_NODES} 个节点")
            if operation == "test_connection":
                # Verify a reachable seed irrespective of replica or slot ownership.
                failure = None
                for host, port in config.nodes:
                    target = Node(host, port, "seed")
                    try:
                        response = session.raw(target, ("PING",), check=check)
                    except PacketFailure as error:
                        failure = error
                        continue
                    if response == b"PONG":
                        return topology(config.mode, nodes, target.label)
                if failure:
                    raise failure
                raise PluginError("REDIS_CONNECTION_FAILED", "Redis 未返回 PONG")
            return scan_page(session, config, nodes, inputs, check)
        except PacketFailure as error:
            raise PluginError(error_code(error.error), "Redis 连接或扫描命令失败") from None
        except (errors.RedisError, errors.RedisClusterException) as error:
            raise PluginError(error_code(error), "Redis 连接或集群拓扑读取失败") from None


def topology(mode, nodes, tested):
    rows = [{"node": node.label, "role": node.role} for node in nodes]
    return {"mode": mode, "tested_node": tested, "nodes": rows, "table": {
        "title": "Redis 连接与拓扑",
        "columns": [{"key": "node", "label": "节点"}, {"key": "role", "label": "角色"}],
        "rows": rows,
    }}


def scan_page(session, config, nodes, inputs, check):
    primaries = [node for node in nodes if node.role != "replica"]
    current = inputs.get("cursors")
    if current is None:
        current = {node.label: "0" for node in primaries}
    if set(current) != {node.label for node in primaries}:
        raise PluginError("REDIS_SCAN_TOPOLOGY_CHANGED", "主节点集合已变化，请重新开始扫描")
    next_cursors = dict(current)
    rows = []
    truncated = False
    wire = WireValues((config.password,), max_items=2001)
    # One node per page keeps call latency bounded and makes a returned cursor
    # resumable even if a later primary is unavailable.
    for node in primaries:
        cursor = current[node.label]
        if cursor is None:
            continue
        parts = ["SCAN", cursor, "COUNT", inputs.get("count", 100)]
        if "match" in inputs:
            parts.extend(("MATCH", inputs["match"]))
        following, keys = session.raw(node, parts, check=check)
        converted = wire.encode(keys)
        truncated = wire.truncated
        if not truncated:
            next_cursors[node.label] = None if int(following) == 0 else str(int(following))
        rows = [{"node": node.label, "key": key} for key in converted]
        break
    return {
        "keys": [row["key"] for row in rows], "cursors": next_cursors,
        "done": all(cursor is None for cursor in next_cursors.values()), "truncated": truncated,
        "table": {"title": "Redis 键扫描", "rows": rows,
                  "columns": [{"key": "node", "label": "节点"}, {"key": "key", "label": "键"}]},
    }
