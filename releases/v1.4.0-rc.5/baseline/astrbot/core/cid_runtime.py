"""Core contract for CID policy services; all state stays with its issuing runtime."""
from __future__ import annotations

from contextlib import contextmanager, asynccontextmanager
from contextvars import ContextVar
from collections import OrderedDict, deque
import time
import asyncio

CURRENT = ContextVar("astrbot_cid_request", default=None)
PURPOSE = ContextVar("astrbot_cid_model_purpose", default="chat")
DASHBOARD_ACTOR = ContextVar("astrbot_cid_dashboard_actor", default=None)
HISTORY_WRITE = ContextVar("astrbot_cid_history_write", default=False)
CONVERSATION_DELETE = ContextVar("astrbot_cid_conversation_delete", default=None)
CONVERSATION_CREATE = ContextVar("astrbot_cid_conversation_create", default=None)
MODEL_CALL = ContextVar("astrbot_cid_model_call", default=None)
AUXILIARY_CALL = ContextVar("astrbot_cid_auxiliary_call", default=None)
RUNTIME_VERSION = 1
_ACTIVE_RUNTIME = None


class ReplyWindowLimiter:
    """A rolling account budget shared by private and group destinations."""
    def __init__(self, limit=6, window=60, capacity=1024, clock=None, sleep=None):
        self.limit, self.window, self.capacity = limit, window, capacity
        self.clock, self.sleep = clock or time.monotonic, sleep or asyncio.sleep
        self.hits = {}

    def claim(self, key):
        now = self.clock()
        for old, times in list(self.hits.items()):
            while times and times[0] + self.window <= now:
                times.popleft()
            if not times:
                del self.hits[old]
        times = self.hits.get(key)
        if times is None:
            if len(self.hits) >= self.capacity:
                return False
            times = self.hits[key] = deque()
        if len(times) >= self.limit:
            return False
        times.append(now)
        return True

    async def wait(self, key):
        while not self.claim(key):
            times = self.hits.get(key)
            delay = times[0] + self.window - self.clock() if times else self.window
            await self.sleep(max(0.001, delay))


class MessageDeliveryLimiter:
    """Serialize physical messages per destination; failures also consume a slot."""
    def __init__(self, interval=3, capacity=1024, queue_limit=64, clock=None, sleep=None):
        self.interval, self.capacity, self.queue_limit = interval, capacity, queue_limit
        self.clock, self.sleep = clock or time.monotonic, sleep or asyncio.sleep
        self.states = {}

    async def run(self, key, operation):
        now = self.clock()
        for stale, state in list(self.states.items()):
            if not state['users'] and state['last'] + self.interval <= now:
                del self.states[stale]
        if key not in self.states:
            if len(self.states) >= self.capacity:
                raise RuntimeError('发送队列已满')
            self.states[key] = {'lock': asyncio.Lock(), 'last': float('-inf'), 'users': 0}
        state = self.states[key]
        if state['users'] >= self.queue_limit:
            raise RuntimeError('发送队列已满')
        state['users'] += 1
        try:
            async with state['lock']:
                delay = state['last'] + self.interval - self.clock()
                if delay > 0:
                    await self.sleep(delay)
                try:
                    return await operation()
                finally:
                    state['last'] = self.clock()
        finally:
            state['users'] -= 1


async def paced_qq_send(operation, *, is_group, session_id):
    current, snapshot = CURRENT.get(), DELIVERY.get()
    runtime = service(current[0]) if current else (_ACTIVE_RUNTIME() if _ACTIVE_RUNTIME else None)
    if runtime is None:
        return await operation()
    if current:
        event = current[1]
        identity = runtime.access.identity_type.event(event)
        destination = event.get_group_id() if is_group else event.get_sender_id()
    else:
        if not snapshot or not snapshot.get('identity'):
            return
        event = None
        identity = runtime.access.identity_type(**snapshot['identity'])
        destination = identity.group_id if is_group else identity.user_id
    if not destination or (session_id is not None and str(session_id) != str(destination)):
        return
    if not hasattr(runtime, 'message_delivery_limiter'):
        runtime.message_delivery_limiter = MessageDeliveryLimiter()
    if not hasattr(runtime, 'reply_deliveries'):
        runtime.reply_deliveries = ReplyWindowLimiter()
    key = (identity.platform, identity.bot, bool(is_group), str(destination))
    async def checked():
        await runtime.reply_deliveries.wait(identity.principal)
        # Waiting is reversible: exit/revocation must still win at actual send.
        if await final_send_allowed(event=event, session=identity.umo):
            return await operation()
    return await runtime.message_delivery_limiter.run(key, checked)


