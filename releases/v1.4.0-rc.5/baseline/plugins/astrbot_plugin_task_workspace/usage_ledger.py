"""Durable, nullable provider usage. Only hashes and numeric metadata are stored."""
from __future__ import annotations

import time
import uuid

from .binding import get_binding
from .profiles import canonical, digest


def field(value, key):
    if isinstance(value, dict):
        return value.get(key)
    if value is None:
        return None
    fields = getattr(value, "model_fields_set", None)
    if fields is not None and key not in fields:
        return None
    return getattr(value, key, None)


def extract_usage(raw, usage_format=None):
    usage = field(raw, "usage")
    if usage is None:
        usage = field(field(raw, "message"), "usage")
    if usage is None:
        return {}
    prompt = field(usage, "prompt_tokens")
    if prompt is not None:
        cached = field(field(usage, "prompt_tokens_details"), "cached_tokens")
        if cached is None:
            cached = field(usage, "prompt_cache_hit_tokens")
        return dict(input_tokens=prompt, cached_tokens=cached,
                    output_tokens=field(usage, "completion_tokens"), cache_creation_tokens=None)
    uncached = field(usage, "input_tokens")
    cached = field(usage, "cache_read_input_tokens")
    creation = field(usage, "cache_creation_input_tokens")
    anthropic = usage_format == "anthropic" or cached is not None or creation is not None or field(raw, "type") in ("message", "message_start", "message_delta")
    if not anthropic:
        return dict(input_tokens=uncached, cached_tokens=field(field(usage, "input_tokens_details"), "cached_tokens"),
                    output_tokens=field(usage, "output_tokens"), cache_creation_tokens=None)
    # Anthropic input_tokens excludes cache reads/writes; keep incomplete totals unknown.
    total = uncached + cached + creation if all(v is not None for v in (uncached, cached, creation)) else None
    return dict(input_tokens=total, cached_tokens=cached, output_tokens=field(usage, "output_tokens"),
                cache_creation_tokens=creation)


def estimate_cost(usage, price):
    import math
    required = ("input_tokens", "cached_tokens", "output_tokens")
    if not price or any(usage.get(k) is None for k in required):
        return None
    creation = usage.get("cache_creation_tokens") or 0
    other = usage["input_tokens"] - usage["cached_tokens"] - creation
    components = ((other, "input_per_million"), (usage["cached_tokens"], "cached_input_per_million"),
                  (usage["output_tokens"], "output_per_million"), (creation, "cache_creation_per_million"))
    cost = 0.0
    for tokens, key in components:
        if type(tokens) is not int or tokens < 0:
            return None
        if not tokens:
            continue
        rate = price.get(key)
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0:
            return None
        cost += tokens * rate / 1_000_000
    return cost


