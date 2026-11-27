"""User guidance shared by the built-in help and conversation commands."""

OVERVIEW = """会话与任务帮助
/exit：立即停止本人当前入口回复并待进入；静默执行，历史保留
/session（/会话）：统一管理咨询、Linux、Windows 会话
/chat：咨询窗口；/task：工作窗口与执行任务
/help session、/help chat、/help task：分项指南
/session help <功能>、/chat help <功能>、/task help <功能>：用法与示例
通用功能：new、list、switch、info、rename、archive、restore、delete、usage
策略功能：provider、persona、skills、tools、memory、manage
执行功能：run、executors、status、result、amend、cancel、reconcile
上下文与原生命令：/help context、/help builtin
辅助能力与排障：/help search、/help render、/help zhihu、/help troubleshoot
仅查看帮助或列表不会切换会话，也不会调用模型。"""

SESSION = """统一会话管理（/session，别名 /会话）
/session new [标题]：新咨询；/session new consult|linux|windows [标题]：指定模式
/session list [all|consult|linux|windows] [all]：列出本人当前入口可访问会话；all 包含归档
/session switch <CID>：切换；不取消其他窗口任务
/session info [CID]、/session usage [CID]：详情与用量，省略 ID 查看当前窗口
/session rename <CID> <标题>
/session archive <CID>、/session restore <CID>：归档保留历史，可恢复
/session delete <CID>：查看删除范围与确认命令
/session delete <CID> --confirm：删除历史、摘要、私人缓存；不可通过 restore 恢复
/session provider|persona <CID> <配置ID>：更换模型／人设；default 恢复默认
/session skills|tools <CID> <JSON数组>；/session memory <CID> <JSON对象>
/session reset <CID>：清空历史和摘要；/session cancel <CID>：请求停止
/session help <功能>：详细用法。CID 来自列表，支持无歧义前缀。
示例：/session new consult 项目咨询 → /session list → /session switch <CID>
工作模式管理要求指定独立工作区所有者及获准私聊；模型不能自行创建工作任务或删除会话。"""

CHAT = """咨询窗口（/chat）
/exit：停止当前入口聊天请求与回复；/chat exit：仅退出，保留后台任务
/chat：返回上次咨询窗口，首次创建；/chat new [标题]：新咨询
/chat list [all]：仅咨询列表，all 包含归档；/chat switch <CID>：切换
/chat info [CID]、/chat usage [CID]：详情与用量
/chat rename <CID> <标题>；/chat archive <CID>；/chat restore <CID>
/chat delete <CID>：查看范围；/chat delete <CID> --confirm：确认删除
/chat help <功能>：分项指导；三种模式统一管理用 /session。
咨询不能执行 Shell、修改主机文件或隐式提交任务；辅助工具需策略与人设授权。
群聊启用直接寻址限制时，每条消息均须 @机器人或回复机器人消息；单独命令前缀不触发。
群咨询可单独授权联网搜索、知乎及三种渲染；依赖未就绪时不可调用。
示例：/chat new 日常咨询 → /chat list → /chat info"""

TASK = """工作窗口与执行（/task）
/task new linux|windows <标题>：创建；省略环境兼容旧用法，创建 Windows
/task list：本人工作窗口及归档；/task switch <工作区ID>：切换
/task info：详情；/task rename <标题>：改当前窗口标题
/task archive [工作区ID]、/task restore <工作区ID>：归档／恢复
/task delete <工作区ID> [--confirm]：先查看范围，再明确确认删除
/task executors：执行器开关及程序检查；/task tools：辅助工具就绪状态
/task run [--executor codex|opencode|dsh] [需求]：按当前环境提交
/task status [执行ID]、/task result [执行ID]：状态／结果
/task amend <补充要求>：仅用于下次提交
/task cancel [执行ID]：请求取消；/task reconcile <执行ID>：核对未知状态
/task usage：当前窗口用量；/task help <功能>：详细示例
Linux 保留本机 Shell/Python/文件工具及服务账户权限，也可使用 CLI。
Windows 由远端 Codex/DSH 执行；搜索、渲染、知乎属于另行授权的辅助服务。
工作区ID 用于窗口管理；local_/run_ 执行ID 用于状态、结果、取消。
示例：/task new linux 维护 → /task executors → /task run 只检查目录并说明结果"""

