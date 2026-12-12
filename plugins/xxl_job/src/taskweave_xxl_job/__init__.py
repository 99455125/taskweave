"""TaskWeave actions for the XXL-JOB 3.5.0 scheduling center."""

from taskweave.plugins.sdk import AuthoringContribution, CapabilitySpec

from .client import XxlJobClient


OPERATIONS = {
    "trigger_job": ("triggerJob", "submitted", "向 XXL-JOB 调度中心提交一次手动触发"),
    "start_schedule": ("startJob", "enabled", "启用 XXL-JOB 任务的自动调度"),
    "stop_schedule": ("stopJob", "disabled", "停用 XXL-JOB 任务的自动调度"),
}
JOB_ID = {"type": "integer", "minimum": 1, "maximum": 2147483647}


class XxlJobAction:
    def __init__(self, operation):
        self.operation = operation
        self.endpoint, self.status, description = OPERATIONS[operation]
        inputs = {"profile": {"type": "string", "minLength": 1}, "job_id": JOB_ID}
        if operation == "trigger_job":
            inputs["executor_param"] = {"type": "string"}
        self.spec = CapabilitySpec(
            f"xxl_job.{operation}",
            description,
            {"type": "object", "properties": inputs, "required": list(inputs),
             "additionalProperties": False},
            {"type": "object",
             "properties": {"job_id": JOB_ID, "action": {"const": operation},
                            "status": {"const": self.status}},
             "required": ["job_id", "action", "status"], "additionalProperties": False},
            "WRITE",
            timeout_ms=65000,
        )

    async def preflight(self, ctx, inputs):
        XxlJobClient(ctx, inputs["profile"]).access_token()
        return []

    async def execute(self, ctx, inputs):
        job_id = int(inputs["job_id"])
        payload = {"id": job_id}
        if self.operation == "trigger_job":
            payload["executorParam"] = inputs["executor_param"]
        await XxlJobClient(ctx, inputs["profile"]).operate(self.endpoint, payload)
        return {"job_id": job_id, "action": self.operation, "status": self.status}

    async def verify(self, ctx, inputs, output):
        return []


class XxlJobPlugin:
    def manifest(self):
        return {
            "id": "xxl_job",
            "api_version": 1,
            "package_version": "0.1.0",
            "core_requires": ">=0.0.1,<1",
            "config_variables": [{
                "key": "xxl_job_profiles", "type": "object", "required": True,
                "description": "XXL-JOB 调度中心连接，访问令牌使用密钥引用",
            }],
        }

    def actions(self):
        return {f"xxl_job.{operation}": XxlJobAction(operation) for operation in OPERATIONS}

    def tools(self):
        return {}

    def resource_providers(self):
        return {}

    def result_handlers(self):
        return {}

    def authoring(self, selected_ids):
        return AuthoringContribution(
            "按 xxl_job_profiles 的 profile 和任务 job_id 调用 XXL-JOB 3.5.0 调度中心。"
            "trigger_job 需显式传 executor_param，回执表示已提交调度中心。"
            "start_schedule 和 stop_schedule 控制后续自动调度。"
            "结果未知时先核对 XXL-JOB 状态，再通过 TaskWeave 恢复运行。",
            constraints={"content_format": "python-async-v1"},
        )

    async def lint(self, step_document):
        return []

    async def diagnose(self, error, refs):
        return []