class UsageLedger:
    def __init__(self, runtime):
        self.runtime, self.repo = runtime, runtime.repo

    async def plan_execution(self, snapshot, execution_id, executor, payload, purpose):
        """Record an external CLI boundary; internal retries/usage remain unknown."""
        await self.runtime.policy.validate(snapshot)
        logical, attempt = 'model_' + uuid.uuid4().hex, 'attempt_' + uuid.uuid4().hex
        await self.repo.query("INSERT INTO model_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            logical, snapshot['request_id'], snapshot['cid'], execution_id,
            purpose + '/' + executor, 'unknown', purpose,
            'unknown', snapshot['policy_revision'], digest(payload), len(canonical(payload)),
            '', 0, 'planned', time.time()))
        await self.repo.query(
            "INSERT INTO model_attempts(attempt_id,model_request_id,status,created_ts) VALUES(?,?,'planned',?)",
            (attempt, logical, time.time()))
        return attempt, logical

    async def dispatch_execution(self, snapshot, attempt, logical):
        await self.runtime.policy.validate(snapshot)
        from .access import Identity
        def dispatch(conn):
            self.runtime.access.enforce(conn, Identity(**snapshot["identity"]), stage="execution", mode=snapshot["mode"])
            conn.execute("UPDATE model_attempts SET status='dispatching',sent=1 WHERE attempt_id=?", (attempt,))
        await self.repo.transaction(dispatch)
        await self.repo.query("UPDATE model_requests SET status='dispatching' WHERE id=?", (logical,))
        await self.runtime.policy.validate(snapshot)

    async def finish_execution(self, execution_id, status):
        rows = await self.repo.query(
            "SELECT a.attempt_id,a.model_request_id,a.sent,a.created_ts FROM model_attempts a "
            "JOIN model_requests r ON r.id=a.model_request_id WHERE r.execution_id=? "
            "AND r.purpose='remote_cli' AND a.status IN ('planned','dispatching','unknown')", (execution_id,))
        for row in rows:
            outcome = ('completed' if status == 'succeeded' else 'unknown') if row['sent'] else 'interrupted'
            await self.finish(row['attempt_id'], row['model_request_id'], outcome, {},
                              time.monotonic() - max(0, time.time()-row['created_ts']))
    async def plan(self, event, provider_id, model, payload, purpose):
        snapshot = get_binding(event)
        await self.runtime.policy.validate(snapshot, event, allow_completed=purpose == "memory")
        if purpose == "memory" and not await self.runtime.policy.memory_allowed(snapshot, "write"):
            raise RuntimeError("长期记忆写入权限已撤销")
        logical = event.get_extra("_cid_model_request")
        from astrbot.core.cid_runtime import MODEL_CALL
        call_id = MODEL_CALL.get() or uuid.uuid4().hex
        signature = digest([call_id, provider_id, model, payload, purpose])
        if not logical or logical[0] != signature:
            request_id = "model_" + uuid.uuid4().hex
            await self.repo.query("INSERT INTO model_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                request_id, snapshot["request_id"], snapshot["cid"], event.get_extra("_task_workspace_native_id") or "",
                provider_id, model or "unknown", purpose,
                str(self.runtime.settings.get("price_version", "unknown")), snapshot["policy_revision"],
                digest(payload), len(canonical(payload)), event.get_extra("_cid_prefix_hash") or "",
                event.get_extra("_cid_context_epoch") or 0, "planned", time.time(),
            ))
            event.set_extra("_cid_model_request", (signature, request_id))
        else:
            request_id = logical[1]
        attempt = "attempt_" + uuid.uuid4().hex
        await self.repo.query("INSERT INTO model_attempts(attempt_id,model_request_id,status,created_ts) VALUES(?,?,'planned',?)", (attempt, request_id, time.time()))
        return attempt, request_id

    async def dispatch(self, event, attempt, logical, purpose="chat"):
        snapshot = get_binding(event)
        tool = {"web_search": "deepseek_web_search", "zhihu_query": "zhihu_query"}.get(purpose)
        if purpose == "render":
            from astrbot.core.cid_runtime import AUXILIARY_CALL
            tool = AUXILIARY_CALL.get()[0] if AUXILIARY_CALL.get() else None
        await self.runtime.policy.validate(snapshot, event, tool=tool, allow_completed=purpose == "memory")
        if purpose == "memory" and not await self.runtime.policy.memory_allowed(snapshot, "write"):
            raise RuntimeError("长期记忆写入权限已撤销")
        if tool and (not self.runtime.capabilities.readiness(tool)[0] or not self.runtime.capabilities.generation_matches(snapshot, tool) or not self.runtime.capabilities.visible(event, tool)):
            raise RuntimeError("辅助服务已停用")
        from .access import Identity
        def dispatch(conn):
            self.runtime.access.enforce(conn, Identity(**snapshot["identity"]), stage="model", mode=snapshot["mode"])
            conn.execute("UPDATE model_attempts SET status='dispatching',sent=1 WHERE attempt_id=?", (attempt,))
        await self.repo.transaction(dispatch)
        await self.repo.query("UPDATE model_requests SET status='dispatching' WHERE id=?", (logical,))
        await self.runtime.policy.validate(snapshot, event, tool=tool, allow_completed=purpose == "memory")
        if purpose == "memory" and not await self.runtime.policy.memory_allowed(snapshot, "write"):
            raise RuntimeError("长期记忆写入权限已撤销")
        if tool and (not self.runtime.capabilities.readiness(tool)[0] or not self.runtime.capabilities.generation_matches(snapshot, tool) or not self.runtime.capabilities.visible(event, tool)):
            raise RuntimeError("辅助服务已停用")

    async def finish(self, attempt, logical, status, usage, start, first=None, error=""):
        await self.repo.query(
            "UPDATE model_attempts SET status=?,input_tokens=?,cached_tokens=?,output_tokens=?,cache_creation_tokens=?,first_token_ms=?,latency_ms=?,error_type=? WHERE attempt_id=?",
            (status, usage.get("input_tokens"), usage.get("cached_tokens"), usage.get("output_tokens"),
             usage.get("cache_creation_tokens"), first, (time.monotonic()-start)*1000, error, attempt),
        )
        await self.repo.query("UPDATE model_requests SET status=? WHERE id=?", (status, logical))
        request = (await self.repo.query("SELECT provider_id,model FROM model_requests WHERE id=?", (logical,)))[0]
        price = self.runtime.settings.get("prices", {}).get(request["provider_id"] + "/" + request["model"], {})
        cost = estimate_cost(usage, price) if status == "completed" else None
        await self.repo.query("UPDATE model_attempts SET cost=?,cost_kind=? WHERE attempt_id=?",
                              (cost, "priced_estimate" if cost is not None else "unknown", attempt))

    async def summary(self, profile):
        """Never coalesce missing usage or incomplete cost to zero."""
        rows = await self.repo.query("SELECT a.* FROM model_attempts a JOIN model_requests r ON r.id=a.model_request_id WHERE r.cid=?", (profile.cid,))
        result = {"attempts": len(rows), "unknown_attempts": sum(r["status"] == "unknown" for r in rows)}
        for name in ("input_tokens", "cached_tokens", "output_tokens", "cost"):
            known = [r[name] for r in rows if r[name] is not None]
            result[name] = sum(known) if rows and len(known) == len(rows) else None
            result[name + "_known_subtotal"] = sum(known) if known else None
        return result

    async def network(self, event, factory, provider_id, model, payload, purpose, *, usage_format=None):
        attempt, logical = await self.plan(event, provider_id, model, payload, purpose)
        started = time.monotonic()
        try:
            await self.dispatch(event, attempt, logical, purpose)
        except BaseException:
            await self.repo.query("UPDATE model_attempts SET sent=0 WHERE attempt_id=?", (attempt,))
            await self.finish(attempt, logical, "interrupted", {}, started)
            raise
        try:
            result = await factory()
        except BaseException as error:
            # A connection timeout is not evidence that no billable work occurred.
            await self.finish(attempt, logical, "unknown", {}, started, error=type(error).__name__)
            raise
        if hasattr(result, "__aiter__"):
            return TrackedStream(result, self, attempt, logical, started, usage_format=usage_format)
        await self.finish(attempt, logical, "completed", extract_usage(result, usage_format), started)
        return result


