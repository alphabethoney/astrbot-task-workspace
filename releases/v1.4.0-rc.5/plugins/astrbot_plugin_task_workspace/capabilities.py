"""Reviewed auxiliary capabilities, live readiness and argument validation."""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import math
import re
from dataclasses import dataclass

from .profiles import PolicyError
from .window_policy import LINUX_TOOLS


RENDER_TOOLS = frozenset({"render_latex_formula", "render_math_solution_card", "plot_function"})
QUERY_TOOLS = frozenset({"deepseek_web_search", "zhihu_query"})
AUXILIARY_TOOLS = RENDER_TOOLS | QUERY_TOOLS
# Keep the v1.2.0 Linux whitelist. These extra plotting tools remain confined
# to Linux; they are not reviewed capabilities for consult or Windows.
LINUX_AUXILIARY_TOOLS = AUXILIARY_TOOLS | frozenset({
    'plot_multiple', 'plot_implicit', 'plot_polar', 'plot_parametric',
    'plot_3d_function', 'plot_3d_multiple', 'plot_3d_spherical', 'plot_implicit_3d',
    'plot_3d_parametric', 'plot_vector_3d', 'plot_vector_field_2d',
})
_PROVIDERS_ATTR = "_cid_auxiliary_providers"






@dataclass(frozen=True)
class Capability:
    name: str
    plugin: str
    version: str
    environment: str
    purpose: str
    data_scope: str
    side_effect: str


CATALOG = {
    **{name: Capability(name, "astrbot_plugin_math_render", "0.5.1+cid1", "astrbot_auxiliary",
                       "数学图像展示", "request_material", "temporary_image") for name in RENDER_TOOLS},
    "deepseek_web_search": Capability("deepseek_web_search", "astrbot_plugin_deepseek_search", "1.1.0+cid1",
                                      "astrbot_auxiliary", "联网搜索", "public_web", "paid_network_request"),
    "zhihu_query": Capability("zhihu_query", "cid_zhihu_adapter", "1", "astrbot_auxiliary",
                               "知乎公开搜索与热榜", "public_content", "quota_network_request"),
}
CATALOG["render_math_solution_card"] = Capability(
    "render_math_solution_card", "astrbot_plugin_math_render", "0.5.1+cid1", "astrbot_auxiliary",
    "长文、Markdown 与数学图卡渲染；长文使用 layout_mode=free 和 markdown_content，正文至多 30000 字符、全部字段合计至多 32000 字符，禁止外部资源与 HTML",
    "request_material", "temporary_image")


