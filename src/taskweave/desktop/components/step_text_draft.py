"""Keep the editable step text in its browser until a document action reads it."""

import asyncio
import json

from nicegui import core, ui

from taskweave.core.validation import TaskError


FIELDS = {'name': 'name', 'step_description': 'step_description',
          'step_notes': 'step_notes', 'code': 'step_content'}


class _LocalText:
    """The original NiceGUI components already edit locally. Omit their wire listener."""
    def on(self, type, *args, **kwargs):
        if type == 'update:value' and not kwargs.get('js_handler'):
            return self
        return super().on(type, *args, **kwargs)

    def accept_browser_value(self, value):
        # Keep the last server-issued Vue prop. Sending a snapshot back as a prop
        # could erase a newer keystroke made while the action was in flight.
        previous = self.props['value']
        self._send_update_on_value_change = False
        try:
            self.set_value(value)
        finally:
            with self.props.suspend_updates():
                self.props['value'] = previous
            self._send_update_on_value_change = True


class DraftInput(_LocalText, ui.input):
    pass


class DraftTextarea(_LocalText, ui.textarea):
    pass


class DraftCode(_LocalText, ui.codemirror):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # CodeMirror's default update method replaces the document on *any*
        # update, including toggling visibility while previewing generated code.
        self._update_method = None
        self.pending_write = None
        self.revision = 0
        self.on_value_change(self._send_programmatic_value)
        self.on('update:value', js_handler=f'''() => {{
            const code = getElement({self.id});
            code.stepTextRevision = (code.stepTextRevision ?? 0) + 1;
            code.updateFailureComparison?.();
        }}''')

    def show_failure_difference(self, label, executed):
        if not core.is_loop_running():
            label.bind_visibility_from(self, 'value', lambda value: value != executed)
            return
        self.client.run_javascript(f'''
            const code = getElement({self.id});
            const label = document.getElementById("c{label.id}");
            if (!code || !label) return;
            const executed = {json.dumps(executed)};
            code.updateFailureComparison = () => {{
                if (!label.isConnected) {{
                    delete code.updateFailureComparison;
                    return;
                }}
                const doc = code.editor.state.doc;
                label.classList.toggle('hidden', doc.length === executed.length && doc.toString() === executed);
            }};
            code.updateFailureComparison();
        ''')

    def _send_programmatic_value(self, event):
        if self._send_update_on_value_change and self.client.has_socket_connection:
            revision = self.revision
            async def send():
                return await self.client.run_javascript(f"""
                    const code = getElement({self.id});
                    if (!code?.editor) return null;
                    if ((code.stepTextRevision ?? 0) !== {revision}) {{
                        return {{value: code.editor.state.doc.toString(), revision: code.stepTextRevision}};
                    }}
                    code.setEditorValue({json.dumps(event.value)});
                    code.updateFailureComparison?.();
                    return true;
                """)
            self.pending_write = asyncio.create_task(send())

    async def finish_write(self):
        write = self.pending_write
        if write is None:
            return
        try:
            result = await write
        finally:
            if self.pending_write is write:
                self.pending_write = None
        if result is True:
            return
        if isinstance(result, dict):
            self.revision = result['revision']
            self.accept_browser_value(result['value'])
            raise TaskError('EDIT_CONFLICT', '代码在操作期间已修改，当前草稿已保留。')
        raise TaskError('EDITOR_CHANGED', '代码编辑器已切换。')


