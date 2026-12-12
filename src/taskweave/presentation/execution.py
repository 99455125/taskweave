"""Execution selection and query-cache policy using plain application records."""
import json
from dataclasses import dataclass
from collections.abc import Callable
from typing import Literal, Protocol, overload
from taskweave.core.data_contracts import RunSummary, TaskRecord, StepRecord
from taskweave.core.json_types import JSON
from taskweave.core.flow_machine import pending_actions
from taskweave.core.task_flow import conditional_branches, is_linear_flow
from taskweave.presentation.flow_editor import find_node
from taskweave.presentation.state import ExecutionPageState


def round_label(path):
    rounds = [int(part) + 1 for part in str(path or '').split('/') if part.isdigit()]
    return ' / '.join(f'第 {number} 轮' for number in rounds) if rounds else '主流程'


@dataclass(frozen=True)
class RunProgress:
    completed: int
    total: int | None
    current_nodes: tuple[str, ...] = ()
    has_snapshot: bool = True

    @property
    def fraction(self):
        return self.completed / self.total if self.total else None

    @property
    def count_label(self):
        if not self.has_snapshot and not self.completed:
            return '尚无执行快照'
        if self.total is None:
            return f'已完成 {self.completed} 次动作'
        return f'已完成 {self.completed}/{self.total} 步'

    @property
    def current_label(self):
        if self.current_nodes:
            return '当前节点：' + '；'.join(self.current_nodes)
        return ''


def run_progress(run):
    """Describe one task run from its frozen definition and recorded occurrences."""
    attempts = [attempt for attempt in run.get('attempts', []) if attempt.get('valid')]
    snapshot = json.loads(run.get('definition_json') or '{}')
    steps = snapshot.get('steps') if run.get('has_snapshot', True) else None
    if steps is None:
        return RunProgress(sum(a['status'] == 'SUCCEEDED' for a in attempts), None, has_snapshot=False)
    names = {step['step_id']: step['name'] for step in steps}
    attempts = [attempt for attempt in attempts if attempt['step_id'] in names]
    status = run['status']
    flow = snapshot.get('flow')
    waiting = run.get('waiting_step_id') or (run.get('waiting_input_header') or {}).get('step_id')
    has_current = status in {'READY', 'RUNNING', 'PAUSED', 'FAILED', 'INTERRUPTED'}
    if flow is not None and not is_linear_flow(flow):
        completed = sum(a['status'] == 'SUCCEEDED' for a in attempts)
        pending = pending_actions(json.loads(run.get('flow_cursor_json') or '{}'))
        current = []
        if has_current:
            locations = pending or [a for a in attempts if a['status'] == 'RUNNING']
            for location in locations:
                name = names.get(location['step_id'])
                if name:
                    current.append(_node_location(name, flow, location.get('execution_path')))
            if not current and waiting in names:
                current.append(names[waiting])
            if not current and status in {'FAILED', 'INTERRUPTED'}:
                failure = next((row for row in reversed(run.get('flow_instances', []))
                                if row['status'] in {'FAILED', 'UNKNOWN'}), None)
                if failure:
                    node, _ = find_node(flow, failure['node_id'])
                    if node:
                        name = names[node['step_id']] if node['kind'] == 'action' else node.get('name') or node['id']
                        current.append(_node_location(name, flow, failure.get('execution_path')))
        return RunProgress(completed, None, tuple(current))

    latest = {attempt['step_id']: attempt['status'] for attempt in attempts}
    completed = sum(value == 'SUCCEEDED' for value in latest.values())
    current = ()
    if has_current:
        request = json.loads(run.get('request_json') or '{}')
        start = (request.get('last_command') or {}).get('from')
        if status == 'READY' and not start:
            start = request.get('initial_start_step_id')
        order = list(_linear_step_ids(flow['root'])) if flow is not None else list(names)
        eligible = order[order.index(start):] if start in names else order
        step_id = waiting if waiting in names else next(
            (sid for sid in eligible if latest.get(sid) != 'SUCCEEDED'), None)
        if step_id is not None:
            current = (names[step_id],)
    return RunProgress(completed, len(steps), current)