class CapabilityCatalog:
    @staticmethod
    def contains(name):
        return name in CATALOG

    def __init__(self, runtime):
        self.runtime = runtime
        self.verified = {}  # Real business validation is explicitly recorded, never inferred.
        self.render_slots = asyncio.Semaphore(2)

    def provider(self, name):
        spec = CATALOG[name]
        ref = getattr(self.runtime.context, _PROVIDERS_ATTR, {}).get(spec.plugin)
        return ref() if ref else None

    def snapshot(self):
        versions = getattr(self.runtime.context, "_cid_auxiliary_versions", {})
        return {name: {"plugin": spec.plugin, "version": spec.version,
                       "generation": versions.get(spec.plugin, (None, None))[1]}
                for name, spec in CATALOG.items()}

    def generation_matches(self, snapshot, name):
        frozen = snapshot.get("capabilities_snapshot")
        return frozen is None or frozen.get(name) == self.snapshot().get(name)

    def visible(self, event, name):
        tool = self.runtime.context.get_llm_tool_manager().get_func(name)
        if not tool or not getattr(tool, "active", True):
            return False
        module = getattr(tool, "handler_module_path", None)
        if module:
            from astrbot.core.star.star import star_map
            plugin = star_map.get(module)
            if plugin is None or not plugin.activated:
                return False
            if not plugin.reserved:
                selection = getattr(event, "plugins_name", None)
                if selection is not None and plugin.name not in selection:
                    return False
                config = self.runtime.context.get_config(umo=event.unified_msg_origin).get("plugin_set", ["*"])
                if isinstance(config, list) and "*" not in config and plugin.name not in config:
                    return False
        return True

    def readiness(self, name):
        spec = CATALOG.get(name)
        if spec is None:
            return False, "能力尚未审核"
        if name == "zhihu_query":
            ready, reason = self.runtime.zhihu.readiness()
            tool = self.runtime.context.get_llm_tool_manager().get_func(name)
            return (False, "工具未注册或已禁用") if ready and (not tool or not tool.active) else (ready, reason)
        instance = self.provider(name)
        if instance is None or getattr(instance, "_cid_terminated", False):
            return False, "插件未加载或未接入 CID 适配"
        version = getattr(self.runtime.context, "_cid_auxiliary_versions", {}).get(spec.plugin, (None, None))[0]
        if version != spec.version:
            return False, "插件适配版本尚未核验"
        if name == "deepseek_web_search":
            if not instance.config.get("api_key"):
                return False, "未配置"
            if (instance.config.get("model") or "deepseek-v4-pro").strip() != "deepseek-v4-pro":
                return False, "搜索模型不支持联网搜索"
        tool = self.runtime.context.get_llm_tool_manager().get_func(name)
        if tool is None or not getattr(tool, "active", True):
            return False, "工具未注册或已禁用"
        if name == "deepseek_web_search":
            return True, "已配置，待真实验收" if name not in self.verified else "已验证"
        for dependency in (("matplotlib", "sympy") if name == "plot_function" else ("playwright", "jinja2", "PIL")):
            if importlib.util.find_spec(dependency) is None:
                return False, "渲染依赖缺失"
        if name != "plot_function" and not getattr(instance, "_cid_render_ready", False):
            return False, "渲染器未就绪"
        return True, "待真实验收" if name not in self.verified else "已验证"

    async def effective(self, snapshot, event):
        profile = await self.runtime.policy.validate(snapshot, event)
        result = []
        # Authorization is deliberately separate from readiness. Persona tool selection
        # is applied by the core builder and intersected again by the assembler.
        for name in set(snapshot["allowed_tools"]) & set(profile.tool_policy["allowed_tools"]):
            if name in CATALOG and not self.generation_matches(snapshot, name):
                continue
            if name in CATALOG and not self.visible(event, name):
                continue
            persona_tools = (snapshot.get("persona_snapshot") or {}).get("tools")
            if persona_tools is not None and name not in persona_tools:
                continue
            if name in CATALOG and self.readiness(name)[0]:
                result.append(name)
            elif name not in CATALOG and profile.mode == "linux_local":
                from .window_policy import LINUX_TOOLS
                if name in LINUX_TOOLS:
                    result.append(name)
                elif name in available_auxiliary(self.runtime.context, self.runtime.manager.config, event):
                    result.append(name)
        return sorted(result)

    async def authorize(self, snapshot, event, name, arguments):
        if name not in CATALOG:
            raise PolicyError("该辅助能力尚未审核")
        await self.runtime.policy.validate(snapshot, event, tool=name)
        if not self.generation_matches(snapshot, name):
            raise PolicyError("辅助插件已重载，请重新发送请求")
        if not self.visible(event, name):
            raise PolicyError("辅助插件未在当前入口启用")
        if not self.readiness(name)[0]:
            raise PolicyError(f"能力不可用：{self.readiness(name)[1]}")
        validate_arguments(name, arguments)

    async def authorize_linux_render(self, snapshot, event, name):
        """Keep v1.2.0 plotting grants without exporting them to other modes."""
        profile = await self.runtime.policy.validate(snapshot, event, tool=name)
        if profile.mode != 'linux_local' or name not in LINUX_AUXILIARY_TOOLS - AUXILIARY_TOOLS:
            raise PolicyError('该绘图接口仅支持原 Linux 白名单')
        if name not in available_auxiliary(self.runtime.context, self.runtime.manager.config, event):
            raise PolicyError('Linux 绘图工具未授权或已停用')
        if not self.generation_matches(snapshot, 'render_latex_formula'):
            raise PolicyError('渲染插件已重载，请重新发送请求')

    async def overview(self, profile):
        lines = []
        for name, label in (("deepseek_web_search", "联网搜索"), ("render_latex_formula", "公式图卡"),
                            ("plot_function", "函数绘图"), ("zhihu_query", "知乎")):
            ready, reason = self.readiness(name)
            state = "被当前窗口策略限制" if ready and name not in profile.tool_policy["allowed_tools"] else reason
            if ready and name in profile.tool_policy["allowed_tools"] and profile.persona_id:
                persona = self.runtime.context.persona_manager.get_persona_v3_by_id(profile.persona_id)
                if persona and persona.get("tools") is not None and name not in persona["tools"]:
                    state = "被当前人设策略限制"
            lines.append(f"{label}：{state}")
        return "\n".join(lines)


