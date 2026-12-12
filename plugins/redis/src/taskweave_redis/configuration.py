"""Resolve local Redis connection settings from the plugin context."""

from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from taskweave.plugins.sdk import PluginError


VARIABLES = (
    ("mode", "string", "连接模式，standalone（默认）或 cluster"),
    ("connection_url", "string", "可选 redis:// 或 rediss:// 连接 URL"),
    ("startup_nodes", "array", "Cluster 种子节点列表，元素为 host:port"),
    ("host", "string", "主机名或 IP 地址"),
    ("port", "integer", "Redis 端口，默认 6379"),
    ("db", "integer", "逻辑数据库编号，Cluster 仅使用 0"),
    ("username", "string", "Redis ACL 用户"),
    ("password", "string", "Redis 密码，通过本地配置提供"),
    ("password_ref", "string", "Redis 密码的宿主秘密引用"),
    ("tls", "boolean", "使用 TLS 并验证证书与主机名"),
    ("ssl_ca", "string", "可选 TLS CA 文件路径"),
    ("timeout_seconds", "integer", "连接和 I/O 超时，默认 5 秒，最大 15 秒"),
)


@dataclass(frozen=True)
class Configuration:
    mode: str
    nodes: tuple[tuple[str, int], ...]
    db: int
    username: str | None
    password: str | None = field(repr=False)
    tls: bool
    ssl_ca: str | None
    timeout: int


def invalid(message):
    return PluginError("REDIS_CONFIG_INVALID", message)


def integer(value, label, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise invalid(f"{label} 必须是 {minimum} 至 {maximum} 的整数")
    return value


def optional_text(value, label):
    if value is not None and not isinstance(value, str):
        raise invalid(f"{label} 必须是字符串")
    return value


def address(value):
    if not isinstance(value, str):
        raise invalid("种子节点必须是 host:port 字符串")
    try:
        host, separator, port = value.rpartition(":")
        if not separator or not host or any(char in host for char in " /?#@"):
            raise ValueError
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        elif any(char in host for char in ":[]"):
            raise ValueError
        if not host:
            raise ValueError
        return host, integer(int(port), "节点端口", 1, 65535)
    except ValueError:
        raise invalid("种子节点地址须使用 host:port 或 [IPv6]:port") from None


def connection_url(value):
    if value is None or value == "":
        return {}
    if not isinstance(value, str):
        raise invalid("连接 URL 必须是字符串")
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname or parsed.query or parsed.fragment:
            raise ValueError
        path = parsed.path.removeprefix("/")
        if path and not path.isdecimal():
            raise ValueError
        return {
            "host": parsed.hostname, "port": parsed.port if parsed.port is not None else 6379,
            "db": int(path or 0), "tls": parsed.scheme == "rediss",
            "username": None if parsed.username is None else unquote(parsed.username),
            "password": None if parsed.password is None else unquote(parsed.password),
        }
    except ValueError:
        raise invalid("连接 URL 须使用 redis:// 或 rediss://，连接选项请使用独立变量") from None


def configuration(ctx):
    provided = {**ctx.environment, **ctx.task_parameters}
    url_settings = connection_url(provided.get("redis_connection_url"))
    settings = dict(url_settings)
    settings.update({name: provided["redis_" + name] for name, _, _ in VARIABLES
                     if "redis_" + name in provided})
    mode = settings.get("mode", "standalone")
    if mode not in ("standalone", "cluster"):
        raise invalid("redis_mode 必须是 standalone 或 cluster")
    db = integer(settings.get("db", 0), "数据库编号", 0, 2**31 - 1)
    if mode == "cluster" and (db != 0 or url_settings.get("db", 0)):
        raise invalid("Redis Cluster 仅支持 DB 0")
    seeds = settings.get("startup_nodes")
    if seeds is not None:
        if mode != "cluster" or not isinstance(seeds, list) or not 1 <= len(seeds) <= 32:
            raise invalid("redis_startup_nodes 仅用于 Cluster，须包含 1 至 32 个种子节点")
        nodes = tuple(dict.fromkeys(map(address, seeds)))
    else:
        host = settings.get("host")
        if not isinstance(host, str) or not host or any(char in host for char in " /?#@[]"):
            raise invalid("请配置 Redis 主机、连接 URL 或集群种子节点")
        nodes = ((host, integer(settings.get("port", 6379), "Redis 端口", 1, 65535)),)
    tls = settings.get("tls", True)
    if type(tls) is not bool:
        raise invalid("redis_tls 必须是布尔值")
    ca = optional_text(settings.get("ssl_ca"), "redis_ssl_ca")
    if ca and not tls:
        raise invalid("redis_ssl_ca 需要启用 TLS")
    password = optional_text(settings.get("password"), "redis_password")
    reference = optional_text(settings.get("password_ref"), "redis_password_ref")
    if reference:
        password = ctx.resolve_secret(reference)
    return Configuration(
        mode, nodes, db, optional_text(settings.get("username"), "redis_username"),
        password, tls, ca, integer(settings.get("timeout_seconds", 5), "Redis 超时", 1, 15),
    )
