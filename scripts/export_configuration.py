#!/usr/bin/env python3
"""Export workspace configuration without execution history or result files."""
import argparse
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import zipfile

from taskweave.infrastructure.locking import InstanceLock
from taskweave.infrastructure.sqlite_storage import default_home, initialize, validate_schema


KEEP_TABLES = (
    'environments', 'organization_categories', 'tasks', 'steps',
    'task_sequences', 'step_contexts', 'step_context_captures',
)
CONFIG_FILES = ('plugins.json', 'workbench.json', 'model.json')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def export_configuration(source, output):
    source, output = Path(source).expanduser().resolve(), Path(output).expanduser().resolve()
    source_db = source / 'taskweave.db'
    if not source_db.is_file():
        raise FileNotFoundError(f'找不到工作空间数据库：{source_db}')
    lock = InstanceLock(source / 'coordinator.lock')
    try:
        output.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        archive = output / f'TaskWeave-config-{stamp}.zip'
        with tempfile.TemporaryDirectory(prefix='taskweave-config-export-') as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            target_db = workspace / 'taskweave.db'
            initialize(target_db, 'control')
            counts = {}
            with closing(sqlite3.connect(source_db.as_uri() + '?mode=ro', uri=True)) as reader, \
                    closing(sqlite3.connect(target_db)) as writer:
                reader.execute('BEGIN')
                validate_schema(reader, 'control')
                writer.execute('PRAGMA foreign_keys=ON')
                for table in KEEP_TABLES:
                    rows = reader.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
                    if rows:
                        placeholders = ','.join('?' for _ in rows[0])
                        writer.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', rows)
                    if writer.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall() != rows:
                        raise ValueError(f'复制数据不一致：{table}')
                    counts[table] = len(rows)
                writer.commit()
                validate_schema(writer, 'control')
                if writer.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ValueError('数据库完整性检查失败')
                if writer.execute('PRAGMA foreign_key_check').fetchall():
                    raise ValueError('数据库引用检查失败')
                tables = [r[0] for r in writer.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
                for table in tables:
                    if table not in KEEP_TABLES and writer.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]:
                        raise ValueError(f'包含非配置数据：{table}')
                tasks = {r[0] for r in writer.execute('SELECT task_id FROM tasks')}
                environments = {r[0] for r in writer.execute('SELECT environment_id FROM environments')}
                for (nodes,) in writer.execute('SELECT nodes_json FROM task_sequences'):
                    for node in json.loads(nodes):
                        if node['task_id'] not in tasks or (node.get('environment_id') is not None
                                                           and node['environment_id'] not in environments):
                            raise ValueError('组合引用了缺失的任务或环境')
            settings = []
            for name in CONFIG_FILES:
                path = source / name
                if path.is_file():
                    data = path.read_bytes()
                    json.loads(data)
                    (workspace / name).write_bytes(data)
                    settings.append(name)
            (root / 'manifest.json').write_text(json.dumps({
                'format': 1, 'exported_at': datetime.now().astimezone().isoformat(),
                'included_record_counts': counts, 'software_settings': settings,
                'database_integrity': 'ok', 'foreign_keys': 'ok',
            }, ensure_ascii=False, indent=2), encoding='utf-8')
            (root / '迁移说明.txt').write_text(
                '包含任务、步骤、组合、环境、任务采集上下文及现有软件设置。\n'
                '不包含执行历史、结果附件、单独导出文件、日志、备份和工作目录位置标记。\n'
                '环境和任务路径原样保留，系统环境变量需在目标电脑配置。\n'
                'Windows：完全退出 TaskWeave，备份原工作目录，将包内 workspace 放到 D:\\taskweave 下。\n'
                '确认数据库为 D:\\taskweave\\workspace\\taskweave.db，不要多套一层目录。\n'
                '若此前另选过工作目录，请在软件设置中选择该目录。使用匹配数据库结构的程序版本。\n'
                '配置可能包含账号和连接信息，请私下保存和传输。\n', encoding='utf-8')
            staged = root / 'configuration.zip'
            with zipfile.ZipFile(staged, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
                for path in sorted(root.rglob('*')):
                    if path.is_file() and path != staged:
                        bundle.write(path, path.relative_to(root).as_posix())
            with zipfile.ZipFile(staged) as bundle:
                if bundle.testzip() is not None or bundle.read('workspace/taskweave.db') != target_db.read_bytes():
                    raise ValueError('压缩包校验失败')
            with archive.open('xb') as stream:
                try:
                    os.chmod(archive, 0o600)
                    with staged.open('rb') as incoming:
                        shutil.copyfileobj(incoming, stream)
                except BaseException:
                    archive.unlink(missing_ok=True)
                    raise
        archive.with_name(archive.name + '.sha256').write_text(
            f'{digest(archive)}  {archive.name}\n', encoding='utf-8')
        return archive, counts
    finally:
        lock.close()


def main():
    parser = argparse.ArgumentParser(description='打包 TaskWeave 配置；请先退出该工作空间的程序。')
    parser.add_argument('--source', type=Path, default=default_home(), help='源工作空间，默认使用当前工作空间配置')
    parser.add_argument('--output', type=Path, default=Path.home() / 'Desktop', help='输出目录，默认为桌面')
    args = parser.parse_args()
    try:
        archive, counts = export_configuration(args.source, args.output)
    except Exception as exc:
        from taskweave.core.validation import TaskError
        code = exc.code if isinstance(exc, TaskError) else type(exc).__name__
        parser.exit(1, f'打包失败：{code}。请确认已退出 TaskWeave、源目录正确且配置格式有效。\n')
    print(f'迁移包：{archive}\n大小：{archive.stat().st_size / 1024 / 1024:.1f} MiB')
    print('记录数量：' + json.dumps(counts, ensure_ascii=False))


if __name__ == '__main__':
    main()