# pagehide runs synchronously before the socket disappears, including hard
# reloads while the cursor is still in the field. Only that tab's recovery uses
# sessionStorage. Live keystrokes do not serialize the document or send events.
_INSTALL = """
const {ids, baseline, factoryHash, task, step} = CONFIG;
const token = ids.code;
const key = JSON.stringify(['taskweave.step.text', TAB_ID, task, step]);
window.taskweaveStepText?.dispose();
let saved = baseline;
let hash = factoryHash;
let composition = null;
const inputs = () => Object.fromEntries(Object.entries(ids).map(([field, id]) => {
    const vm = getElement(id);
    const input = field === 'code' ? vm?.editor : vm?.$refs.qRef?.getNativeElement();
    if (!input) throw new Error('Step input is unavailable');
    return [field, input];
}));
const values = () => Object.fromEntries(Object.entries(inputs()).map(([field, input]) =>
    [field, field === 'code' ? input.state.doc.toString() : input.value]));
const pagehide = () => {
    if (!getElement(token)) return;
    const fields = values();
    const changed = Object.keys(fields).some(field => fields[field] !== saved[field]);
    if (changed) sessionStorage.setItem(key, JSON.stringify({fields, baseline: saved, hash}));
    else sessionStorage.removeItem(key);
};
const relevant = target => Object.values(ids).some(id => {
    const cmp = getElement(id);
    const root = cmp?.editor?.contentDOM ?? cmp?.$refs.qRef?.getNativeElement();
    return root && (root === target || root.contains(target));
});
const start = event => { if (relevant(event.target)) composition = event.target; };
const end = event => { if (event.target === composition) composition = null; };
document.addEventListener('compositionstart', start, true);
document.addEventListener('compositionend', end, true);
window.addEventListener('pagehide', pagehide);
const state = window.taskweaveStepText = {
    token,
    async read(expectedHash) {
        if (composition) {
            await new Promise(resolve => composition.addEventListener('compositionend', resolve, {once: true}));
            await new Promise(resolve => setTimeout(resolve, 0));
        }
        if (window.taskweaveStepText !== state) return null;
        return {fields: values(), revision: getElement(token).stepTextRevision ?? 0,
                hash, baseline: hash === expectedHash ? undefined : saved};
    },
    acknowledge(fields, newHash) {
        saved = fields;
        hash = newHash;
        sessionStorage.removeItem(key);
    },
    dispose() {
        window.removeEventListener('pagehide', pagehide);
        document.removeEventListener('compositionstart', start, true);
        document.removeEventListener('compositionend', end, true);
        if (window.taskweaveStepText === state) delete window.taskweaveStepText;
    },
    discard() {
        sessionStorage.removeItem(key);
        state.dispose();
    },
};
const raw = sessionStorage.getItem(key);
if (raw) {
    const draft = JSON.parse(raw);
    for (const [field, value] of Object.entries(draft.fields)) {
        if (field === 'code') {
            const code = getElement(token);
            code.setEditorValue(value);
            code.updateFailureComparison?.();
        }
        else getElement(ids[field]).inputValue = value;
    }
    hash = draft.hash;
    saved = draft.baseline;
    sessionStorage.removeItem(key);
}
"""


class StepTextDraft:
    def __init__(self, controls, baseline):
        self.controls = {key: controls[key] for key in FIELDS}
        self.client = self.controls['code'].client
        self.token = self.controls['code'].id
        self.lock = asyncio.Lock()
        self.applying = False
        self.recovery_checked = False
        data = {'ids': {key: control.id for key, control in self.controls.items()},
                'baseline': self.fields(baseline), 'factoryHash': baseline['content_hash'],
                'task': baseline['task_id'], 'step': baseline['step_id']}
        if core.is_loop_running():
            self.client.run_javascript(_INSTALL.replace('CONFIG', json.dumps(data)))

    @staticmethod
    def fields(document):
        return {key: document.get(field, '') for key, field in FIELDS.items()}

    def _command(self, method, *args):
        arguments = ','.join(json.dumps(arg) for arg in args)
        return (f'const draft = window.taskweaveStepText; '
                f'if (draft?.token === {self.token}) return draft.{method}({arguments}); return null;')

    async def read(self, expected_hash):
        if self.client.environ is None and not self.client.has_socket_connection:
            return None  # an unmounted server-side component
        if not self.client.has_socket_connection:
            raise TaskError('EDITOR_DISCONNECTED', '编辑器已断开连接，请重新连接后再操作。')
        try:
            code = self.controls['code']
            await code.finish_write()
            result = await self.client.run_javascript(self._command('read', expected_hash), timeout=8)
        except (TimeoutError, RuntimeError) as exc:
            raise TaskError('EDITOR_NOT_READY', '请完成当前输入，等待编辑器连接后重试。') from exc
        if not isinstance(result, dict) or set(result.get('fields', {})) != set(FIELDS):
            raise TaskError('EDITOR_CHANGED', '编辑器已切换，请在当前步骤重新操作。')
        if not all(isinstance(value, str) for value in result['fields'].values()):
            raise TaskError('FORM_INVALID', '步骤文本需要是字符串。')
        code.revision = result['revision']
        return result

    def acknowledge(self, saved):
        if core.is_loop_running():
            self.client.run_javascript(self._command('acknowledge', self.fields(saved), saved['content_hash']))

    def discard(self):
        if core.is_loop_running():
            self.client.run_javascript(self._command('discard'))

    def dispose(self):
        if core.is_loop_running():
            self.client.run_javascript(self._command('dispose'))