def validate_expression(text):
    if not isinstance(text, str) or len(text) > 256:
        raise PolicyError("表达式长度超过限制")
    try:
        tree = ast.parse(text.replace("^", "**"), mode="eval")
    except (ValueError, SyntaxError):
        raise PolicyError("表达式格式无效") from None
    nodes = list(ast.walk(tree))
    if len(nodes) > 64:
        raise PolicyError("表达式复杂度超过限制")
    names = {"x", "pi", "E", "sin", "cos", "tan", "exp", "log", "sqrt", "Abs", "abs"}
    for node in nodes:
        if not isinstance(node, (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Call, ast.Name, ast.Load,
                                 ast.Constant, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.USub, ast.UAdd)):
            raise PolicyError("表达式包含未授权语法")
        if isinstance(node, ast.Constant) and (type(node.value) not in (int, float) or abs(node.value) > 10000 or not math.isfinite(node.value)):
            raise PolicyError("表达式常量超出范围")
        if isinstance(node, ast.Name) and node.id not in names:
            raise PolicyError("表达式包含未授权名称")
        if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name) or node.func.id not in names - {"x", "pi", "E"} or len(node.args) != 1 or node.keywords):
            raise PolicyError("函数调用不受支持")
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            exponent = node.right.operand if isinstance(node.right, ast.UnaryOp) else node.right
            if not isinstance(exponent, ast.Constant) or type(exponent.value) not in (int, float) or abs(exponent.value) > 8:
                raise PolicyError("幂指数必须为绝对值不超过 8 的常量")
    return text


def validate_arguments(name, arguments):
    allowed = argument_keys(name)
    if not isinstance(arguments, dict) or set(arguments) - allowed:
        raise PolicyError("工具包含未知参数或尚未审核的扩展功能")
    _validate_values(name, arguments)


def argument_keys(name):
    schemas = {
        "deepseek_web_search": {"query"},
        "zhihu_query": {"operation", "query", "count"},
        "plot_function": {"expression", "x_range", "title", "xlabel", "ylabel"},
        "render_latex_formula": {"latex", "title", "note", "style_hint", "accent_color"},
        "render_math_solution_card": {"question", "answer", "key_formula", "title", "style_hint", "accent_color", "layout_mode", "markdown_content"},
    }
    if name not in schemas:
        raise PolicyError("该辅助能力尚未审核")
    return schemas[name]


