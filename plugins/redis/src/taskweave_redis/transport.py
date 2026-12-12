"""Redis topology, RESP replies and bounded redirection without write replay."""

from contextlib import ExitStack
from dataclasses import dataclass
import time

from taskweave.plugins.sdk import PluginError

from .commands import KEY_COUNT_COMMANDS, NODE_COMMANDS
from .results import COLUMNS, WireValues, public_reply

MAX_ROUTES = 5
MAX_NODES = 256
EXECUTION_SECONDS = 45


@dataclass(frozen=True)
class Node:
    host: str
    port: int
    role: str

    @property
    def label(self):
        return f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}"


class RedisFailure(PluginError):
    def __init__(self, code, message, result):
        super().__init__(code, message)
        self.result = result


class PacketFailure(Exception):
    def __init__(self, error, sent, node):
        self.error = error
        self.sent = sent
        self.node = node


def error_code(error):
    from redis import exceptions as errors

    if isinstance(error, PluginError):
        return error.code
    if isinstance(error, errors.AuthenticationError):
        return "REDIS_AUTH_FAILED"
    if isinstance(error, errors.NoPermissionError):
        return "REDIS_PERMISSION_DENIED"
    if isinstance(error, errors.TimeoutError):
        return "REDIS_TIMEOUT"
    if isinstance(error, errors.ConnectionError):
        return "REDIS_CONNECTION_FAILED"
    if isinstance(error, errors.ClusterCrossSlotError):
        return "REDIS_CROSS_SLOT"
    if isinstance(error, errors.ClusterDownError):
        return "REDIS_CLUSTER_DOWN"
    if isinstance(error, errors.RedisClusterException):
        return "REDIS_CLUSTER_ERROR"
    if isinstance(error, errors.RedisError):
        return "REDIS_COMMAND_FAILED"
    return "REDIS_EXECUTION_FAILED"


def aborted(ctx, deadline):
    if ctx.cancelled():
        return "CANCELLED"
    if time.monotonic() >= deadline:
        return "REDIS_TIMEOUT"
    return None


