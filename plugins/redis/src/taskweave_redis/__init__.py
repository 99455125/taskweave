"""Discoverable Redis plugin for TaskWeave's asynchronous step API."""

import asyncio

from taskweave.plugins.sdk import AuthoringContribution, CapabilitySpec, PluginError, ResultRequest

from .commands import prepare_command
from .configuration import VARIABLES, configuration
from .discovery import discover, validate_scan
from .results import FailureResult
from .transport import RedisFailure, run_command

TEXT = {"type": "string", "minLength": 1}
ARGUMENTS = {"type": "array", "maxItems": 1024, "items": {"oneOf": [
    {"type": "string"},
    {"type": "number"},
    {"type": "object", "properties": {"secret_ref": TEXT, "prefix": {"type": "string"}},
     "required": ["secret_ref"], "additionalProperties": False},
]}}
COMMAND = {
    "type": "object",
    "properties": {"command": TEXT, "args": ARGUMENTS,
                   "target": {"enum": ["node", "primaries", "all"]}, "node": TEXT},
    "required": ["command"],
    "additionalProperties": False,
}
SCAN = {
    "type": "object",
    "properties": {
        "match": {"type": "string", "maxLength": 1024},
        "count": {"type": "integer", "minimum": 1, "maximum": 1000},
        "cursors": {"type": "object", "additionalProperties": {"type": ["string", "null"]}},
    },
    "additionalProperties": False,
}
EMPTY = {"type": "object", "additionalProperties": False}
TABLE = {
    "type": "object",
    "properties": {"title": TEXT, "columns": {"type": "array", "items": {"type": "object"}},
                   "rows": {"type": "array", "items": {"type": "object"}}},
    "required": ["title", "columns", "rows"],
}
COMMAND_RESULT = {
    "type": "object",
    "properties": {
        "command": TEXT, "mode": {"enum": ["standalone", "cluster"]},
        "status": {"enum": ["SUCCEEDED", "FAILED", "PARTIAL", "UNKNOWN"]},
        "nodes": {"type": "array", "items": {
            "type": "object",
            "properties": {"node": TEXT, "role": TEXT, "error_code": TEXT, "reply": {},
                           "status": {"enum": ["SUCCEEDED", "FAILED", "UNKNOWN", "NOT_STARTED"]}},
            "required": ["node", "role", "status"],
        }},
        "reply": {}, "truncated": {"type": "boolean"}, "table": TABLE,
    },
    "required": ["command", "mode", "status", "nodes", "reply", "truncated", "table"],
}
SCAN_RESULT = {
    "type": "object",
    "properties": {"keys": {"type": "array"}, "cursors": SCAN["properties"]["cursors"],
                   "done": {"type": "boolean"}, "truncated": {"type": "boolean"}, "table": TABLE},
    "required": ["keys", "cursors", "done", "truncated", "table"],
}
TOPOLOGY_RESULT = {
    "type": "object",
    "properties": {"mode": {"enum": ["standalone", "cluster"]}, "tested_node": TEXT,
                   "nodes": {"type": "array", "items": {"type": "object"}}, "table": TABLE},
    "required": ["mode", "tested_node", "nodes", "table"],
}
OPERATIONS = {
    "test_connection": ("测试 Redis 连通性并返回当前拓扑", EMPTY, TOPOLOGY_RESULT),
    "scan": ("分页扫描单实例或集群主节点的键", SCAN, SCAN_RESULT),
    "query": ("执行 Redis 声明为只读的命令", COMMAND, COMMAND_RESULT),
    "execute": ("显式执行 Redis 数据或管理命令", COMMAND, COMMAND_RESULT),
}


class RedisAction:
    def __init__(self, operation, evidence):
        self.operation = operation
        self.evidence = evidence
        description, input_schema, output_schema = OPERATIONS[operation]
        read = operation != "execute"
        self.spec = CapabilitySpec(f"redis.{operation}", description, input_schema, output_schema,
                                   "READ" if read else "WRITE", timeout_ms=65000, retry_safe=read)

    async def preflight(self, ctx, inputs):
        self.evidence.reset()
        configuration(ctx)
        if self.operation in ("query", "execute"):
            prepare_command(ctx, inputs)
        elif self.operation == "scan":
            validate_scan(inputs)
        return []

    async def execute(self, ctx, inputs):
        config = configuration(ctx)
        if self.operation in ("query", "execute"):
            command = prepare_command(ctx, inputs)
            try:
                return await asyncio.to_thread(run_command, ctx, config, command, self.operation == "query")
            except RedisFailure as error:
                self.evidence.capture(ctx, error)
                raise
        if self.operation == "scan":
            validate_scan(inputs)
        return await asyncio.to_thread(discover, ctx, config, self.operation, inputs)

    async def verify(self, ctx, inputs, output):
        return []


class FailureEvidence:
    def __init__(self):
        self.failure = None

    def reset(self):
        self.failure = None

    def capture(self, ctx, error):
        self.failure = (ctx.scope.attempt_id, error.code, error.result)

    def requests(self, ctx, error):
        if self.failure is None or self.failure[:2] != (ctx.scope.attempt_id, error.code):
            return []
        return [ResultRequest("redis.command_failure", "redis-command-failure", self.failure[2])]


class RedisPlugin:
    def __init__(self):
        self.evidence = FailureEvidence()

    def manifest(self):
        return {
            "id": "redis", "api_version": 1, "package_version": "0.1.0",
            "core_requires": ">=0.0.1,<1",
            "config_variables": [
                {"key": f"redis_{key}", "type": kind, "required": False, "description": description}
                for key, kind, description in VARIABLES
            ],
        }

    def actions(self):
        return {f"redis.{operation}": RedisAction(operation, self.evidence) for operation in OPERATIONS}

    def tools(self):
        return {}

    def resource_providers(self):
        return {}

    def result_handlers(self):
        return {"redis.command_failure": FailureResult()}

    def result_views(self):
        return {
            "redis.table": {"type": "table", "description": "Redis 查询、拓扑或逐节点执行结果"},
            "redis.verification": {"type": "report", "description": "Redis 业务核对报告"},
        }

    def authoring(self, selected_ids):
        instructions = (
            "Redis 通过环境与任务配置连接。命令名与 args 分开，参数从 inputs 绑定。"
            "用 redis.query 执行只读命令，用 redis.execute 执行数据写入或管理命令。"
            "Cluster 管理命令明确选择 node、primaries 或 all，单节点填写 node。"
            "连接凭据和敏感命令参数通过宿主秘密提供。不要盲目重试结果未知的操作。"
            "使用 ctx.result 保存 data 并用 views 指向 /table 或业务核对报告；处理 truncated。"
        )
        example = '''async def run(ctx, inputs):
    result = await ctx.call("redis.query", {"command": "GET", "args": [inputs["key"]]})
    return ctx.result(data=result, views=[
        {"title": "缓存查询", "renderer": "redis.table", "pointer": "/table"},
        {"title": "Redis 响应", "renderer": "core.json", "pointer": "/reply"},
    ])'''
        return AuthoringContribution(instructions, (example,))

    async def lint(self, document):
        return []

    async def collect_context(self, provider_id, ctx, request, *, include_view=True):
        raise PluginError("CONTEXT_PROVIDER_UNAVAILABLE")

    async def diagnose(self, error, refs):
        return []

    async def failure_results(self, ctx, error):
        return self.evidence.requests(ctx, error)
