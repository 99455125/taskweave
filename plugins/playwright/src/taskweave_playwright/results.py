"""Staged browser files and failure evidence."""

import asyncio
from taskweave.plugins.sdk import PreparedResult
from .locators import snapshot


class FileResult:
    def __init__(self, media_type):
        self.media_type = media_type

    def schema(self):
        return {"kind": "file"}

    def prepare(self, request):
        return PreparedResult(
            "file",
            staged_token=request.payload["staged_file"],
            media_type=self.media_type,
        )

    def parse(self, stored):
        return stored

    def preview(self, parsed):
        return {"file": parsed}


async def failure_results(ctx, error):
    deadline = asyncio.get_running_loop().time() + .75
    for role, page in getattr(ctx, '_playwright_result_pages', [])[:8]:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        if not page.is_closed():
            try:
                data = await asyncio.wait_for(snapshot(page), remaining)
                ctx.emit('BrowserFailureSnapshot', {'role': role, 'snapshot': data})
            except Exception:
                ctx.emit('BrowserFailureSnapshotUnavailable', {'role': role})
    return []