class RedisSession:
    def __init__(self, config, stack):
        from redis.backoff import NoBackoff
        from redis.retry import Retry

        self.config = config
        self.stack = stack
        self.cluster = None
        self.clients = {}
        self.options = {
            "username": config.username, "password": config.password,
            "socket_connect_timeout": config.timeout, "socket_timeout": config.timeout,
            "decode_responses": False, "protocol": 2, "retry": Retry(NoBackoff(), 0),
        }
        if config.tls:
            self.options.update(ssl=True, ssl_cert_reqs="required", ssl_check_hostname=True,
                                ssl_ca_certs=config.ssl_ca)
    def _cluster_client(self):
        from redis.cluster import ClusterNode, RedisCluster

        if self.cluster is None:
            self.cluster = RedisCluster(
                startup_nodes=[ClusterNode(host, port) for host, port in self.config.nodes],
                require_full_coverage=False, **self.options,
            )
        return self.cluster

    def _client(self, node):
        from redis import Redis

        key = node.host, node.port
        if key not in self.clients:
            client = Redis(host=node.host, port=node.port, db=self.config.db, **self.options)
            self.stack.callback(client.close)
            self.clients[key] = client
        return self.clients[key]

    def raw(self, node, parts, asking=False, check=None):
        # Use the driver connection directly to keep literal RESP replies
        # (e.g. SET GET) and ensure its execute_command retry loop cannot replay.
        client = self._client(node)
        pool = client.connection_pool
        connection = None
        sent = False
        try:
            connection = pool.get_connection()
            if asking:
                connection.send_command("ASKING")
                connection.read_response()
            if check and (code := check()):
                raise PluginError(code)
            sent = True  # send_command itself can fail following a partial send
            connection.send_command(*parts)
            return connection.read_response()
        except Exception as error:
            raise PacketFailure(error, sent, node) from None
        finally:
            if connection is not None:
                pool.release(connection)

    def nodes(self, check):
        if self.config.mode == "standalone":
            return [Node(*self.config.nodes[0], "standalone")]
        failure = None
        for host, port in self.config.nodes:
            if code := check():
                raise PluginError(code)
            try:
                reply = self.raw(Node(host, port, "seed"), ("CLUSTER", "NODES"), check=check)
            except PacketFailure as error:
                failure = error
                continue
            return parse_topology(reply, prefer_hostname=self.config.tls)
        raise failure

    def targets(self, command, check):
        if self.config.mode == "cluster" and command.target is None:
            if command.name in NODE_COMMANDS:
                raise PluginError("REDIS_TARGET_REQUIRED", "集群节点命令需要显式选择 target")
            if command.name in KEY_COUNT_COMMANDS and str(command.parts[2]) == "0":
                raise PluginError("REDIS_TARGET_REQUIRED", "集群无键脚本或函数需要显式选择 target")
            return [self.route(command)], True
        nodes = self.nodes(check)
        if command.target == "node":
            matched = [node for node in nodes if node.label == command.node]
            if len(matched) != 1:
                raise PluginError("REDIS_NODE_UNAVAILABLE", "指定节点不在当前拓扑中")
            return matched, False
        if command.target == "primaries":
            return [node for node in nodes if node.role != "replica"], False
        return nodes, False

    def route(self, command):
        from redis.exceptions import RedisClusterException

        try:
            cluster = self._cluster_client()
            slot = cluster.determine_slot(*command.parts)
            node = cluster.nodes_manager.get_node_from_slot(slot)
        except RedisClusterException as error:
            # Driver messages may include the full command and arbitrary values.
            if "all keys must map to the same key slot" in str(error):
                raise PluginError("REDIS_CROSS_SLOT", "多键命令要求所有键位于同一槽") from None
            if "Missing key" in str(error):
                raise PluginError("REDIS_TARGET_REQUIRED", "无键命令需要显式选择 target") from None
            raise
        except (ValueError, TypeError, IndexError):
            raise PluginError("REDIS_COMMAND_INVALID", "Redis 无法根据参数解析命令路由") from None
        return Node(node.host, node.port, node.server_type)

    def ensure_readonly(self, node, command, check):
        metadata = self.raw(node, ("COMMAND", "INFO", command.name), check=check)
        info = metadata[0] if metadata else None
        if info and len(info) >= 10 and info[9]:
            identity = f"{command.name}|{command.subcommand}".lower().encode("utf-8")
            info = next((item for item in info[9] if item and item[0] == identity), None)
        if not info or b"readonly" not in info[2] or b"write" in info[2]:
            raise PluginError("REDIS_READ_ONLY_REQUIRED", "该命令未声明为只读，请使用 redis.execute")

    def run(self, node, command, follow, readonly, check):
        from redis.exceptions import AskError, MovedError

        asking = False
        for _ in range(MAX_ROUTES):
            if readonly:
                self.ensure_readonly(node, command, check)
            try:
                value = self.raw(node, command.parts, asking=asking, check=check)
                return node, value
            except PacketFailure as failure:
                error = failure.error
                # Server-side scripts/functions can report an error shaped like
                # a redirection after they have already changed data.
                if (not follow or not isinstance(error, (MovedError, AskError))
                        or (not readonly and command.name in KEY_COUNT_COMMANDS)):
                    raise
                node = Node((error.host or node.host).strip("[]"), error.port, "primary")
                asking = isinstance(error, AskError) and not isinstance(error, MovedError)
        raise PluginError("REDIS_REDIRECT_LIMIT", "集群重定向超过上限")

    def close(self):
        if self.cluster is not None:
            self.cluster.close()


def parse_topology(reply, prefer_hostname=False):
    """CLUSTER NODES includes known members that have no assigned slots."""
    nodes = {}
    for line in reply.decode("utf-8", errors="replace").splitlines():
        fields = line.split()
        if len(fields) < 8:
            raise PluginError("REDIS_TOPOLOGY_INVALID", "Redis 返回了无效的节点信息")
        flags = set(fields[2].split(","))
        if flags & {"handshake", "noaddr"}:
            continue
        if flags & {"master", "slave", "replica"}:
            address, _, attributes = fields[1].partition(",")
            endpoint = address.split("@", 1)[0]
            host, _, port = endpoint.rpartition(":")
            hostname = attributes.split(",", 1)[0]
            if prefer_hostname and hostname and "=" not in hostname:
                host = hostname
            try:
                if not host or not 1 <= int(port) <= 65535:
                    raise ValueError
            except ValueError:
                raise PluginError("REDIS_TOPOLOGY_INVALID", "Redis 返回了无效的节点地址") from None
            node = Node(host.strip("[]"), int(port), "primary" if "master" in flags else "replica")
            endpoint = (node.host, node.port)
            if endpoint in nodes and nodes[endpoint] != node:
                raise PluginError("REDIS_TOPOLOGY_INVALID", "同一 Redis 节点的角色信息存在冲突")
            nodes[endpoint] = node
    return [nodes[endpoint] for endpoint in sorted(nodes)]