class ErrorNoticeGate:
    """Bounded per-entry cooldown; reserve before sending, including failures."""
    def __init__(self, cooldown=30, capacity=1024, clock=None):
        self.cooldown, self.capacity = cooldown, capacity
        self.sent = OrderedDict()
        self.clock = clock or time.monotonic

    def claim(self, key):
        now = self.clock()
        while self.sent and next(iter(self.sent.values())) + self.cooldown <= now:
            self.sent.popitem(last=False)
        if key in self.sent:
            return False
        if len(self.sent) >= self.capacity:
            # Preserve existing cooldowns under a burst of distinct identities.
            return False
        self.sent[key] = now
        return True


def claim_error_notice(runtime, *, event=None, snapshot=None):
    if event is not None:
        identity = runtime.access.identity_type.event(event)
        epoch = event.get_extra('_cid_delivery_epoch', 0)
    else:
        if not snapshot or not snapshot.get('identity'):
            return False
        identity = runtime.access.identity_type(**snapshot['identity'])
        epoch = snapshot.get('delivery_epoch', 0)
    if not hasattr(runtime, 'error_notices'):
        runtime.error_notices = ErrorNoticeGate()
    return runtime.error_notices.claim((identity.key, epoch))


async def send_error_notice(context, event, error, prefix=''):
    """An error response must never trigger another error response or retry."""
    event._has_send_oper = True
    if event.get_extra('_cid_error_notice_attempted', False):
        return False
    event.set_extra('_cid_error_notice_attempted', True)
    try:
        runtime = service(context)
        if not await runtime.entries.can_send(event):
            return False
        if not claim_error_notice(runtime, event=event):
            return False
        from astrbot.core.message.message_event_result import MessageChain
        await event.send(MessageChain().message(prefix + public_error_message(error)))
        return True
    except Exception as failure:
        from astrbot import logger
        logger.warning('Error notice delivery failed (%s); no retry', type(failure).__name__)
        return False


def public_error_message(error):
    """Return fixed public guidance; never echo exception arguments or payloads."""
    message = str(error)
    safe = {
        "未进入会话，请先进入咨询或工作窗口。使用 /chat 或 /session new consult；/access me 查看权限。",
        "该插件命令未接入应用权限审核",
        "会话已变化", "入口已变化，请明确重试进入", "会话不可用",
        "会话已归档，请先恢复", "ID 不存在、无权访问或前缀不唯一",
    }
    if message in safe:
        return message
    if any(word in message for word in ("准入", "权限", "授权", "所有者")):
        return "当前操作未获授权，请使用 /access me 查看权限。"
    if any(word in message for word in ("未配置", "未安装", "未就绪", "已禁用")):
        return "所需能力尚未就绪，请检查主机配置。"
    return "处理失败，请稍后重试；若持续失败，请联系管理员。"


def register_runtime(runtime):
    global _ACTIVE_RUNTIME
    import weakref
    _ACTIVE_RUNTIME = weakref.ref(runtime)
    install_private_log_filter()


def install_private_log_filter():
    """Private request logs carry only location, length and digest metadata."""
    import hashlib
    import logging
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_cid_private_filter", False):
        return
    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        current = CURRENT.get()
        if (current and getattr(current[0], "_cid_policy_required", False)) or (record.module == "event_bus" and record.funcName == "_print_event" and _ACTIVE_RUNTIME is not None):
            try:
                raw = record.getMessage().encode("utf-8", errors="replace")
            except Exception:
                raw = b""
            record.msg = "cid_log location=%s:%s length=%s hash=%s"
            record.args = (record.module, record.lineno, len(raw), hashlib.sha256(raw).hexdigest())
            record.exc_info = record.exc_text = record.stack_info = None
        return record
    factory._cid_private_filter = True
    logging.setLogRecordFactory(factory)