TOPICS = {
    'exit': '退出与待进入\n/exit：静默停止本人当前入口聊天请求与回复；不受限频阻挡，历史保留。\n/task exit、/chat exit、/session exit 或 /会话 exit 退出本人当前入口。历史和任务保留，退出不会取消任务。\n待进入支持本地帮助、/access me、退出及明确创建／切换；获准私聊管理员还可用 /access menu 治理，过程不进入咨询。/chat 进入咨询。普通文本不会创建 CID 或调用模型。晚到结果保存在原 CID，重新进入后明确查询，不自动补发。',
    'access': '私聊权限管理\n/access 或 /access menu：获准私聊管理员打开文本向导，待进入也可使用，不需要咨询窗口。\n/access choose <编号>、/access input <值>、/access back、/access cancel：按提示选择与填写；普通聊天文字不作为管理输入。\n/access confirm <确认码>：核对预览后提交，确认 5 分钟有效；草稿 30 分钟未操作失效。\n允许／禁用准入同时更新平台接入和应用入口的受管白名单，立即生效且重启保留，无需另改配置；成员准入只开放该群成员。主机显式禁用需主机维护者解除。\n/access me：本地权限图卡，仅声明本人身份与允许能力。\n/access list、/access audit：范围内可读列表与脱敏审计；/access manage <JSON> 保留兼容接口。\n范围管理员不能任免管理员；超级管理员、工作区所有者和后台映射仅主机维护。任命不授予工作执行权，他人内容仍限专用后台审计接口。',
    'new': '创建与模式\n/session new consult|linux|windows <标题>；/chat new <标题>；/task new linux|windows <标题>。\n/new 按当前模式创建独立历史。Linux 使用服务账户权限，Windows 使用远端权限配置；创建窗口不代表执行成功。',
    'list': '列表与 ID\n/session list：当前入口本人三种模式的活跃会话；/session list all：包含归档。\n/session list linux all：含归档 Linux；/chat list [all]：仅咨询；/task list：工作区。\n列表不展示消息正文，不改变当前选择。CID 与工作区ID不可混用；同标题不自动猜选。',
    'switch': '切换会话\n/session switch <CID>；/chat switch <咨询CID>；/task switch <工作区ID>。\nCID 来自 /session list，工作区ID来自 /task list；支持无歧义前缀。归档需先恢复。切换只影响后续消息，不停止其他窗口任务。',
    'info': '查看详情\n/session info [CID]；/chat info [咨询CID]；/task info。\n展示模式、模型、人设、记忆、策略版本、上下文和辅助能力状态。已安装、已授权、已配置、真实业务验证是不同状态。',
    'rename': '改名\n/session rename <CID> <新标题>；/chat rename <CID> <新标题>；/task rename <新标题>（当前窗口）。\n标题支持空格，长度 1–200；改名不改变权限或停止任务。',
    'archive': '归档与恢复\n/session archive <CID>；/session restore <CID>。咨询也可 /chat archive|restore <CID>；工作区用 /task archive [工作区ID]、/task restore <工作区ID>。\n归档保留历史，停止后续调用；活跃／排队／待核对执行存在时拒绝。查看归档用 /session list all。',
    'delete': '删除会话\n/session delete <CID>：先显示范围及确认命令；/session delete <CID> --confirm：明确确认。\n咨询也支持 /chat delete；工作窗口支持 /task delete <工作区ID> [--confirm]。\n删除历史、摘要、上下文片段和私人查询缓存，并撤销该 CID；不能 restore。删除当前窗口进入 standby；普通消息不会自动创建咨询；删除其他窗口不切换当前选择。\n排队、运行、后台、取消待确认或状态未知时拒绝；先 cancel，确认终态再删除。\n执行输入快照／结果／产物、计费审计、长期记忆及部署备份保留；本命令不是主机文件或全部个人数据清除。',
    'usage': '模型与费用\n/session usage [CID]；/chat usage [CID]；/task usage。\nnull 表示未知，不能当零；known_subtotal 仅为已知部分。AstrBot 模型每次网络尝试分别登记，外部 CLI 只记录执行边界，内部 Token、重试及费用可能未知。成本为所配置单价估算。',
    'provider': '窗口模型\n/session provider <CID> <provider_id>；/session provider <CID> default：新请求跟随当前默认模型。\n配置ID从主机 WebUI 的提供商配置获取；/provider 为原生入口，也作用于当前 CID。已有请求保持原快照；不可用配置明确拒绝，不静默回退。',
    'persona': '窗口人设\n/session persona <CID> <persona_id>；default：下一请求绑定当前默认人设。\n人设需已在 WebUI 中配置；人设工具白名单与窗口授权取交集。工作窗口保留日常记忆隔离，不使用入口全局人设覆盖。',
    'skills': '窗口技能\n/session skills <CID> ["技能名称"]；空数组 [] 撤销全部技能。\n仅允许已启用技能；工作窗口拒绝日常蒸馏技能。增加只影响新请求，撤销阻止后续调用；技能启用不等同于依赖／CLI 安装完成。',
    'tools': '工具与辅助能力\n/session tools <CID> ["render_latex_formula","plot_function"]：管理员设置 CID 工具白名单；[] 关闭全部工具。\nLinux 保留 v1.2.0 执行及原辅助白名单，不能通过此命令绕过主机开关。Windows／咨询只开放审核的搜索、三种渲染及知乎接口，不开放宿主 Shell。\n/task tools 查看工作窗口能力；/session info 查看任意授权窗口。搜索需主机配置凭据，知乎需已核验 CLI；不可用状态不会靠添加白名单解决。',
    'memory': '长期记忆\n/session memory <CID> {"read":false,"write":false,"learn":false,"scope":"none"}：独立咨询不读写长期记忆。\n咨询默认 personal；可分别控制 read/write。工作窗口默认 isolated，读写与学习必须全部关闭；自学习仍未启用。/new、/reset、归档与删除均不删除长期记忆。',
    'search': '联网搜索\n在已授权窗口提出“搜索近期公开资料并附来源”，模型可调用 deepseek_web_search；它不是聊天斜杠命令。\n/session info 或 /task tools 查看授权和就绪状态。需 CID 与人设均授权、搜索插件启用且主机凭据已配置。\n搜索结果作为本 CID 材料，私人查询缓存不跨窗口复用。外部 CLI 不会自动继承此工具；未就绪需在主机配置后再试。',
    'render': '公式、图卡与绘图\n/lateximg x^2 + y^2 = z^2：公式图；/mathsolveimg 求解 x^2-5x+6=0：解答图卡；/plot sin(x)：一元函数图。\n也可自然语言请求模型调用 render_latex_formula、render_math_solution_card、plot_function；解题／转换可能另行调用模型并计入本 CID。\n需要窗口与人设授权、渲染依赖就绪；Windows 结果来自 AstrBot 辅助服务。多曲线、隐式图和三维等高级绘图仅按 Linux 原白名单开放。\n/task tools 检查能力，/help troubleshoot 查看失败处理；临时文件会清理，业务图片消息投递需单独验证。',
    'zhihu': '知乎公开查询\n在已授权窗口提出“搜索知乎上关于某主题的公开内容并附链接”或“查看知乎热榜”，模型可调用 zhihu_query。\n仅支持 search_zhihu、search_global、hot 三种结构化操作；不是斜杠命令，不提供登录、发帖、上传、私人数据或任意命令执行。\n/session info 或 /task tools 查看就绪状态。需要主机安装并核验指定版本 CLI，再授予 CID 与人设权限；不在聊天中提供登录凭据。',
    'troubleshoot': '常见问题\nID 不存在／前缀不唯一：/session list all 获取 CID，/task list 获取工作区ID；提供更长前缀，不混用执行ID。\n已归档：/session restore <CID>；已删除不可恢复。工作管理被拒绝：检查应用准入、指定工作区所有者及授权入口配置。\n删除或归档被活跃任务阻止：/task status <执行ID>，必要时 cancel；待核对用 /task help reconcile，不能只切窗或重试绕过。\n工具不可用：/session info、/task tools、/task executors 区分授权、依赖、开关、认证与真实验证；在主机 WebUI 修正配置。\n搜索／知乎未配置、公式浏览器或图片投递失败需分别排查；帮助与模拟测试通过不代表外部服务成功。用量 null 表示未知。',
    'run': '提交执行\n/task run <需求>：使用当前环境默认执行器；/task run --executor codex <需求>：明确选择。\nLinux 支持 Codex、OpenCode、配置过非交互参数的 DSH，遵守主机开关；Windows 仅 Codex/DSH，不跨环境回退。\nLinux 可直接描述需求使用本机工具。CLI 子进程不自动获得 AstrBot 搜索／渲染工具。切窗不改变任务冻结的 CID、目录、参数；CLI 结果用 result 查看。',
    'executors': '执行器可用性\n/task executors 查看当前环境的开关与程序存在性。程序存在不代表认证、模型和业务验证通过。\nLinux CLI 总开关与各执行器分别配置；关闭调度开关不等于禁止原生 Shell/Python，也不会自动停止已运行任务。',
    'status': '状态与结果\n/task status [执行ID]；/task result [执行ID]，省略查看当前工作窗口任务。\n切换窗口后仍可提供本人 local_ 或 run_ 执行ID查询，不需切回。未知与取消待确认继续占用额度；只有真实终态才能释放。结果不跨用户读取。',
    'amend': '补充需求\n/task amend <补充内容>：保存到当前窗口，下一次 /task run 消费一次；不会注入已运行进程。\n例如：/task amend 只生成报告，不修改文件。',
    'cancel': '停止任务\n/stop 仅停止当前 CID；/session cancel <CID>：停止指定会话；/task cancel [执行ID]：按原执行归属取消。\n取消排队任务不会启动；Linux CLI 停止登记进程组，Windows 等待远端确认。切窗不改变取消目标；不能把未知状态自动当已停止。',
    'reconcile': '核对未知执行\n/task reconcile <run_执行ID>：查询远端结果，不自动重放。\nLinux 状态未知时先在主机确认登记进程及后台任务全部结束，再 /task reconcile <local_执行ID> stopped。\n不要在仍有进程运行时确认；未核对继续占用额度并阻止删除、归档。',
    'context': '上下文与缓存\n同一 CID 内有序处理；切窗隔离历史、运行及私人缓存。稳定前缀后追加历史和本轮材料，超预算分阶段摘要复用。\n/session info 查看摘要阶段；/session usage 查看提供商返回的缓存用量。前缀缓存由提供商决定，本地命中不等于模型缓存命中；缺少值显示未知，不承诺命中率。',
    'builtin': '原生命令的会话范围\n/new：按当前模式新建；/stop：仅当前 CID；/reset：清空当前历史和摘要，保留窗口和长期记忆，有活跃任务时拒绝。\n/provider：当前 CID 模型；/set <key> <value>、/unset <key>：当前 CID 变量。\n统一会话管理使用 /session；删除用 /session delete <CID>，不是 /reset。',
    'manage': '结构化管理／WebUI\n/chat manage <JSON> 或 /session manage <JSON>；认证 WebUI 的 POST /conversations/cid/operations 共用校验。\n严格五字段：action、target_cid、arguments、expected_revision、operation_id；身份由服务端提供。\n例：{"action":"rename","target_cid":"完整CID","arguments":{"title":"新标题"},"expected_revision":1,"operation_id":"本次唯一编号"}\n版本从 info 读取；同次重试复用相同编号和参数，新的操作换编号。删除 action=delete、arguments={"confirm":true}；不可用模型来源发起。WebUI 需主机配置已认证用户到 owner/入口的映射。',
}
ALIASES = {'restore':'archive','result':'status','reset':'builtin','stop':'cancel','set':'builtin','unset':'builtin','cache':'context'}


