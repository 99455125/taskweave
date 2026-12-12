"""Validate public execution history and projection query parameters."""
from taskweave.core.validation import TaskError


def _strings(value):
    return isinstance(value, (tuple, list)) and all(isinstance(item, str) and item for item in value)


def validate_history_query(summaries, run_ids, page, mode='EXECUTION'):
    if type(summaries) is not bool or mode not in ('TRIAL', 'EXECUTION'):
        raise TaskError('FORM_INVALID', '无效的执行摘要查询')
    if run_ids is not None and not _strings(run_ids):
        raise TaskError('FORM_INVALID', '运行编号须为字符串列表')
    if page is None:
        return
    if (not isinstance(page, dict) or set(page) - {'limit', 'before', 'owners', 'statuses', 'search'}
        or run_ids is not None or mode != 'EXECUTION'
        or type(page.get('limit')) is not int or not 1 <= page['limit'] <= 2**63 - 1
        or not isinstance(page.get('search', ''), str) or not _strings(page.get('owners', []))
        or not _strings(page.get('statuses', []))):
        raise TaskError('FORM_INVALID', '无效的执行分页条件')
    statuses = {'READY', 'RUNNING', 'PAUSED', 'FAILED', 'WAITING_INPUT', 'BLOCKED',
                'DELETING', 'INTERRUPTED', 'SUCCEEDED', 'CANCELLED'}
    if any(value not in statuses for value in page.get('statuses', [])):
        raise TaskError('FORM_INVALID', '无效的执行状态筛选')
    before = page.get('before')
    if before is not None and (not isinstance(before, (list, tuple)) or len(before) != 2
            or not all(isinstance(item, str) for item in before) or not before[1]):
        raise TaskError('FORM_INVALID', '无效的执行分页游标')


def validate_projection(projection, allowed, attempt_id=None):
    if projection not in (None, *allowed):
        raise TaskError('FORM_INVALID', '无效的执行读取范围')
    if attempt_id is not None and (projection != 'results' or not isinstance(attempt_id, str) or not attempt_id):
        raise TaskError('FORM_INVALID', '无效的步骤尝试编号')
