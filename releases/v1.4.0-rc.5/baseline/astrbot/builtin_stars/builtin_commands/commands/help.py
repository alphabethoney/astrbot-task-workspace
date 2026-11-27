import aiohttp

from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, MessageEventResult
from astrbot.core.config.default import VERSION
from astrbot.core.dashboard_assets import get_dashboard_version
from astrbot.core.star import command_management


class HelpCommand:
    def __init__(self, context: star.Context) -> None:
        self.context = context

    async def _help_result(self, text):
        facade = getattr(self.context, '_task_workspace_service', None)
        runtime = getattr(facade, 'cid_runtime', None)
        if runtime and runtime.ready and facade.available:
            try:
                return await runtime.management.help_result(text, 'help')
            except Exception as error:
                from astrbot.api import logger
                logger.warning('Help image failed: %s', type(error).__name__)
        return MessageEventResult().message('帮助图片暂不可用，请稍后重试。').use_t2i(False)

    async def _query_astrbot_notice(self):
        try:
            async with aiohttp.ClientSession(trust_env=True) as session:
                async with session.get(
                    "https://astrbot.app/notice.json",
                    timeout=2,
                ) as resp:
                    return (await resp.json())["notice"]
        except BaseException:
            return ""

    async def _build_reserved_command_lines(self) -> list[str]:
        """
        使用实时指令配置生成内置指令清单，确保重命名/禁用后与实际生效状态保持一致。
        """
        try:
            commands = await command_management.list_commands()
        except BaseException:
            return []

        lines: list[str] = []

        def walk(items: list[dict], indent: int = 0) -> None:
            for item in items:
                if not item.get("reserved") or not item.get("enabled"):
                    continue
                # 仅展示顶级指令或指令组
                if item.get("type") == "sub_command":
                    continue
                if item.get("parent_signature"):
                    continue

                effective = (
                    item.get("effective_command")
                    or item.get("original_command")
                    or item.get("handler_name")
                )
                if not effective or effective in [
                    "set",
                    "unset",
                    "help",
                    "dashboard_update",
                ]:
                    continue

                description = item.get("description") or ""
                desc_text = f" - {description}" if description else ""
                indent_prefix = "  " * indent
                lines.append(f"{indent_prefix}/{effective}{desc_text}")

        walk(commands)
        return lines

    async def help(self, event: AstrMessageEvent, topic: str = "") -> None:
        """查看帮助"""
        facade = getattr(self.context, '_task_workspace_service', None)
        runtime = getattr(facade, 'cid_runtime', None)
        guidance = runtime.management.help_text if runtime and runtime.ready and facade.available else None
        if not event.is_private_chat():
            # Group help is always local and has its own cache scope. Neither
            # reserved command discovery nor private work topics can leak in.
            group_guidance = getattr(getattr(runtime, 'management', None), 'group_help_text', None)
            text = group_guidance(topic) if group_guidance else '群聊咨询帮助：/chat 进入咨询；/access me 查看权限。'
            if runtime and runtime.ready and facade.available:
                event.set_result(await runtime.management.help_result(text, 'group_help'))
            else:
                event.set_result(MessageEventResult().message(text).use_t2i(False))
            return
        if topic:
            text = guidance(topic.strip().lower()) if guidance else '会话帮助尚未就绪，请稍后使用 /help。'
            event.set_result(await self._help_result(text))
            return
        if runtime and runtime.ready:
            # Local help must not prepare a CID, query notices, or inspect remote assets.
            state = await runtime.entries.get(runtime.access.identity_type.event(event))
            if state["state"] == "standby":
                event.set_result(await self._help_result(guidance("help")))
                return
        notice = ""
        try:
            notice = await self._query_astrbot_notice()
        except BaseException:
            pass

        dashboard_version = await get_dashboard_version()
        command_lines = await self._build_reserved_command_lines()
        commands_section = (
            "\n".join(command_lines)
            if command_lines
            else "No enabled built-in commands."
        )

        msg_parts = [
            f"AstrBot v{VERSION}(WebUI: {dashboard_version})",
            commands_section,
        ]
        if guidance:
            msg_parts.append(guidance())
        if notice:
            msg_parts.append(notice)
        msg = "\n".join(msg_parts)

        event.set_result(await self._help_result(msg))
