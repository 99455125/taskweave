"""Bounded JSON wire values and the diagnostic result handler."""

import base64
import math
import re

from taskweave.plugins.sdk import PreparedResult


COLUMNS = [
    {"key": "node", "label": "节点"},
    {"key": "status", "label": "状态"},
    {"key": "summary", "label": "摘要"},
]
REDACTED = "[REDACTED]"
ACL_SECRET_RULE = re.compile(rb"(?<=\s)[#><!][^\s]+")
SECRET_CONFIG = re.compile(r"pass|masterauth|secret|token|credential|(?:private|tls).*key", re.IGNORECASE)


class WireValues:
    def __init__(self, secrets=(), max_items=2000, max_bytes=262144):
        self.secrets = sorted({value for value in secrets if value}, key=len, reverse=True)
        self.items = max_items
        self.bytes = max_bytes
        self.truncated = False

    def encode(self, value, depth=0):
        if self.items <= 0 or self.bytes <= 0 or depth >= 20:
            self.truncated = True
            return None
        self.items -= 1
        if isinstance(value, (list, tuple)):
            result = []
            for item in value:
                if self.items <= 0 or self.bytes <= 0:
                    self.truncated = True
                    break
                result.append(self.encode(item, depth + 1))
            return result
        if isinstance(value, bytes):
            for secret in self.secrets:
                value = value.replace(secret.encode("utf-8"), REDACTED.encode())
            try:
                return self._text(value.decode("utf-8"), redact=False)
            except UnicodeDecodeError:
                allowed = max(0, (self.bytes - 32) // 4 * 3)
                if len(value) > allowed:
                    self.truncated = True
                encoded = base64.b64encode(value[:allowed]).decode("ascii")
                self.bytes -= len(encoded) + 32
                return {"encoding": "base64", "data": encoded}
        if isinstance(value, str):
            return self._text(value)
        if value is None or type(value) in (bool, int):
            return value
        if type(value) is float:
            return value if math.isfinite(value) else str(value)
        # RESP2 Lua replies can contain individual Redis errors in arrays.
        self.truncated = True
        return {"error": "REDIS_RESPONSE_ITEM_UNSUPPORTED"}

    def _text(self, value, redact=True):
        if redact:
            for secret in self.secrets:
                value = value.replace(secret, REDACTED)
        data = value.encode("utf-8")
        if len(data) > self.bytes:
            self.truncated = True
            data = data[:self.bytes]
        self.bytes -= len(data)
        return data.decode("utf-8", errors="ignore")


def public_reply(command, value):
    if command is None:
        return value
    name, sub = command.name, command.subcommand
    if (name, sub) in {("ACL", "LOG"), ("SLOWLOG", "GET")}:
        return REDACTED
    if name == "ACL" and sub == "LIST":
        return [ACL_SECRET_RULE.sub(REDACTED.encode(), rule) for rule in value]
    if name == "ACL" and sub == "GETUSER" and isinstance(value, list):
        result = list(value)
        for index in range(0, len(result) - 1, 2):
            if result[index] == b"passwords":
                result[index + 1] = [REDACTED] * len(result[index + 1])
        return result
    if name == "CONFIG" and sub == "GET" and isinstance(value, list):
        result = list(value)
        for index in range(0, len(result) - 1, 2):
            key = result[index]
            if isinstance(key, bytes):
                key = key.decode("utf-8", errors="replace")
            if SECRET_CONFIG.search(key):
                result[index + 1] = REDACTED
        return result
    return value


class FailureResult:
    def schema(self):
        return {"tables": {}, "indexes": {}}

    def prepare(self, request):
        return PreparedResult("json", payload=request.payload)

    def parse(self, stored):
        return stored

    def preview(self, stored):
        return {"renderer": "table", "data": stored["table"]}