@contextmanager
def conversation_create(identity, mode):
    token = CONVERSATION_CREATE.set((identity, mode))
    try:
        yield
    finally:
        CONVERSATION_CREATE.reset(token)


@contextmanager
def conversation_delete(umo, cid):
    token = CONVERSATION_DELETE.set((umo, cid))
    try:
        yield
    finally:
        CONVERSATION_DELETE.reset(token)


@contextmanager
def conversation_write(umo, cid):
    token = HISTORY_WRITE.set((umo, cid))
    try:
        yield
    finally:
        HISTORY_WRITE.reset(token)


@contextmanager
def model_call_scope():
    from uuid import uuid4
    token = MODEL_CALL.set(uuid4().hex)
    try:
        yield
    finally:
        MODEL_CALL.reset(token)


@contextmanager
def auxiliary_call_scope(name, arguments):
    token = AUXILIARY_CALL.set((name, arguments))
    try:
        yield
    finally:
        AUXILIARY_CALL.reset(token)


async def authorize_provider(context, provider):
    if not getattr(context, "_cid_policy_required", False):
        return
    current = CURRENT.get()
    if not current or current[0] is not context:
        raise RuntimeError("模型调用缺少 CID 来源")
    from astrbot.core.workspace_runtime import binding
    await service(context).policy.validate(binding(current[1]), current[1], allow_completed=PURPOSE.get() == "memory")
    if type(provider).__module__ not in ("astrbot.core.provider.sources.openai_source", "astrbot.core.provider.sources.anthropic_source"):
        raise RuntimeError("该模型适配器尚未接入 CID 逐次用量账本")


def service(context):
    facade = getattr(context, "_task_workspace_service", None)
    runtime = getattr(facade, "cid_runtime", None)
    if not runtime or not runtime.ready or not facade.available:
        raise RuntimeError("CID 策略服务不可用，拒绝执行")
    return runtime


@contextmanager
def request_scope(context, event):
    token = CURRENT.set((context, event))
    try:
        yield
    finally:
        CURRENT.reset(token)


@contextmanager
def model_purpose(purpose):
    token = PURPOSE.set(purpose)
    try:
        yield
    finally:
        PURPOSE.reset(token)


async def network_attempt(factory, *, provider_id, model, payload, usage_format=None):
    current = CURRENT.get()
    if current is None:
        if _ACTIVE_RUNTIME is not None:
            raise RuntimeError("付费模型调用缺少 CID 来源，拒绝未绑定的后台分析")
        return await factory()
    context, event = current
    return await service(context).usage.network(event, factory, provider_id, model, payload, PURPOSE.get(), usage_format=usage_format)


async def memory_allowed(context, event, action):
    runtime = service(context)
    from astrbot.core.workspace_runtime import binding
    frozen = binding(event)
    if not frozen:
        return False
    return await runtime.policy.memory_allowed(frozen, action)


async def command_operation(context, event, action, arguments=None):
    runtime = service(context)
    profile = await runtime.management.current(event)
    from uuid import uuid4
    return await runtime.management.execute(event, {
        "action": action, "target_cid": profile.cid, "arguments": arguments or {},
        "expected_revision": profile.revision,
        "operation_id": event.get_extra("_cid_operation_id") or "op_" + uuid4().hex,
    })


def guarded_command(action):
    """Keep native command registrations; replace only their CID implementation."""
    def decorate(function):
        from functools import wraps
        @wraps(function)
        async def call(self, event, *args, **kwargs):
            runtime = service(self.context)
            if action == "new":
                profile = await runtime.management.current(event)
                from uuid import uuid4
                result = await runtime.management.execute(event, {
                    "action": "create", "target_cid": "", "arguments": {"title": profile.title, "mode": profile.mode},
                    "expected_revision": None,
                    "operation_id": event.get_extra("_cid_operation_id") or "op_" + uuid4().hex,
                })
            elif action == "set":
                result = await command_operation(self.context, event, action, {"key": args[0], "value": args[1]})
            elif action == "unset":
                result = await command_operation(self.context, event, action, {"key": args[0]})
            else:
                result = await command_operation(self.context, event, action)
            from astrbot.api.event import MessageEventResult
            event.set_result(MessageEventResult().message(str(result)))
        from typing import get_type_hints
        call.__annotations__ = get_type_hints(function)
        return call
    return decorate


