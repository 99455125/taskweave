"""XXL-JOB 3.5.0 task management OpenAPI transport."""

import asyncio
import json
from urllib.parse import urlsplit

import httpx
from taskweave.plugins.sdk import PluginError


MAX_RESPONSE_BYTES = 64 * 1024
# XXL-JOB 3.5.0 returns these exact messages before delegating or writing a job.
REJECTIONS = {
    500: frozenset({
        "invalid request, accessToken or appname is empty.",
        "invalid request, accessToken or appname invalid.",
        "Job ID is illegal", "任务ID非法", "任務ID非法",
        "The current schedule type disables startup", "当前调度类型禁止启动", "當前調度類型禁止啟動",
        "Schedule Typeillegal", "调度类型非法", "調度類型非法",
    }),
    502: frozenset({"Too many requests, please try again later."}),
}


def valid_header(value):
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and all(" " <= char <= "~" for char in value))


def unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def unknown_effect():
    return PluginError(
        "XXL_JOB_EFFECT_UNKNOWN",
        "未收到可确认的调度中心回执，请核对 XXL-JOB 的任务状态或运行记录",
    )


class XxlJobClient:
    def __init__(self, ctx, profile):
        try:
            config = ctx.environment["xxl_job_profiles"][profile]
            base_url = config["base_url"]
            app_name = config["app_name"]
            secret_ref = config["access_token_ref"]
            timeout = config.get("timeout_seconds", 15)
            if not isinstance(base_url, str) or any(
                character.isspace() or ord(character) < 32 for character in base_url
            ):
                raise ValueError()
            url = urlsplit(base_url)
            if (url.scheme not in ("https", "http") or not url.hostname
                    or url.username is not None or "?" in base_url or "#" in base_url
                    or "\\" in base_url or (url.port is not None and url.port == 0)):
                raise ValueError()
            if url.scheme == "http" and config.get("allow_http") is not True:
                raise ValueError()
            if not valid_header(app_name) or not isinstance(secret_ref, str) or not secret_ref.strip():
                raise ValueError()
            if type(timeout) is not int or not 1 <= timeout <= 60:
                raise ValueError()
            self.base_url = str(httpx.URL(base_url)).rstrip("/")
        except (AttributeError, KeyError, TypeError, ValueError, httpx.InvalidURL):
            raise PluginError(
                "XXL_JOB_CONFIG_INVALID", "请检查 XXL-JOB 环境配置",
                effect_not_applied=True,
            ) from None
        self.ctx = ctx
        self.app_name = app_name
        self.secret_ref = secret_ref
        self.timeout = timeout

    def access_token(self):
        try:
            token = self.ctx.resolve_secret(self.secret_ref)
            if not valid_header(token):
                raise ValueError()
        except (PluginError, ValueError):
            raise PluginError(
                "XXL_JOB_SECRET_UNAVAILABLE", "无法读取有效的 XXL-JOB 访问令牌",
                effect_not_applied=True,
            ) from None
        return token

    async def operate(self, endpoint, payload):
        if self.ctx.cancelled():
            raise PluginError("CANCELLED", effect_not_applied=True)
        headers = {
            "XXL-JOB-ACCESS-TOKEN": self.access_token(),
            "XXL-JOB-APPNAME": self.app_name,
            "Accept-Encoding": "identity",
        }
        try:
            await asyncio.wait_for(
                self.post(endpoint, payload, headers), timeout=self.timeout,
            )
        except UnicodeEncodeError:
            raise PluginError(
                "XXL_JOB_PARAMETER_INVALID", "执行参数必须是可编码为 UTF-8 的字符串",
                effect_not_applied=True,
            ) from None
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise PluginError(
                "XXL_JOB_CONNECTION_FAILED", "无法连接到 XXL-JOB 调度中心",
                effect_not_applied=True,
            ) from None
        except (asyncio.TimeoutError, httpx.RequestError):
            raise unknown_effect() from None

    async def post(self, endpoint, payload, headers):
        async with httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=False, trust_env=False,
        ) as client:
            async with client.stream(
                "POST", self.base_url + "/api/" + endpoint, json=payload, headers=headers,
            ) as response:
                if response.status_code != 200:
                    raise unknown_effect()
                body = bytearray()
                async for chunk in response.aiter_raw(chunk_size=8192):
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise unknown_effect()
                    body.extend(chunk)
        try:
            document = json.loads(body, object_pairs_hook=unique_json_object)
        except (ValueError, RecursionError):
            raise unknown_effect() from None
        if not isinstance(document, dict) or type(document.get("code")) is not int:
            raise unknown_effect()
        code = document["code"]
        if code == 200:
            return
        message = document.get("msg")
        if not isinstance(message, str) or message not in REJECTIONS.get(code, ()):
            raise unknown_effect()
        raise PluginError(
            "XXL_JOB_REJECTED", f"调度中心拒绝请求（业务码 {code}）",
            effect_not_applied=True,
        )
