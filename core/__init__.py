"""鲸群记忆核心逻辑：以插件实例为入口，脱离 AstrBot 装饰器也可测试。

记忆库、索引、渲染与判断不依赖 AstrBot；注入编排、运行态、提供商调用与
状态文本通过插件实例取平台能力，函数第一个参数都是插件实例。

    tools_read.py    —— 聊天侧读取工具：memory_read、memory_search 的实现
    tools_write.py   —— 聊天侧写入工具：memory_write / edit / delete / now
    tokens.py        —— token 估算（口径对齐 AstrBot 平台的字符启发式）
    context_stats.py —— 上下文统计：估算分项、提供商用量与 AstrBot 摘要
    turns.py         —— 消息内部记录判定与 AstrBot 口径的对话轮数
    reminder.py      —— 写记忆提醒：每 N 轮与截断/压缩前的判断和文本
    memstore.py      —— 文件式记忆库：作用域、索引、截断、写入守门
    history.py       —— 自动历史、回收站与审计
    identity.py      —— 事件身份解析：平台、发送者、会话类型与 UMO 前缀
    insights.py      —— 小节替换、搜索排序与片段、悬空链接与长文件提醒
    prompts.py       —— 注入块、system prompt 规范
    injection.py     —— 注入视图：去 frontmatter、头尾瘦身、标题与档案区
    injection_flow.py —— 请求前注入编排：开头块、召回、近况与提醒
    session_view.py  —— 会话运行时：开头块快照、刷新条件与 LRU 表
    runtime.py       —— 运行态支撑：会话统计落盘、快照作废、后台清理与遗忘
    silence.py       —— 沉默工具：结束本回合、清空最终回复且不改历史
    compression.py   —— 可选：上下文接近上限时用当前会话模型写摘要并替换历史
    provider.py      —— 模型提供商调用、AstrBot 配置与上下文窗口
    status.py        —— /mb_status 状态文本与只读上下文估算
    writer.py        —— 写入层：三层作用域的强制规则、操作校验与落盘
    whisper_state.py —— 悄悄话按人授权：开 / 只读 / 无与一次性迁移
"""

# 插件日志前缀：main.py 与 core.tools_* 共用，日志里要能认出是本插件
LOG_PREFIX = "[memory_pod] "