def run_command(ctx, config, command, readonly):
    from redis import exceptions as errors

    deadline = time.monotonic() + EXECUTION_SECONDS

    def check():
        return aborted(ctx, deadline)

    def check_or_raise():
        if code := check():
            raise PluginError(code)

    wire = WireValues((config.password, *command.secrets))
    rows = []
    wrote = not readonly
    with ExitStack() as stack:
        check_or_raise()
        try:
            session = RedisSession(config, stack)
            stack.callback(session.close)
            targets, follow = session.targets(command, check)
        except PacketFailure as error:
            raise PluginError(error_code(error.error), "Redis 集群拓扑读取失败") from None
        except (errors.RedisError, errors.RedisClusterException) as error:
            raise PluginError(error_code(error), "Redis 连接或路由失败") from None
        if not targets or len(targets) > MAX_NODES:
            raise PluginError("REDIS_TARGET_INVALID", f"目标数量必须为 1 至 {MAX_NODES}")
        for node in targets:
            row = {"node": node.label, "role": node.role}
            rows.append(row)
            if code := check():
                row.update(status="NOT_STARTED", error_code=code)
                continue
            try:
                actual, value = session.run(node, command, follow, readonly, check)
            except (PacketFailure, PluginError) as failure:
                error = failure.error if isinstance(failure, PacketFailure) else failure
                sent = isinstance(failure, PacketFailure) and failure.sent
                if isinstance(failure, PacketFailure):
                    row.update(node=failure.node.label, role=failure.node.role)
                unknown = (
                    wrote and sent
                    and (
                        isinstance(error, (errors.ConnectionError, errors.TimeoutError, errors.InvalidResponse))
                        or (command.name in KEY_COUNT_COMMANDS and isinstance(error, errors.AskError))
                    )
                    and not isinstance(error, errors.AuthenticationError)
                )
                code = error_code(error)
                row.update(status="UNKNOWN" if unknown else "FAILED", error_code=code)
            else:
                row.update(node=actual.label, role=actual.role, status="SUCCEEDED",
                           reply=wire.encode(public_reply(command, value)))
    result = command_result(command.name, config.mode, rows, wire.truncated)
    if result["status"] != "SUCCEEDED":
        errors_seen = [row.get("error_code") for row in rows]
        if len(rows) == 1 and result["status"] != "UNKNOWN":
            code = errors_seen[0]
        else:
            code = "REDIS_EXECUTE_" + result["status"]
        raise RedisFailure(code, f"Redis 命令未全部完成（{result['status']}）", result)
    return result


def command_result(command, mode, rows, truncated):
    statuses = {row["status"] for row in rows}
    if statuses == {"SUCCEEDED"}:
        status = "SUCCEEDED"
    elif "SUCCEEDED" in statuses:
        status = "PARTIAL"
    elif "UNKNOWN" in statuses:
        status = "UNKNOWN"
    else:
        status = "FAILED"
    table_rows = [
        {"node": row["node"], "status": row["status"],
         "summary": row.get("error_code", summarize(row.get("reply")))}
        for row in rows
    ]
    return {
        "command": command, "mode": mode, "status": status, "nodes": rows,
        "reply": rows[0].get("reply") if len(rows) == 1 else None, "truncated": truncated,
        "table": {"title": "Redis 命令结果", "columns": COLUMNS, "rows": table_rows},
    }


def summarize(value):
    if isinstance(value, list):
        return f"{len(value)} 项"
    if isinstance(value, dict):
        return "结构化数据"
    if isinstance(value, str) and len(value) > 160:
        return value[:160] + "…"
    return value
