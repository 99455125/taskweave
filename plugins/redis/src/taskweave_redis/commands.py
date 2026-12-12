"""Validate literal command arguments and make node scope explicit."""

from dataclasses import dataclass, field
import math
import re

from taskweave.plugins.sdk import PluginError

SESSION_COMMANDS = {
    "AUTH", "HELLO", "SELECT", "QUIT", "RESET", "READONLY", "READWRITE", "ASKING",
    "MULTI", "EXEC", "DISCARD", "WATCH", "UNWATCH", "MONITOR", "SYNC", "PSYNC",
    "SUBSCRIBE", "PSUBSCRIBE", "SSUBSCRIBE", "UNSUBSCRIBE", "PUNSUBSCRIBE",
    "SUNSUBSCRIBE", "REPLCONF",
}
SESSION_CLIENT_COMMANDS = {
    "CACHING", "NO-EVICT", "NO-TOUCH", "REPLY", "SETINFO", "SETNAME", "TRACKING",
}
# These commands require a node even when they happen to accept key arguments.
NODE_COMMANDS = {
    "ACL", "BGSAVE", "BGREWRITEAOF", "CLIENT", "CLUSTER", "COMMAND", "CONFIG", "DBSIZE",
    "DEBUG", "FAILOVER", "FLUSHALL", "FLUSHDB", "FUNCTION", "INFO", "KEYS", "LASTSAVE",
    "LATENCY", "LOLWUT", "MEMORY", "MODULE", "PING", "PUBSUB", "RANDOMKEY", "REPLICAOF",
    "ROLE", "SAVE", "SCAN", "SCRIPT", "SHUTDOWN", "SLAVEOF", "SLOWLOG", "SWAPDB", "TIME",
}
# Reject arbitrary token separators. Redis accepts one bulk string per argument.
COMMAND_TOKEN = re.compile(r"[A-Z][A-Z0-9_.:-]{0,127}", re.ASCII)
MAX_ARGUMENT_BYTES = 1024 * 1024
KEY_COUNT_COMMANDS = {"EVAL", "EVALSHA", "EVAL_RO", "EVALSHA_RO", "FCALL", "FCALL_RO"}
KEY_COUNT = re.compile(r"0|[1-9][0-9]{0,3}", re.ASCII)


@dataclass(frozen=True)
class Command:
    parts: tuple = field(repr=False)
    target: str | None
    node: str | None
    secrets: tuple[str, ...] = field(repr=False)

    @property
    def name(self):
        return self.parts[0]

    @property
    def subcommand(self):
        return str(self.parts[1]).upper() if len(self.parts) > 1 else ""


def invalid(message):
    return PluginError("REDIS_COMMAND_INVALID", message)


def prepare_command(ctx, inputs):
    name = inputs.get("command")
    if not isinstance(name, str) or not COMMAND_TOKEN.fullmatch(name.upper()):
        raise invalid("command 须为单个 Redis 命令名，子命令放入 args")
    name = name.upper()
    args = inputs.get("args", [])
    if not isinstance(args, list) or len(args) > 1024:
        raise invalid("args 须为至多 1024 项的参数数组")
    parts = [name]
    secrets = []
    byte_count = len(name)
    for arg in args:
        if isinstance(arg, dict):
            ref, prefix = arg.get("secret_ref"), arg.get("prefix", "")
            if not isinstance(ref, str) or not ref or not isinstance(prefix, str) or set(arg) - {"secret_ref", "prefix"}:
                raise invalid("秘密参数需要 secret_ref，可选 prefix")
            value = ctx.resolve_secret(ref)
            if value:
                secrets.append(value)
            arg = prefix + value
        if not isinstance(arg, str) and (type(arg) not in (int, float) or
                                          (type(arg) is float and not math.isfinite(arg))):
            raise invalid("命令参数须为文本、有限数值或秘密引用")
        try:
            byte_count += len(str(arg).encode("utf-8"))
        except (UnicodeError, ValueError):
            raise invalid("命令参数须为有效 UTF-8 文本或有限数值") from None
        if byte_count > MAX_ARGUMENT_BYTES:
            raise invalid("命令参数超过 1 MiB")
        parts.append(arg)
    target, node = inputs.get("target"), inputs.get("node")
    if target not in (None, "node", "primaries", "all") or (target == "node") != bool(node):
        raise invalid("target=node 需要 node，其他目标不使用 node")
    command = Command(tuple(parts), target, node, tuple(secrets))
    if name in SESSION_COMMANDS or (name == "CLIENT" and command.subcommand in SESSION_CLIENT_COMMANDS):
        raise invalid("该命令需要独立连接或跨调用会话")
    if name in KEY_COUNT_COMMANDS:
        count = str(parts[2]) if len(parts) > 2 else ""
        if not KEY_COUNT.fullmatch(count) or int(count) > len(parts) - 3:
            raise invalid("脚本和函数的键数量须为非负整数，且不得超过后续参数数量")
    if name == "ACL" and command.subcommand == "SETUSER":
        if any(isinstance(arg, str) and arg.startswith((">", "<", "#", "!")) for arg in args[2:]):
            raise invalid("ACL 密码或哈希须通过带规则前缀的秘密引用提供")
    return command