def _validate_values(name, arguments):
    if name == "render_math_solution_card" and sum(len(v) for v in arguments.values() if isinstance(v, str)) > 32000:
        raise PolicyError("渲染材料总长度超过限制")
    if name == "zhihu_query":
        if arguments.get("operation") not in ("search_zhihu", "search_global", "hot"):
            raise PolicyError("知乎操作未授权")
        count = arguments.get("count", 10)
        if type(count) is not int or not 1 <= count <= 20:
            raise PolicyError("数量必须为 1 至 20")
    for key, value in arguments.items():
        if key == "count":
            continue
        limit = 30000 if name == "render_math_solution_card" and key in {"markdown_content", "question", "answer"} else 2000
        if not isinstance(value, str) or len(value) > limit:
            raise PolicyError("参数类型或长度无效")
        if name in RENDER_TOOLS and re.search(r"(?:file|data|javascript):|<\s*/?\s*[a-z][^>]*>|<!--|<!|!\s*\[|\\(?:href|url|include|input|write|require|html|css|style)\b", value, re.I):
            raise PolicyError("渲染材料禁止外部资源、HTML 和文件指令")
    if name == "plot_function":
        validate_expression(arguments.get("expression", ""))
        if arguments.get("x_range"):
            try:
                bounds = [float(v) for v in arguments["x_range"].split(",")]
            except ValueError:
                raise PolicyError("坐标范围无效") from None
            if len(bounds) != 2 or not all(math.isfinite(v) and abs(v) <= 10000 for v in bounds) or bounds[0] >= bounds[1]:
                raise PolicyError("坐标范围超出限制")
    if name in QUERY_TOOLS and arguments.get("operation") != "hot" and not arguments.get("query", "").strip():
        raise PolicyError("查询不能为空")


def available_auxiliary(context, config, event=None):
    selected = set(config.linux_auxiliary_tools) & LINUX_AUXILIARY_TOOLS
    if not selected:
        return {}
    manager = context.get_llm_tool_manager()
    tool_set = manager.get_full_tool_set()
    result = {}
    from astrbot.core.star.star import star_map
    plugins = getattr(event, 'plugins_name', None)
    current = context.get_config(umo=event.unified_msg_origin) if event is not None else {}
    configured = current.get('plugin_set', ['*'])
    for name in sorted(selected):
        # Preserve AstrBot's per-tool permission wrapper; never expose raw callbacks.
        tool = tool_set.get_tool(name)
        if tool is not None and getattr(tool, 'active', True):
            module = getattr(tool, 'handler_module_path', None)
            plugin = star_map.get(module)
            if module and plugin is None:
                continue
            if plugin is not None:
                if not plugin.activated:
                    continue
                if not plugin.reserved:
                    if plugins is not None and plugin.name not in plugins:
                        continue
                    if isinstance(configured, list) and '*' not in configured and plugin.name not in configured:
                        continue
            result[name] = tool
    return result


def allowed_tools(context, config, environment, event=None):
    if environment != 'linux_local':
        return frozenset()
    return LINUX_TOOLS | available_auxiliary(context, config, event).keys()


def prepare_tools(context, config, binding, req, event=None):
    from astrbot.core.agent.tool import ToolSet
    from .context_builder import strip_managed_chat_tools
    allowed = set(binding.get('allowed_tools', ())) & allowed_tools(context, config, binding['environment'], event)
    if req.func_tool is None:
        req.func_tool = ToolSet()
    if binding['environment'] == 'linux_local':
        for name, tool in available_auxiliary(context, config, event).items():
            if name in allowed:
                req.func_tool.add_tool(tool)
    strip_managed_chat_tools(req, allowed)


def describe_tools(context, config, environment, event=None):
    if environment != 'linux_local':
        return '[Windows] 原生工具关闭；远端 CLI 能力由 runner 管理。/task executors 查看执行器。'
    ready = available_auxiliary(context, config, event)
    lines = ['[Linux] 原生执行工具：' + ', '.join(sorted(LINUX_TOOLS)), '可选辅助工具：']
    for name in sorted(LINUX_AUXILIARY_TOOLS | set(config.linux_auxiliary_tools)):
        state = ('已启用（业务可用性需实际验证）' if name in ready else
                 '未获支持，拒绝开放' if name not in LINUX_AUXILIARY_TOOLS else
                 '未注册或已停用，检查插件配置／凭据' if name in config.linux_auxiliary_tools else
                 '当前白名单未开放')
        lines.append(f'{name}: {state}')
    lines.append('知乎 CLI 属独立技能依赖，不因技能文件存在而视为可用；CLI 任务不会自动获得 AstrBot 插件工具。')
    return '\n'.join(lines)
