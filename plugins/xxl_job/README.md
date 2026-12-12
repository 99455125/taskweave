# XXL-JOB 调度中心插件

通过官方 XXL-JOB 3.5.0 任务管理 OpenAPI 按 ID 操作已有任务。插件 API 为 v1，插件包版本为 0.1.0。

## 安装与连接

源码工作区使用 `uv sync --locked --extra xxl_job` 安装，在 TaskWeave 插件管理中启用 `xxl_job`。其他需要的可选项可在同步时一并指定。

在 TaskWeave 环境的普通配置中添加 `xxl_job_profiles`，按名称保存连接。

```json
{
  "xxl_job_profiles": {
    "daily": {
      "base_url": "https://scheduler.example.com/xxl-job-admin",
      "app_name": "daily-executor",
      "access_token_ref": "daily_xxl_job_token",
      "timeout_seconds": 15
    }
  }
}
```

`base_url` 使用调度中心根地址，包含部署的上下文路径。`app_name` 是 XXL-JOB 执行器的 AppName。超时默认为 15 秒，允许 1–60 秒。整个请求受该超时约束。步骤串联多个动作时，应给步骤单独设置足够的运行时间。连接默认要求 HTTPS。回环测试或确认允许明文传输的环境可以为该连接设置 `allow_http: true`。

在同一环境的秘密引用中，将 `daily_xxl_job_token` 映射到 `env:DAILY_XXL_JOB_TOKEN`，通过本机环境向 TaskWeave 进程提供令牌。令牌应按具有任务管理权限的凭据保管，XXL-JOB 3.5.0 的任务管理服务以系统管理员身份处理通过鉴权的请求。

## 步骤动作

三个动作均接收 `profile` 和正整数 `job_id`。在步骤的允许能力中声明所用动作。

| 动作 | 回执的 `status` | 行为 |
| --- | --- | --- |
| `xxl_job.trigger_job` | `submitted` | 向调度中心提交一次手动触发请求。回执表示接口调用成功。必须传入 `executor_param`，空字符串表示用空参数触发。 |
| `xxl_job.start_schedule` | `enabled` | 启用后续自动调度。 |
| `xxl_job.stop_schedule` | `disabled` | 停用后续自动调度。已发出的执行仍按 XXL-JOB 的运行流程处理。 |

```python
async def run(ctx, inputs):
    receipt = await ctx.call("xxl_job.trigger_job", {
        "profile": "daily",
        "job_id": inputs["job_id"],
        "executor_param": inputs["job_param"],
    })
    return ctx.result(data=receipt)
```

回执包含 `job_id`、`action` 和 `status`。执行参数按普通步骤参数处理，XXL-JOB 可能将其写入运行日志，请通过插件的密钥引用单独提供访问令牌。由 XXL-JOB 控制台的运行记录核对任务执行结果。超时或回执无法确认时，先核对任务状态或运行记录，再在 TaskWeave 中处理该次运行。插件对每次动作只发送一次请求。
