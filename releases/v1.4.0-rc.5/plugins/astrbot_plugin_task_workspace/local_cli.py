"""Managed local CLI processes; prompt travels over stdin, never a shell string."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import signal
import time
from contextlib import asynccontextmanager

from .context_builder import build_snapshot
from .manager import WorkspaceError


class LocalCLI:
    def __init__(self, native):
        self.native = native
        self.jobs = {}
        self.processes = {}
        self.stopping = set()
        self.attempts = {}

    @asynccontextmanager
    async def _profile_lock(self, cid):
        runtime = getattr(self.native.manager, 'cid_runtime', None)
        if runtime:
            async with runtime.state_locks.setdefault(cid, asyncio.Lock()):
                yield
        else:
            yield

    def resolve(self, executor):
        cfg = self.native.manager.config
        if not cfg.linux_cli_enabled:
            raise WorkspaceError("本机 CLI 总开关已关闭")
        if executor not in ("codex", "opencode", "dsh"):
            raise WorkspaceError("Linux CLI 仅支持 codex、opencode、dsh")
        enabled, binary, args = cfg.cli_settings(executor)
        if not enabled:
            raise WorkspaceError(f"{executor} 已禁用，请配置 linux_{executor}_enabled")
        path = shutil.which(binary)
        if not path:
            raise WorkspaceError(f"{executor} 未安装或程序路径无效，请配置 linux_{executor}_binary")
        if executor == "dsh" and not args:
            raise WorkspaceError("dsh 需配置已验证的非交互 linux_dsh_args；需求通过 stdin 输入")
        return str(Path(path).resolve()), args

    async def submit(self, event, ws, executor, requirement):
        n, m = self.native, self.native.manager
        await m.authorize_action(event)
        if error := m.check_access(event):
            raise WorkspaceError(error)
        binary, configured_args = self.resolve(executor)
        if ws.environment != "linux_local" or not m._authorize_workspace(ws, event):
            raise WorkspaceError("本机执行归属不匹配")
        # Includes live memory/native checks, but does not require Windows SSH.
        from .binding import dual_runtime_ready
        if not dual_runtime_ready() or not m.memory_gate.detect().available:
            raise WorkspaceError("工作区核心或记忆隔离能力不可用")
        if not hasattr(m, 'cid_runtime') and await m.persona_conflict(ws.umo, ws.persona):
            raise WorkspaceError("当前入口存在冲突的人设覆盖，请先修正配置")
        cwd = Path(ws.cwd).resolve()
        if not cwd.is_dir():
            raise WorkspaceError("工作区本机目录不存在")
        conv = await m.cm.get_conversation(ws.umo, ws.conversation_id)
        if conv is None or str(getattr(conv, 'user_id', '') or '') not in ('', ws.umo):
            raise WorkspaceError("工作区对话归属不匹配")
        pending = await m.store.pending_unconsumed(ws.id)
        snapshot, _ = build_snapshot(conv=conv, title=ws.title,
            user_requirement=requirement, pending_amendments=[p.text for p in pending],
            max_chars=m.config.context_max_chars)
        if not snapshot['prompt'].strip():
            raise WorkspaceError("请先讨论需求或使用 /task run --executor <名称> <需求>")
        snapshot.update(executor=executor, environment=ws.environment,
                        permission='service-account', cwd=str(cwd), binary=binary,
                        timeout_s=m.config.default_timeout_s, configured_args=list(configured_args))
        from astrbot.core.workspace_runtime import execution_key
        async with self._profile_lock(ws.conversation_id):
            if hasattr(m, 'cid_runtime'):
                profile = await m.cid_runtime.repo.get(ws.conversation_id)
                frozen = await m.cid_runtime.policy.freeze(profile, event)
                if frozen['mode'] != 'linux_local' or frozen['cwd'] != str(cwd):
                    raise WorkspaceError('CID 执行环境与工作区不一致')
                snapshot['cid_binding'] = frozen
            rid = await n.ledger.reserve(ws, execution_key(event), m.config.linux_max_runs,
                                        executor=executor, snapshot=snapshot,
                                        pending_ids=[p.id for p in pending])
        try:
            if hasattr(m, 'cid_runtime'):
                self.attempts[rid] = await m.cid_runtime.usage.plan_execution(
                    snapshot['cid_binding'], rid, executor, snapshot['prompt'], 'local_cli')
            job = asyncio.create_task(self._run(rid, ws, snapshot, configured_args))
            self.jobs[rid] = job
        except BaseException:
            await n.ledger.finish(rid, 'failed', error='本机执行调度失败')
            raise
        return rid

    async def _kill(self, rid):
        process = self.processes.get(rid)
        if process is None:
            return
        # The process is a new session leader. Stop its whole registered group.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except asyncio.TimeoutError:
            # Detached descendants may retain pipes after the group is dead.
            # Close local pipe transports rather than hanging shutdown forever.
            process._transport.close()

    async def cancel(self, rid):
        self.stopping.add(rid)
        await self._kill(rid)

    async def _run(self, rid, ws, snapshot, configured_args):
        n, m = self.native, self.native.manager
        executor = snapshot['executor']
        # Every run owns private artifacts; no shared output filename.
        directory = m.results_dir / rid
        status, error, output = 'failed', '', ''
        collector = None
        started = time.monotonic()
        dispatched = False
        try:
            directory.mkdir(parents=True, mode=0o700, exist_ok=False)
            answer = directory / 'answer.txt'
            argv = [snapshot['binary']]
            if executor == 'codex':
                argv += ['exec', '--sandbox', 'danger-full-access', '-c', 'approval_policy="never"',
                         '--skip-git-repo-check', '--color', 'never', '--json',
                         '--output-last-message', str(answer), '-']
            elif executor == 'opencode':
                argv += ['run', '--format', 'json']
            else:
                argv += configured_args
            # Recheck administrative revocation immediately before launch.
            if self.resolve(executor) != (snapshot['binary'], snapshot['configured_args']):
                raise WorkspaceError('执行器配置已变化，请重新提交')
            current = await m.store.get_workspace(ws.id)
            if (not current or current.archived or current.cwd != ws.cwd
                    or current.environment != 'linux_local' or current.owner_user_id != ws.owner_user_id
                    or not m.config.enabled
                    or ('cid_binding' not in snapshot and not m.config.session_allowed(ws.umo))
                    or not m.memory_gate.detect().available):
                raise WorkspaceError('任务授权或窗口状态已变化，未启动 CLI')
            if rid in self.stopping:
                status = 'cancelled'
                return
            if 'cid_binding' in snapshot:
                await m.cid_runtime.policy.validate(snapshot['cid_binding'])
                attempt, logical = self.attempts[rid]
                await m.cid_runtime.usage.dispatch_execution(snapshot['cid_binding'], attempt, logical)
                dispatched = True
            env = os.environ.copy()
            # Child CLI is independent of this orchestrator session.
            for key in ('CODEX_THREAD_ID', 'CODEX_INTERNAL_ORIGINATOR_OVERRIDE'):
                env.pop(key, None)
            if executor == 'opencode':
                env['OPENCODE_PERMISSION'] = json.dumps({'*': 'allow'})
            launch = asyncio.create_task(asyncio.create_subprocess_exec(*argv, cwd=snapshot['cwd'], env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True))
            try:
                process = await asyncio.shield(launch)
            except asyncio.CancelledError:
                self.processes[rid] = await launch
                raise
            self.processes[rid] = process
            if rid in self.stopping:
                await self._kill(rid)

            async def collect():
                nonlocal output
                async def feed():
                    try:
                        process.stdin.write(snapshot['prompt'].encode())
                        await process.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        process.stdin.close()
                writer = asyncio.create_task(feed())
                line_buffer = ''
                answer_text = ''
                try:
                    while chunk := await process.stdout.read(8192):
                        text = chunk.decode('utf-8', 'replace')
                        output = (output + text)[-64000:]
                        if executor == 'opencode':
                            line_buffer = (line_buffer + text)[-128000:]
                            while '\n' in line_buffer:
                                line, line_buffer = line_buffer.split('\n', 1)
                                try:
                                    record = json.loads(line)
                                    if record.get('type') == 'text':
                                        part = record.get('part', {}).get('text', '')
                                        if part:
                                            answer_text = (answer_text + str(part) + '\n')[-64000:]
                                except (ValueError, AttributeError):
                                    pass
                    if executor == 'opencode' and answer_text:
                        answer.write_text(answer_text, encoding='utf-8')
                    await writer
                    return await process.wait()
                finally:
                    writer.cancel()
                    await asyncio.gather(writer, return_exceptions=True)
            try:
                collector = asyncio.create_task(collect())
                code = await asyncio.wait_for(asyncio.shield(collector), timeout=snapshot['timeout_s'])
                status = 'cancelled' if rid in self.stopping else 'succeeded' if code == 0 else 'failed'
                if code != 0 and status != 'cancelled':
                    error = f'{executor} 退出码 {code}'
            except asyncio.TimeoutError:
                status, error = 'timed_out', 'CLI 执行超时，已停止进程组'
            finally:
                await self._kill(rid)
            if answer.exists():
                with answer.open('r', encoding='utf-8', errors='replace') as stream:
                    output = stream.read(64000)
        except asyncio.CancelledError:
            status, error = 'interrupted', '服务停止，CLI 未重放'
            await self._kill(rid)
        except Exception as exc:
            error = f'{type(exc).__name__}: {exc}'
        finally:
            if collector is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(collector), timeout=2)
                except Exception:
                    collector.cancel()
                    await asyncio.gather(collector, return_exceptions=True)
            self.processes.pop(rid, None)
            if rid in self.stopping and status not in ('interrupted', 'timed_out'):
                status = 'cancelled'
            await n.ledger.finish(rid, status, output, error)
            if rid in self.attempts:
                attempt, logical = self.attempts.pop(rid)
                # CLI output does not report every internal network request.
                usage_status = ('completed' if status == 'succeeded' else 'unknown') if dispatched else 'interrupted'
                await m.cid_runtime.usage.finish(attempt, logical, usage_status, {}, started)
                await m.cid_runtime.repo.query(
                    "UPDATE request_bindings SET status=? WHERE request_id=? AND status!='cancelled'",
                    ('completed', snapshot['cid_binding']['request_id']))
            self.stopping.discard(rid)
            self.jobs.pop(rid, None)
            if status != 'interrupted':
                try:
                    await m.notifier.enqueue(rid, 'cli_done', ws.umo,
                        f'[Linux · {ws.title} · {rid[:14]}] {executor}: {status}。/task result {rid[:14]} 查看结果。')
                except Exception:
                    from astrbot.api import logger
                    logger.warning('[task-workspace] CLI 完成通知入队失败')

    async def close(self):
        jobs = list(self.jobs.items())
        tasks = [task for _, task in jobs]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for rid, _ in jobs:
            await self.native.ledger.query(
                "UPDATE native_executions SET status='interrupted',error='服务停止，未重放',runner_done=1,ended_ts=? WHERE id=? AND status IN ('running','background','cancel_requested')",
                (__import__('time').time(), rid))
            if rid in self.attempts:
                attempt, logical = self.attempts.pop(rid)
                await self.native.manager.cid_runtime.usage.finish(
                    attempt, logical, 'interrupted', {}, time.monotonic())
        self.jobs.clear()