class TrackedStream:
    def __init__(self, source, ledger, attempt, logical, started, *, usage_format=None):
        self.source, self.ledger = source, ledger
        self.attempt, self.logical, self.started = attempt, logical, started
        self.usage, self.first, self.finished = {}, None, False
        self.usage_format = usage_format

    def __getattr__(self, name):
        return getattr(self.source, name)

    async def __aiter__(self):
        try:
            async for item in self.source:
                if self.first is None:
                    self.first = (time.monotonic()-self.started)*1000
                # Delta usage must not erase known initial values with absent fields.
                self.usage.update({k: v for k, v in extract_usage(item, self.usage_format).items() if v is not None})
                yield item
        except BaseException as error:
            await self._finish("unknown", type(error).__name__)
            raise
        else:
            await self._finish("completed")
        finally:
            if not self.finished:
                await self._finish("unknown", "StreamInterrupted")

    async def _finish(self, status, error=""):
        if not self.finished:
            self.finished = True
            await self.ledger.finish(self.attempt, self.logical, status, self.usage, self.started, self.first, error)

    async def close(self):
        await self._finish("unknown", "StreamClosed")
        close = getattr(self.source, "close", None)
        close = close or getattr(self.source, "aclose", None)
        if close:
            import inspect
            result = close()
            if inspect.isawaitable(result):
                await result
