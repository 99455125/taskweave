# Redis 插件

在 TaskWeave 步骤中连接 Redis 单实例或 Redis Cluster，扫描键并执行数据、诊断和管理命令。

## 安装与连接

```bash
uv sync --locked --extra gui --extra redis
uv run --extra gui --extra redis taskweave workbench
```

在插件管理中启用 `redis`。这些变量填写在环境或任务配置中，同名任务变量覆盖环境变量。连接 URL 提供初始值，显式分项变量覆盖它。

| 变量 | 说明 |
| --- | --- |
| `redis_mode` | `standalone`（默认）或 `cluster` |
| `redis_connection_url` | 可选 `redis://` 或 `rediss://` URL，特殊字符须百分号编码。分项选项使用下列变量 |
| `redis_host` / `redis_port` | 单实例或单个集群种子，默认端口 6379 |
| `redis_startup_nodes` | 集群种子列表，例如 `["cache-a:6379", "cache-b:6379"]`，IPv6 用 `[地址]:端口` |
| `redis_db` | 默认 0，Cluster 仅支持 0 |
| `redis_username` / `redis_password` | ACL 用户和密码，使用本地配置 |
| `redis_password_ref` | 宿主秘密引用，优先于密码字段 |
| `redis_tls` / `redis_ssl_ca` | 分项配置默认 TLS。启用后校验证书与主机名，可指定 CA 文件。仅在服务自身未启用 TLS 时显式配置 `false` |
| `redis_timeout_seconds` | 连接和 I/O 超时，默认 5 秒，范围 1–15 秒 |

Cluster 路由需要从 TaskWeave 访问种子节点和集群公布的节点地址。根据所用动作，Redis 账户需具备 `CLUSTER SLOTS`、`CLUSTER NODES`、`COMMAND`、`COMMAND INFO` 或 Redis 客户端发现命令键位置所需的 `COMMAND GETKEYS` 权限。

## 动作

| 动作 | 用途 |
| --- | --- |
| `redis.test_connection` | 参数 `{}`，返回连接模式、通过 PING 的节点和当前节点列表 |
| `redis.query` | 通过目标服务器的命令元数据校验只读，返回结构化命令结果 |
| `redis.execute` | 通用数据或管理命令，属于显式 WRITE 动作 |
| `redis.scan` | 每次分页扫描一个主节点，支持 `match` 和 `count`，将返回的 `cursors` 原样传给下一次。以 `done` 判断结束，扫描期间可能遇到空页或重复键 |

`query` 和 `execute` 均接收 `command`、可选 `args`，并允许选择目标。子命令是第一个参数，例如 `{"command":"CONFIG","args":["GET","maxmemory"],"target":"primaries"}`。参数作为独立 Redis 协议字段发送，支持文本、数值和宿主秘密引用。设置 ACL 密码时可传 `{"secret_ref":"acl-password","prefix":">"}` 作为一项参数。临时连接执行单条命令，订阅、多步事务和连接状态切换需要独立的会话支持。

### Cluster 节点选择

- 有键命令省略 `target` 时按哈希槽定位主节点，并处理 `MOVED` 和 `ASK`。多键命令要求所有键同槽。
- 管理及无键命令须显式传 `target`。选 `node` 时传拓扑返回的节点地址，`primaries` 选择所有主节点，`all` 选择拓扑中所有具有地址的节点。多节点执行按地址逐个发送，单次最多 256 个节点。
- 显式选定节点时在该节点执行命令，逐节点返回结果。当写入已发送且响应无法确认时，该节点为 `UNKNOWN`，插件不会自动重发。写脚本和函数收到形似重定向的响应时也按结果未知处理。部分执行或失败通过运行诊断保存所有节点状态；排查时直接查看诊断结果。
- 清空、配置与 ACL 等敏感操作按任务指定的节点与服务端 ACL 执行。此类命令的多节点执行互相独立。

### 返回与展示

命令结果包含 `status`、`nodes`、`reply`、`truncated` 和 `table`。单节点的值同时出现在顶层 `reply`。Redis 协议的列表和值保留原形，非 UTF-8 二进制值用 Base64 对象表示。响应保存有大小与条目限制；`truncated=true` 时结果只包含部分数据。扫描页超限时保留原游标，可降低 `count` 重试；主节点集合改变时须重新开始扫描。日志和命令错误使用脱敏错误码，结果中的连接凭据、秘密参数和敏感配置字段会脱敏。ACL 规则保留可读部分并隐藏密码哈希，ACL 日志和慢日志明细整项脱敏。

```python
async def run(ctx, inputs):
    command = await ctx.call("redis.query", {"command": "GET", "args": [inputs["cache_key"]]})
    passed = not command["truncated"] and command["reply"] == inputs["expected"]
    report = {"passed": passed, "message": "缓存核对通过" if passed else "缓存值不匹配",
              "tables": [command["table"]]}
    return ctx.result(data={"command": command, "passed": passed, "report": report}, views=[
        {"title": "Redis 响应", "renderer": "core.json", "pointer": "/command/reply"},
        {"title": "缓存核对", "renderer": "redis.verification", "pointer": "/report"},
    ])
```

通用表格视图可使用 `redis.table` 指向 `/table`。核对报告随步骤结果保存，历史查看读取保存值。

## 验证

安装 `redis` extra 后运行 `uv run --extra redis python scripts/test_modules.py --module plugins.redis`。真实服务用例使用 PATH 中的 `redis-server` 与 `redis-cli` 启动独立临时实例、Cluster 和 worker。