def append_fragment(event, *, source, material_id, version, text, persistent=True):
    current = CURRENT.get()
    if current is None:
        raise RuntimeError("上下文片段缺少请求作用域")
    context, current_event = current
    if current_event is not event:
        raise RuntimeError("上下文片段不属于当前请求")
    fragment_type = service(context).assembler.fragment_type
    fragments = event.get_extra("_cid_fragments", []) or []
    fragments.append(fragment_type(material_id, str(version), source, text, persistent=persistent))
    event.set_extra("_cid_fragments", fragments)


def publish_capability(context, plugin, instance, *, version="unverified"):
    import weakref
    from uuid import uuid4
    providers = getattr(context, "_cid_auxiliary_providers", None)
    if providers is None:
        providers = {}
        context._cid_auxiliary_providers = providers
    providers[plugin] = weakref.ref(instance)
    versions = getattr(context, "_cid_auxiliary_versions", {})
    versions[plugin] = (version, uuid4().hex)
    context._cid_auxiliary_versions = versions


def revoke_capability(context, plugin, instance):
    providers = getattr(context, "_cid_auxiliary_providers", {})
    ref = providers.get(plugin)
    if ref and ref() is instance:
        providers.pop(plugin, None)
        getattr(context, "_cid_auxiliary_versions", {}).pop(plugin, None)


def auxiliary_render_guard(name, *, command=False):
    """The plugin owns rendering; its CID runtime owns authorization and bounds."""
    from functools import wraps
    from inspect import signature
    import asyncio

    def decorate(function):
        @wraps(function)
        async def wrapped(self, event, *args, **kwargs):
            from astrbot.core.workspace_runtime import binding
            runtime = service(self.context)
            bound = signature(function).bind(self, event, *args, **kwargs)
            arguments = {k: v for k, v in bound.arguments.items() if k not in ("self", "event")}
            if command:
                payload = event.message_str.strip().split(maxsplit=1)
                arguments = {"expression" if name == "plot_function" else "latex" if name == "render_latex_formula" else "question": payload[1] if len(payload) == 2 else ""}
            frozen = binding(event)
            async def authorize():
                if runtime.capabilities.contains(name):
                    await runtime.capabilities.authorize(frozen, event, name, arguments)
                else:
                    await runtime.capabilities.authorize_linux_render(frozen, event, name)
            await authorize()
            async with runtime.capabilities.render_slots:
                with model_purpose("render"), auxiliary_call_scope(name, arguments):
                    async with asyncio.timeout(35 if runtime.capabilities.contains(name) else None):
                        async for result in function(self, event, *args, **kwargs):
                            await authorize()
                            yield result
        from typing import get_type_hints
        wrapped.__annotations__ = get_type_hints(function)
        return wrapped
    return decorate


@asynccontextmanager
async def request_slot(context, event):
    from astrbot.core.workspace_runtime import binding
    frozen = binding(event)
    if frozen and frozen.get("request_id"):
        async with service(context).request_slot(event):
            yield
    else:
        if getattr(context, "_cid_policy_required", False):
            raise RuntimeError("模型请求缺少 CID 策略绑定")
        yield


DELIVERY = ContextVar("astrbot_cid_delivery", default=None)


@contextmanager
def delivery_scope(snapshot):
    token = DELIVERY.set(snapshot)
    try:
        yield
    finally:
        DELIVERY.reset(token)


async def final_send_allowed(event=None, session=None):
    runtime = _ACTIVE_RUNTIME() if _ACTIVE_RUNTIME else None
    current = CURRENT.get()
    if current and getattr(current[0], "_cid_policy_required", False):
        runtime = service(current[0])
    if runtime is None:
        return True
    if not runtime.ready:
        return False
    if event is not None:
        return await runtime.entries.can_send(event)
    if current and str(session) == current[1].unified_msg_origin:
        return await runtime.entries.can_send(current[1])
    frozen = DELIVERY.get()
    if not frozen or frozen.get("umo") != str(session):
        return False
    try:
        await runtime.policy.validate(frozen, allow_completed=True)
        state = await runtime.entries.get(runtime.access.identity_type(**frozen["identity"]))
        return state["state"] == "attached" and state["delivery_epoch"] == frozen["delivery_epoch"]
    except RuntimeError:
        return False
