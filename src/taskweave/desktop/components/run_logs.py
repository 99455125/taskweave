"""Opt-in incremental log display shared by execution and step debugging."""
import asyncio
import json
from nicegui import ui
from taskweave.presentation.polling import LogStreamState
from taskweave.desktop.display import readable_metadata


def render_log_text(controller, button, text):
    """Retain the full document on the server; render one plain-text page."""
    page_size, index = 24000, 0
    pages = max(1, (len(text) + page_size - 1) // page_size)
    output = ui.textarea('日志内容', value=text[:page_size]).props('readonly rows=12').classes('w-full font-mono')
    status = ui.label().classes('text-xs text-gray-500')

    def show(offset=0):
        nonlocal index
        index = max(0, min(pages - 1, index + offset))
        output.value = text[index * page_size:(index + 1) * page_size]
        status.text = f'第 {index + 1} / {pages} 页 · 共 {len(text)} 字符'
        previous.set_enabled(index > 0)
        following.set_enabled(index + 1 < pages)

    async def copy():
        await controller.copy_text(text)
        ui.notify('完整日志已复制')

    with ui.row().classes('w-full items-center gap-2 flex-wrap'):
        previous = ui.button('上一页', on_click=lambda: show(-1)).props('flat')
        following = ui.button('下一页', on_click=lambda: show(1)).props('flat')
        button('复制完整日志', copy, flat=True)
    show()


class LiveRunLogs:
    def __init__(self, controller, run_id, current, *, allowed=lambda: True, names=None):
        self.controller, self.run_id = controller, run_id
        self.current, self.allowed, self.names = current, allowed, names or {}
        self.interaction = LogStreamState()
        self.button = ui.button('实时日志', on_click=self.toggle).props('flat')
        self.area = ui.column().classes('w-full min-w-0')
        with self.area:
            self.output = ui.textarea('实时日志').props('readonly rows=10').classes('w-full font-mono')
            self.status = ui.label().classes('text-xs text-gray-500')
        self.area.set_visibility(False)
        self._read_again = False

    @property
    def cursor(self): return self.interaction.cursor
    @property
    def enabled(self): return self.interaction.enabled
    @property
    def loading(self): return self.interaction.polling.loading
    @property
    def text(self): return self.interaction.text

    def valid(self):
        return not self.area.is_deleted and self.current()

    async def toggle(self):
        if not self.valid():
            return
        self.interaction.toggle()
        self.area.set_visibility(self.enabled)
        self.button.text = '收起实时日志' if self.enabled else '实时日志'
        if self.enabled:
            await self.on_change()

    def _can_read(self):
        return self.valid() and self.enabled and self.allowed() and self.interaction.error_code is None

    def _format(self, events):
        chunks = []
        for event in events:
            clean = {key: value for key, value in event.items() if key != 'sequence'}
            text = json.dumps(readable_metadata(clean, self.names), ensure_ascii=False, indent=2, default=str)
            truncated = len(text) > 12000 or event.get('payload_truncated')
            chunks.append(text[:12000] + ('\n[单条摘要已截短，请查看完整日志]' if truncated else ''))
        return '\n'.join(chunks)

    async def on_change(self):
        if not self._can_read():
            return
        self._read_again = True
        if self.loading:
            return
        while self._read_again and self._can_read():
            self._read_again = False
            polling = self.interaction.polling
            polling.observe(self.run_id, visible=True)
            token = polling.begin(self.run_id, now=0)
            try:
                page = await self.controller.call('run.events.page', run_id=self.run_id, after=self.cursor, limit=100)
                addition = await asyncio.to_thread(self._format, page['events'])
                if not self._can_read() or not polling.accepts(token):
                    continue
                self.interaction.apply_page(page, addition)
                if self.output.value != self.text:
                    self.output.value = self.text
                self.status.text = '正在读取后续日志…' if page['has_more'] else '已更新至最新日志'
                self._read_again |= page['has_more']
            except Exception as exc:
                if self._can_read() and polling.accepts(token):
                    code = getattr(exc, 'code', type(exc).__name__)
                    self.interaction.fail(code)
                    self.status.text = f'日志读取失败：{code}；关闭后重新打开可重试'
            finally:
                polling.complete(token)

    def dispose(self):
        self.interaction.dispose()