def _node_location(name, flow, path):
    parts = iter(part.replace('~1', '/').replace('~0', '~') for part in (path or '').split('/')[1:])
    node = flow['root']
    rounds = []
    node_id = next(parts, None)
    while node is not None and node_id == node['id']:
        kind = node['kind']
        if kind == 'sequence':
            node_id = next(parts, None)
            node = next((child for child in node['children'] if child['id'] == node_id), None)
        elif kind == 'if':
            node = dict(conditional_branches(node)).get(next(parts, None))
            node_id = next(parts, None)
        elif kind in {'foreach', 'loop'}:
            index = next(parts, '')
            if not index.isdecimal():
                break
            rounds.append(f'第 {int(index) + 1} 轮')
            node = node['body']
            node_id = next(parts, None)
        else:
            break
    return f"{name} · {' / '.join(rounds)}" if rounds else name


def _linear_step_ids(node):
    if node['kind'] == 'action':
        yield node['step_id']
    else:
        for child in node['children']:
            yield from _linear_step_ids(child)


class ExecutionQuery(Protocol):
    @overload
    async def __call__(self, operation: Literal['run.list'], *, summaries: bool, run_ids=None, page=None) -> list[RunSummary]: ...
    @overload
    async def __call__(self, operation: Literal['sequence.run.list'], *, summaries: bool, run_ids=None, page=None) -> list[dict[str, JSON]]: ...
    @overload
    async def __call__(self, operation: Literal['run.get'], *, run_id: str, projection: str) -> dict[str, JSON]: ...
    @overload
    async def __call__(self, operation: Literal['sequence.run.get'], *, sequence_run_id: str, projection: str) -> dict[str, JSON]: ...
    @overload
    async def __call__(self, operation: Literal['environment.list']) -> list[dict[str, JSON]]: ...
    @overload
    async def __call__(self, operation: Literal['task.list']) -> list[TaskRecord]: ...
    @overload
    async def __call__(self, operation: Literal['step.list'], *, task_id: str) -> list[StepRecord]: ...


def combination_execution(run):
    """Project a combination as one selectable execution, retaining its frozen record."""
    return {**run, 'execution_kind': 'sequence', 'run_id': run['sequence_run_id'],
            'task_id': 'sequence:' + str(run['sequence_id']),
            'mode': run['snapshot'].get('mode', 'EXECUTION'),
            'environment_id': None, 'request_json': '{}', 'definition_json': None,
            'started_at': run['created_at'], 'attempts': [], 'wait_until': None,
            'waiting_step_id': None}


@dataclass(frozen=True)
class ExecutionRows:
    details: list[dict]
    environments: dict
    tasks: dict
    active_run: dict | None
    definition_steps: list[dict] | None
    signature: str
    list_signature: str