def group_help_text(topic=''):
    """Local group-only help; never includes private work command guidance."""
    overview = (
        "群聊咨询帮助\n"
        "每条消息须 @机器人或回复机器人消息；普通群消息保持静默。\n"
        "直接 @机器人或回复机器人即可咨询，自动创建或恢复本人会话。\n"
        "/chat 可手动恢复；/chat new <标题>：新建咨询\n"
        "/chat list、/chat switch <CID>、/chat info：查看与切换本人咨询\n"
        "/exit：静默停止本人入口回复，无需 @；保留历史\n"
        "/chat exit 或 /session exit：退出，保留历史；下次直接寻址即可继续\n"
        "/access me：查看本人身份与允许能力\n"
        "/help chat、/help session、/help search、/help zhihu、/help render：分项帮助\n"
        "群内仅咨询，成员历史与记忆隔离；不能执行 Shell、Python、文件操作或工作任务。"
    )
    topics = {
        'chat': "咨询管理\n/chat new <标题>、/chat list、/chat switch <CID>、/chat info [CID]\n/chat rename <CID> <标题>；/chat archive <CID>；/chat restore <CID>\n/chat delete <CID> 预览；/chat delete <CID> --confirm 确认删除。删除当前后，下次直接寻址会新建本人咨询。\n/chat usage [CID] 查看用量；/chat exit 退出。",
        'session': "会话管理\n/session new consult <标题>、/session list consult、/session switch <CID>\n/session info [CID]、/session usage [CID]；/session exit 退出本人入口。\n群内只允许本人咨询模式；历史不跨成员共享。",
        'search': "联网搜索\n@机器人或回复机器人，请求搜索公开资料并附来源，可使用 deepseek_web_search。\n须窗口、人设与主机凭据均就绪；/chat info 查看能力状态。",
        'zhihu': "知乎公开查询\n@机器人或回复机器人，可请求搜索知乎公开内容或查看热榜。\n仅支持公开搜索与热榜，不提供登录、上传或任意命令；须主机 CLI、版本及凭据就绪。\n/chat info 查看能力状态。",
        'render': "渲染与绘图\n@机器人或回复机器人，可请求公式图、解答图卡或一元函数图。\n支持 render_latex_formula、render_math_solution_card、plot_function。\n须窗口、人设及渲染依赖就绪；/chat info 查看能力状态。",
        'exit': "退出与停止回复\n/exit：静默停止本人当前入口的聊天请求和回复；无需 @，不受限频阻挡。\n/chat exit、/session exit 或 /会话 exit 退出本人当前入口；重复退出无副作用。\n历史保留，普通群消息保持静默；下次 @机器人或回复机器人消息即可继续，不补发旧回复。",
        'access': "本人权限\n/access me 显示程序计算的本人身份与允许能力。\n所有身份在群内均只允许本人咨询，不能治理或执行工作任务。",
    }
    return topics.get(str(topic).strip().lower(), overview)


def help_text(scope='overview', topic=''):
    topic = topic.strip().lower()
    if topic:
        topic = ALIASES.get(topic, topic)
        return TOPICS.get(topic, f'未知帮助主题：{topic}。\n' + help_text(scope))
    return {'chat': CHAT, 'task': TASK, 'session': SESSION, 'overview': OVERVIEW}.get(
        scope, TOPICS.get(ALIASES.get(scope, scope), OVERVIEW))


_ENTRY_GUIDANCE = "\n入口：/chat 进入咨询；/task|chat|session exit 退出；/access me 查看本人权限。获准私聊管理员可用 /access menu 本地治理，无需进入咨询。\nstandby 不调用模型；退出不取消任务，晚到内容保留原 CID，进入后明确查询。\n工作区需独立所有者授权且限私聊，群内仅可咨询；管理员角色不自动授予执行权。"
OVERVIEW += _ENTRY_GUIDANCE
CHAT += _ENTRY_GUIDANCE
TASK += _ENTRY_GUIDANCE
SESSION += _ENTRY_GUIDANCE
