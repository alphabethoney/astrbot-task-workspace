#!/usr/bin/env python3
"""Install/roll back a matched core + plugin release while AstrBot is stopped."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

PACKAGE = Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def atomic_write(path, data, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.dual-window-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def ensure_stopped():
    result = subprocess.run(['systemctl', 'is-active', 'astrbot.service'], capture_output=True, text=True, timeout=10)
    if result.returncode not in (3, 4) or result.stdout.strip() not in ('inactive', 'failed', 'unknown'):
        raise RuntimeError('必须先在主机停止 astrbot.service；无法确认服务已停止时拒绝部署')


def sources(root, site):
    for directory, target_root in [('core', site), ('plugins', root / 'data/plugins')]:
        for src in sorted((PACKAGE / directory).rglob('*')):
            if not src.is_file() or '__pycache__' in src.parts or src.suffix == '.pyc':
                continue
            relative = src.relative_to(PACKAGE / directory)
            baseline = PACKAGE / 'baseline' / (relative if directory == 'core' else Path('plugins') / relative)
            yield src, target_root / relative, baseline


def preflight(root, site):
    release = json.loads((PACKAGE / 'release.json').read_text())
    metadata = (PACKAGE / 'plugins/astrbot_plugin_task_workspace/metadata.yaml').read_text()
    if PACKAGE.name != release['directory'] or f"version: {release['version']}\n" not in metadata:
        raise RuntimeError('候选目录、集成版本与插件版本不一致')
    manifest = json.loads((PACKAGE / 'release_hashes.json').read_text())
    for relative, expected in manifest.items():
        if digest(PACKAGE / relative) != expected:
            raise RuntimeError(f'发布包校验失败：{relative}')
    compatibility = json.loads((PACKAGE / 'compatible_hashes.json').read_text())
    for src, target, baseline in sources(root, site):
        if target.is_symlink():
            raise RuntimeError(f'目标为符号链接，拒绝替换：{target}')
        accepted = [digest(baseline), digest(src), *compatibility.get(str(src.relative_to(PACKAGE)), [])]
        if digest(target) not in accepted:
            raise RuntimeError(f'线上文件与基线或本发布包不一致，请重新合并：{target}')
    config = root / 'data/config/astrbot_plugin_task_workspace_config.json'
    data = json.loads(config.read_text(encoding='utf-8-sig'))
    if not data.get('enabled') or not data.get('allowed_sessions'):
        raise RuntimeError('工作区必须已启用且配置明确的授权会话')
    core = json.loads((root / 'data/cmd_config.json').read_text(encoding='utf-8-sig'))
    platform = core.get('platform_settings', {})
    if platform.get('enable_id_white_list'):
        whitelist = {str(item).strip() for item in platform.get('id_whitelist', [])}
        # AstrBot matches private messages by complete UMO, never by sender ID.
        # Validate even administrators so legacy exemptions cannot mask errors.
        if any(':FriendMessage:' in umo and umo not in whitelist
               for umo in data['allowed_sessions']):
            raise RuntimeError('获准私聊缺少平台完整会话白名单；裸用户 ID 无法放行私聊')
    # Share strict validation without importing AstrBot or touching runtime state.
    module_path = PACKAGE / 'plugins/astrbot_plugin_task_workspace/access_config.py'
    spec = importlib.util.spec_from_file_location('release_access_config', module_path)
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    try:
        access = validator.validate_access_config((data.get('cid_policy') or {}).get('access', {}))
    except (ValueError, TypeError, AttributeError) as exc:
        raise RuntimeError('主机 access 配置无效：' + str(exc)) from exc
    if not access.get('super_admins') or not any(r['enabled'] for r in access.get('admissions', [])):
        raise RuntimeError('部署前须在主机显式配置超级管理员和准入；不自动转换旧管理员')
    return config, data


def backup_file(target, backup, entries):
    item = {'target': str(target), 'existed': target.exists()}
    if target.exists():
        name = f'files/{len(entries):04d}'
        dst = backup / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, dst)
        item.update(saved=name, mode=target.stat().st_mode & 0o777)
    entries.append(item)


def restore(backup):
    manifest = json.loads((backup / 'backup.json').read_text())
    for item in manifest['files']:
        target = Path(item['target'])
        if item['existed']:
            atomic_write(target, (backup / item['saved']).read_bytes(), item['mode'])
        else:
            target.unlink(missing_ok=True)
    db = Path(manifest['database'])
    for suffix in ('-wal', '-shm'):
        Path(str(db) + suffix).unlink(missing_ok=True)
    if manifest['database_existed']:
        atomic_write(db, (backup / 'task_workspace.db').read_bytes(), manifest.get('database_mode', 0o600))
    else:
        db.unlink(missing_ok=True)
    for item in manifest.get('additional_databases', []):
        target = Path(item['target'])
        for suffix in ('-wal', '-shm'):
            Path(str(target) + suffix).unlink(missing_ok=True)
        if item['existed']:
            atomic_write(target, (backup / item['saved']).read_bytes(), item['mode'])
        else:
            target.unlink(missing_ok=True)
    clear_bytecode([Path(item['target']) for item in manifest['files']])


def clear_bytecode(paths):
    for path in paths:
        if path.suffix == '.py':
            for cache in (path.parent / '__pycache__').glob(path.stem + '.*.pyc'):
                cache.unlink(missing_ok=True)


def apply(root, site):
    ensure_stopped()
    config, data = preflight(root, site)
    files = list(sources(root, site))
    # Check access before touching any installed file.
    for _, target, _ in files:
        ancestor = target.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        if not os.access(ancestor, os.W_OK):
            raise PermissionError(f'目录不可写：{ancestor}')
    backup = root / 'data/plugin_data/astrbot_plugin_task_workspace/deploy_backups' / time.strftime('%Y%m%d-%H%M%S')
    backup.mkdir(parents=True, mode=0o700, exist_ok=False)
    entries = []
    for _, target, _ in files:
        backup_file(target, backup, entries)
    backup_file(config, backup, entries)
    database = root / 'data/plugin_data/astrbot_plugin_task_workspace/task_workspace.db'
    existed = database.exists()
    if existed:
        with sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True) as original, sqlite3.connect(backup / 'task_workspace.db') as copied:
            original.backup(copied)
    manifest = {'files': entries, 'database': str(database), 'database_existed': existed,
                'database_mode': database.stat().st_mode & 0o777 if existed else 0o600}
    manifest['additional_databases'] = []
    for name in ('data_v4.db',):
        target = root / 'data' / name
        if target.is_symlink():
            raise RuntimeError('核心数据库为符号链接，需明确核对备份路径')
        item = {'target': str(target), 'existed': target.exists(), 'saved': name,
                'mode': target.stat().st_mode & 0o777 if target.exists() else 0o600}
        if target.exists():
            with sqlite3.connect(target.resolve().as_uri() + '?mode=ro', uri=True) as original, sqlite3.connect(backup / name) as copied:
                original.backup(copied)
        manifest['additional_databases'].append(item)
    atomic_write(backup / 'backup.json', (json.dumps(manifest, indent=2) + '\n').encode(), 0o600)
    try:
        for src, target, _ in files:
            atomic_write(target, src.read_bytes(), target.stat().st_mode & 0o777 if target.exists() else 0o644)
        data.update(require_native_guard=True)
        # Preserve permissions and mode defaults. Auxiliary grants are explicit
        # CID policy operations; deployment never broadens a live whitelist.
        atomic_write(config, ('\ufeff' + json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8'), config.stat().st_mode & 0o777)
        clear_bytecode([target for _, target, _ in files])
    except BaseException:
        restore(backup)
        raise
    release = json.loads((PACKAGE / 'release.json').read_text())
    print(f"{release['version']} 安装完成。schema {release['schema']} 迁移在下次启动时执行。回滚备份：{backup}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('check', 'apply', 'rollback'))
    parser.add_argument('--root', type=Path)
    parser.add_argument('--site-packages', type=Path)
    parser.add_argument('--backup', type=Path)
    args = parser.parse_args()
    if args.action != 'rollback' and (args.root is None or args.site_packages is None):
        parser.error('check/apply require explicit --root and --site-packages')
    if args.action == 'check':
        preflight(args.root.resolve(), args.site_packages.resolve())
        print('发布包和线上基线校验通过；未修改文件或服务。')
    elif args.action == 'apply':
        apply(args.root.resolve(), args.site_packages.resolve())
    else:
        ensure_stopped()
        if args.backup is None:
            parser.error('rollback requires --backup')
        restore(args.backup.resolve())
        print('代码、配置和工作区数据库已恢复；请启动 AstrBot。')


if __name__ == '__main__':
    main()
