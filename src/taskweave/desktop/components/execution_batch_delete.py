"""Select and delete loaded formal executions through their existing operations."""

from dataclasses import dataclass

from nicegui import ui

from taskweave.core.validation import TaskError


@dataclass(frozen=True)
class DeleteTarget:
    run_id: str
    name: str
    status: str
    is_sequence: bool

    @property
    def blocked_reason(self):
        if self.is_sequence and self.status in {'READY', 'RUNNING'}:
            return '请先停止组合执行，再删除'
        if self.status == 'RUNNING':
            return '请先结束正在执行的步骤，再删除执行'
        return ''

    @property
    def label(self):
        return f'{self.name} · #{self.run_id}'

    @property
    def change(self):
        return ('sequence' if self.is_sequence else 'run', self.run_id)

    async def delete(self, call):
        if self.is_sequence:
            await call('sequence.run.delete', sequence_run_id=self.run_id)
        else:
            await call('run.delete', run_id=self.run_id)


class ExecutionBatchDelete:
    def __init__(self, call, refresh):
        self.call, self.refresh = call, refresh
        self.active = self.busy = False
        self.scope = self.loaded_scope = None
        self.revision = 0
        self.dialog = None
        self.targets = {}
        self.selected = set()
        self.errors = {}
        self.rows = {}
        self.entry = None
        self.result = ''

    def mount(self):
        with ui.row().classes('w-full items-center justify-between gap-1'):
            ui.label('执行实例').classes('text-sm font-medium text-gray-500')
            self.entry = ui.button('批量删除', on_click=self.enter).props('flat dense').classes('tw-button tw-ghost')

        with ui.column().classes('w-full gap-1') as self.actions:
            self.count = ui.label().props('role=status').classes('text-sm')
            with ui.row().classes('w-full gap-1 items-center'):
                self.select_all = ui.button('全选已加载', on_click=self.select_loaded).props('flat dense')
                self.delete_button = ui.button('删除所选', on_click=self.confirm).props('outline dense color=negative')
                self.exit = ui.button('退出批量', on_click=self.leave).props('flat dense')
            self.outcome = ui.label().props('role=status').classes('text-sm whitespace-pre-line break-all')
        self.update()

    def checkbox(self, run_id):
        check = ui.checkbox().props('dense').classes('shrink-0')
        check.on_value_change(lambda event: self.select(run_id, event.value))
        check.set_visibility(False)
        return check

    def sync(self, details, tasks, controls):
        self.targets = {run['run_id']: DeleteTarget(
            run['run_id'], tasks.get(run['task_id'], {}).get('name', '已删除任务'),
            run['status'], run.get('execution_kind') == 'sequence') for run in details}
        self.loaded_scope = self.scope
        self.rows = controls
        self.selected.intersection_update(self.targets)
        self.update()

    def set_scope(self, scope):
        if self.scope == scope:
            return
        self.scope = scope
        self.revision += 1
        self.clear()

    def dispose(self):
        self.active = False
        self.targets.clear()
        self.loaded_scope = None
        self.set_scope(None)
        self.rows = {}
        self.entry = None

    def clear(self):
        self.selected.clear()
        self.errors.clear()
        self.result = ''
        if self.dialog is not None:
            self.dialog.submit(False)
        self.update()

    def enter(self):
        if self.visible_targets and not self.busy:
            self.active = True
            self.update()

    def leave(self):
        if not self.busy:
            self.active = False
            self.clear()

    def select(self, run_id, checked):
        if checked == (run_id in self.selected):
            return
        target = self.visible_targets.get(run_id)
        if not self.active or self.busy or self.dialog is not None or target is None:
            self.update()
            return
        if checked and not target.blocked_reason:
            self.selected.add(run_id)
        elif not checked:
            self.selected.discard(run_id)
            self.errors.pop(run_id, None)
        self.update()

    @property
    def visible_targets(self):
        return self.targets if self.scope == self.loaded_scope else {}

    @property
    def eligible(self):
        return {run_id for run_id, target in self.visible_targets.items() if not target.blocked_reason}

    def select_loaded(self):
        if self.active and not self.busy and self.dialog is None:
            self.selected.update(self.eligible)
            self.update()

    def update(self):
        if self.entry is None or self.entry.is_deleted:
            return
        locked = self.busy or self.dialog is not None
        visible_targets, eligible = self.visible_targets, self.eligible
        self.entry.set_visibility(not self.active)
        self.entry.set_enabled(not locked and bool(visible_targets))
        self.actions.set_visibility(self.active)
        self.count.set_text('正在删除…' if self.busy else f'已选 {len(self.selected)} 条')
        self.select_all.set_enabled(not locked and bool(eligible - self.selected))
        self.delete_button.set_enabled(not locked and bool(self.selected) and self.selected <= eligible)
        self.exit.set_enabled(not locked)
        missing_errors = [f'{target.label} · {reason}'
                          for target, reason in self.errors.values() if target.run_id not in visible_targets]
        self.outcome.set_text('\n'.join(filter(None, [self.result, *missing_errors])))
        self.outcome.set_visibility(bool(self.outcome.text))
        for run_id, controls in self.rows.items():
            target = visible_targets.get(run_id)
            check, note = controls['batch_checkbox'], controls['batch_note']
            selected = run_id in self.selected
            blocked = target.blocked_reason if target else ''
            check.set_visibility(self.active)
            check.set_enabled(not locked and target is not None and (selected or not blocked))
            if target:
                check.props['aria-label'] = f'选择 {target.label}'
            check.set_value(selected)
            failure = self.errors.get(run_id)
            note.set_text(failure[1] if failure else blocked)
            note.set_visibility(self.active and bool(note.text))

    async def confirm(self):
        if not self.active or self.busy or self.dialog is not None:
            return
        if not self.selected or not self.selected <= self.eligible:
            return
        targets = [target for key, target in self.visible_targets.items() if key in self.selected]
        revision = self.revision
        with ui.dialog() as dialog, ui.card().classes('tw-confirm-dialog'):
            ui.label(f'删除 {len(targets)} 条执行记录？').classes('tw-confirm-title')
            ui.label('日志和结果会一并删除，删除后无法恢复。任务和任务组合定义会保留。').classes('tw-confirm-description')
            if any(target.is_sequence for target in targets):
                ui.label('组合执行的子执行记录及结果也会一并删除。').classes('tw-confirm-description')
            with ui.column().classes('w-full max-h-48 overflow-auto gap-1').props('role=list'):
                for target in targets:
                    ui.label(target.label).classes('text-sm break-all').props('role=listitem')
            with ui.row().classes('tw-confirm-actions'):
                ui.button('取消', on_click=lambda: dialog.submit(False)).props('outline').classes('tw-confirm-cancel')
                ui.button('确认批量删除', on_click=lambda: dialog.submit(True)).props('outline color=negative').classes('tw-confirm-danger')
        self.dialog = dialog
        self.update()
        try:
            confirmed = await dialog
        finally:
            self.dialog = None
            if not dialog.is_deleted:
                dialog.delete()
        if not confirmed or revision != self.revision:
            self.update()
            return
        self.busy = True
        self.result = ''
        self.update()
        deleted, errors = set(), {}
        try:
            for target in targets:
                latest = self.visible_targets.get(target.run_id)
                try:
                    if revision == self.revision and latest and latest.blocked_reason:
                        raise TaskError('RUN_BUSY', latest.blocked_reason)
                    await target.delete(self.call)
                except TaskError as exc:
                    reason = '请先停止组合执行，再删除' if exc.code == 'SEQUENCE_RUN_BUSY' else str(exc)
                    errors[target.run_id] = (target, reason)
                except Exception:
                    errors[target.run_id] = (target, '删除失败，请查看服务日志后重试')
                else:
                    deleted.add(target.run_id)
            result = f'已删除 {len(deleted)} 条' + (f'，{len(errors)} 条未删除' if errors else '')
            if revision == self.revision:
                self.selected.difference_update(deleted)
                for run_id in deleted:
                    self.errors.pop(run_id, None)
            if self.active:
                self.errors.update(errors)
                self.result = result
            else:
                reasons = [f'{target.label} · {reason}' for target, reason in errors.values()]
                ui.notify('\n'.join([result, *reasons]), type='warning' if errors else 'positive',
                          multi_line=bool(reasons), close_button=True)
            await self.refresh(frozenset(target.change for target in targets), deleted)
        finally:
            self.busy = False
            self.update()
