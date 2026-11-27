"""Fixed-argv public Zhihu queries. Installation and authentication stay host-side."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path

from pydantic import Field
from pydantic.dataclasses import dataclass
from astrbot.core.agent.tool import FunctionTool

from .binding import get_binding
from .capabilities import validate_arguments
from .profiles import PolicyError


class ZhihuAdapter:
    def __init__(self, runtime):
        self.runtime = runtime
        self.config = runtime.settings.get("zhihu", {})
        self.binary = Path(self.config.get("binary_path") or "/nonexistent/cid-zhihu-cli")
        self.version = None
        self.compatible = False
        self.binary_hash = None

    def readiness(self):
        if not self.binary.is_absolute() or not self.binary.is_file() or self.binary.is_symlink() or not os.access(self.binary, os.X_OK):
            return False, "CLI 未安装"
        if self.binary_hash and hashlib.sha256(self.binary.read_bytes()).hexdigest() != self.binary_hash:
            return False, "CLI 文件已变化，需重新核验"
        if not self.compatible:
            return False, "CLI 版本尚未核验"
        if not self.config.get("public_credential_env") or not os.environ.get(self.config["public_credential_env"]):
            return False, "未配置"
        return True, "已配置，待真实验收"

    async def initialize(self):
        if not self.binary.is_absolute() or not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            return
        # Only a configured exact CLI version is accepted; no install or auth command here.
        try:
            if self.binary.is_symlink():
                return
            self.binary_hash = hashlib.sha256(self.binary.read_bytes()).hexdigest()
            output = await self._spawn([str(self.binary), "--version"], secret=False)
            self.version = output.strip()
            self.compatible = bool(self.config.get("expected_version") and self.version == self.config["expected_version"])
        except (OSError, RuntimeError, TimeoutError):
            self.compatible = False

    async def _spawn(self, argv, *, secret=True):
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        if secret:
            if not self.readiness()[0]:
                raise PolicyError("知乎 CLI 配置或版本已失效")
            env["ZHIHU_ACCESS_SECRET"] = os.environ.get(self.config.get("public_credential_env", ""), "")
        process = await asyncio.create_subprocess_exec(*argv, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                     start_new_session=True)
        try:
            async with asyncio.timeout(min(30, max(1, self.config.get("timeout_seconds", 20)))):
                chunks, size = [], 0
                while chunk := await process.stdout.read(4096):
                    size += len(chunk)
                    if size > 128000:
                        raise PolicyError("知乎返回超过大小限制")
                    chunks.append(chunk)
                await process.wait()
            if process.returncode:
                raise PolicyError("知乎 CLI 查询失败，请在主机检查配置")
            output = b"".join(chunks).decode("utf-8", errors="replace")
            credential = env.get("ZHIHU_ACCESS_SECRET")
            return output.replace(credential, "[redacted]") if credential else output
        finally:
            if process.returncode is None:
                import signal
                os.killpg(process.pid, signal.SIGKILL)
                await process.wait()

    async def query(self, event, arguments):
        frozen = get_binding(event)
        await self.runtime.capabilities.authorize(frozen, event, "zhihu_query", arguments)
        validate_arguments("zhihu_query", arguments)
        count = arguments.get("count", 10)
        operation = arguments["operation"]
        if operation == "hot":
            argv = [str(self.binary), "hot", "--limit", str(count)]
        else:
            argv = [str(self.binary), "search", "zhihu" if operation == "search_zhihu" else "global",
                    "--query", arguments["query"], "--count", str(count)]
        async def produce():
            from astrbot.core.cid_runtime import network_attempt, model_purpose
            async def invoke():
                # Raw CLI output stays tool data; no owner/account fields can be requested.
                return {"text": await self._spawn(argv)}
            with model_purpose("zhihu_query"):
                return await network_attempt(invoke, provider_id="zhihu_cli", model=self.version or "unknown",
                                             payload={"operation": operation, "query": arguments.get("query", ""), "count": count})
        result = await self.runtime.policy.cached(frozen, "zhihu_public", arguments, self.version, 60 if operation == "hot" else 120,
                                                  produce, time_sensitive=operation == "hot")
        await self.runtime.capabilities.authorize(frozen, event, "zhihu_query", arguments)
        return "[来源：知乎开放平台；执行位置：AstrBot 辅助查询服务]\n" + result["text"]


@dataclass
class ZhihuQueryTool(FunctionTool):
    name: str = "zhihu_query"
    description: str = "通过 AstrBot 辅助服务查询知乎公开搜索、全网搜索或热榜；不提供个人内容、上传、认证或任意命令。"
    parameters: dict = Field(default_factory=lambda: {
        "type": "object", "additionalProperties": False,
        "properties": {"operation": {"type": "string", "enum": ["search_zhihu", "search_global", "hot"]},
                       "query": {"type": "string", "maxLength": 2000},
                       "count": {"type": "integer", "minimum": 1, "maximum": 20}},
        "required": ["operation"],
    })

    async def call(self, context, **kwargs):
        from astrbot.core.cid_runtime import service
        return await service(context.context.context).zhihu.query(context.context.event, kwargs)