class ExecutionInteraction:
    PAGE_SIZE = 50

    def __init__(self, state: ExecutionPageState):
        self.state = state
        self.detail_cache = {}
        self.current_runs = {}
        self.inventory = {}
        self.catalogs = None
        self.active_run = None
        self.page_filter = ((), (), '')
        self.limit = self.PAGE_SIZE
        self.has_more = False
        self.before = None
        self.render_sequence = 0
        self.refresh_sequence = 0

    def invalidate_render(self):
        self.render_sequence += 1

    def rows_identity(self, page):
        state = self.state
        return (self.render_sequence, page, tuple(state.task_ids), tuple(state.statuses),
                state.run_id, state.selected_step_run_id, state.selected_step_id, state.search_query)

    def begin_refresh(self, page):
        self.refresh_sequence += 1
        return self.refresh_sequence, page

    def accepts_refresh(self, token, page):
        return token == (self.refresh_sequence, page) and page[1] in {'run', 'executions'}

    def detail_token(self, refresh, page):
        return refresh, page, self.state.run_id, self.state.selected_step_run_id, self.state.selected_step_id

    def accepts_detail(self, token, page):
        return self.accepts_refresh(token[0], page) and token == self.detail_token(token[0], page)

    async def load_rows(self, call: ExecutionQuery, page: Callable[[], tuple], *, force=True, changes=None, more=False):
        self.invalidate_render()
        identity = self.rows_identity(page())
        def current():
            return identity == self.rows_identity(page())

        filters = (tuple(self.state.task_ids), tuple(self.state.statuses), self.state.search_query.strip().casefold())
        changed_filter = filters != self.page_filter and (self.has_more or any(self.page_filter))
        resync = self.catalogs is None or changes is None or any(kind == 'resync' for kind, _ in changes)
        full = resync or changed_filter
        limit = self.PAGE_SIZE if changed_filter else self.limit
        incremental_page = more and not full
        if more:
            limit += self.PAGE_SIZE
        inventory = {} if full else self.inventory.copy()
        changed_ids = set()
        for kind, operation, key in (('run', 'run.list', 'run_id'),
                                     ('sequence', 'sequence.run.list', 'sequence_run_id')):
            ids = sorted({uid for topic, uid in changes or () if topic == kind})
            if not full and not incremental_page and not ids:
                continue
            if full or incremental_page:
                params = {'page': {'owners': filters[0], 'statuses': filters[1], 'search': filters[2],
                                   'before': self.before if incremental_page else None,
                                   'limit': (self.PAGE_SIZE if incremental_page else limit) + 1}}
            else:
                params = {'run_ids': ids}
            rows = await call(operation, summaries=True, **params)
            if not current(): return None
            returned = {row[key] for row in rows}
            for uid in set(ids) - returned:
                inventory.pop(uid, None)
            for row in rows:
                inventory[row[key]] = combination_execution(row) if kind == 'sequence' else row
            changed_ids.update(ids)
        # A route or alert can select an execution older than the first page.
        requested = self.state.run_id
        if full and requested and requested not in inventory and not any(filters):
            for operation, key in [('run.list', 'run_id'), ('sequence.run.list', 'sequence_run_id')]:
                found = await call(operation, summaries=True, run_ids=[requested])
                if not current(): return None
                for row in found:
                    inventory[row[key]] = combination_execution(row) if key == 'sequence_run_id' else row
                    if key == 'run_id' and row.get('sequence_run_id'):
                        requested = row['sequence_run_id']
                if requested in inventory:
                    break
        if resync:
            environments = {item['environment_id']: item['name'] for item in await call('environment.list')}
            if not current(): return None
            tasks = {item['task_id']: item for item in await call('task.list')}
            if not current(): return None
        else:
            tasks, environments = self.catalogs
            tasks, environments = dict(tasks), dict(environments)
        for run in inventory.values():
            if run.get('execution_kind') == 'sequence':
                tasks[run['task_id']] = {'name': run['snapshot']['name']}
            elif run.get('task_name'):
                tasks[run['task_id']] = {'name': run['task_name']}
            if run.get('environment_name'):
                environments[run['environment_id']] = run['environment_name']
        owner = inventory.get(self.state.run_id, {}).get('sequence_run_id')
        if owner and owner != self.state.run_id:
            self.select_run(owner)
            identity = self.rows_identity(page())
        details = self.search(self.filter_runs(reversed(inventory.values())), tasks)
        def ordering(run):
            return run.get('started_at') or '', run['run_id']
        details.sort(key=ordering, reverse=True)
        page_rows = details[:limit]
        if full or incremental_page:
            has_more = len(details) > limit
        else:
            has_more = self.has_more or len(details) > limit
        before = ordering(page_rows[-1]) if page_rows else None
        outside = next((row for row in details[limit:] if row['run_id'] == self.state.run_id), None)
        details = page_rows + ([outside] if outside else [])
        if self.state.run_id is None and self.state.signature is None and details:
            self.state.run_id = details[0]['run_id']
            identity = self.rows_identity(page())
        selected = next((row for row in details if row['run_id'] == self.state.run_id), None)
        active_run = None
        definition_steps = None
        if selected is not None:
            uid = selected['run_id']
            refresh_detail = uid in changed_ids or any(kind == 'result' and changed == uid
                                                        for kind, changed in changes or ())
            active_run = self.cached_detail(selected, force=(force and resync) or refresh_detail)
            if active_run is None:
                if selected.get('execution_kind') == 'sequence':
                    active_run = combination_execution(await call('sequence.run.get', sequence_run_id=uid, projection='progress'))
                else:
                    active_run = await call('run.get', run_id=uid, projection='progress')
                if not current(): return None
            if selected.get('execution_kind') != 'sequence':
                definition_steps = (json.loads(active_run['definition_json'])['steps'] if active_run['definition_json']
                                    else await call('step.list', task_id=active_run['task_id']))
                if not current(): return None
                self.selected_step(active_run, definition_steps)
            self.detail_cache.clear()
            self.remember(selected, active_run)
        if has_more or incremental_page:
            kept = {row['run_id'] for row in details}
            inventory = {key: row for key, row in inventory.items() if key in kept}
        self.inventory = inventory
        self.limit, self.before, self.has_more = limit, before, has_more
        if full:
            self.page_filter = filters
        self.catalogs = tasks, environments
        self.current_runs = {row['run_id']: row for row in details}
        self.active_run = active_run
        list_signature = self.summary([has_more, [self.list_summary(run, tasks, environments) for run in details]])
        signature = self.summary([list_signature, active_run, definition_steps,
                                  self.state.run_id, self.state.selected_step_id,
                                  self.state.task_ids, self.state.statuses, self.state.search_query])
        if signature == self.state.signature: return None
        self.state.signature = signature
        return ExecutionRows(details, environments, tasks, active_run, definition_steps, signature, list_signature)

    @staticmethod
    def list_summary(run, tasks, environments):
        """Only visible row data participates; events/results and selection do not."""
        if 'completed_count' in run:
            return [run['run_id'], tasks.get(run['task_id'], {}).get('name', '已删除任务'),
                    run['status'], run.get('started_at'), run.get('execution_kind'),
                    environments.get(run.get('environment_id'), run.get('deleted_environment_name') or '默认环境'),
                    run.get('step_count', 0), run.get('controlled', False), run['completed_count']]
        definition = json.loads(run.get('definition_json') or '{}')
        flow = definition.get('flow')
        completed = (sum(node['status'] == 'SUCCEEDED' for node in run['nodes'])
                     if run.get('execution_kind') == 'sequence' else
                     sum(bool(a.get('valid')) and a.get('status') == 'SUCCEEDED'
                         for a in run.get('attempts', [])))
        return [run['run_id'], tasks.get(run['task_id'], {}).get('name', '已删除任务'),
                run['status'], run.get('started_at'), run.get('execution_kind'),
                environments.get(run.get('environment_id'),
                    json.loads(run.get('request_json') or '{}').get('deleted_environment_name', '默认环境')),
                len(definition.get('steps', [])), flow is not None and not is_linear_flow(flow), completed]

    @staticmethod
    def default_step_id(run, steps):
        step_ids = {step['step_id'] for step in steps}
        latest = next((attempt['step_id'] for attempt in reversed(run.get('attempts', []))
                       if attempt.get('valid') and attempt.get('step_id') in step_ids), None)
        return latest or (steps[0]['step_id'] if steps else None)

    def selected_step(self, run, steps):
        state = self.state
        if state.selected_step_run_id == run['run_id'] and state.selected_step_id in {s['step_id'] for s in steps}:
            return state.selected_step_id
        state.selected_step_run_id = run['run_id']
        state.selected_step_id = self.default_step_id(run, steps)
        return state.selected_step_id

    def select_step(self, run_id, step_id):
        self.state.run_id = run_id
        self.state.selected_step_run_id = run_id
        self.state.selected_step_id = step_id

    def select_run(self, run_id):
        if self.state.run_id != run_id:
            self.state.selected_step_run_id = self.state.selected_step_id = None
        self.state.run_id = run_id

    def filter_runs(self, runs):
        return [run for run in runs if run['mode'] == 'EXECUTION'
                and (run.get('execution_kind') == 'sequence' or not run.get('sequence_run_id'))
                and (not self.state.task_ids or run['task_id'] in self.state.task_ids)
                and (not self.state.statuses or run['status'] in self.state.statuses)]

    @staticmethod
    def summary(row):
        return json.dumps(row, ensure_ascii=False, indent=2, default=str)

    def cached_detail(self, row, *, force):
        cached = self.detail_cache.get(row['run_id'])
        if cached and cached[0] == self.summary(row) and not force:
            return cached[1]
        return None

    def remember(self, row, detail):
        self.detail_cache[row['run_id']] = (self.summary(row), detail)

    def retain(self, rows, details):
        retained = {run['run_id'] for run in rows}
        self.detail_cache = {key: value for key, value in self.detail_cache.items() if key in retained}
        self.current_runs = {run['run_id']: run for run in details}

    def search(self, details, tasks):
        query = (self.state.search_query or '').strip().casefold()
        return [run for run in details if not query or query in tasks.get(run['task_id'], {}).get('name', '').casefold()
                or query in run['run_id'].casefold()]

    def dispose(self):
        self.invalidate_render()
        self.refresh_sequence += 1
        self.detail_cache.clear()
        self.current_runs.clear()
        self.inventory.clear()
        self.catalogs = self.active_run = self.before = None
        self.page_filter = ((), (), '')
        self.has_more = False
        self.limit = self.PAGE_SIZE
