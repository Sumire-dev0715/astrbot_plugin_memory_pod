"""``/mb_status`` 的状态文本与只读上下文估算。

管理指令要回答"这段对话里记忆和上下文现在什么样"：

- 三层记忆各有几个文件、本对话的悄悄话状态与遗忘计数；
- 最近一次请求的估算构成与提供商上报的用量；插件刚加载、本会话还没
  发过请求时，从平台历史现场估算（拿不到人格提示词与本轮输入，结果
  略低于请求路径的口径）；
- AstrBot 的上下文窗口、轮数上限、用户识别开关与最近一次摘要。

这里只读运行时快照与平台历史，不写盘。函数第一个参数是插件实例；
``main.py`` 的 ``show_status`` 只负责把结果包装成消息返回。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from astrbot.api import logger

from . import (
    LOG_PREFIX,
    context_stats,
    injection_flow,
    insights,
    recall,
    runtime,
    tokens,
)

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

    from ..main import MemoryPodPlugin
    from .session_view import RuntimeSession


async def estimate_live(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent", rt: "RuntimeSession"
) -> tuple[int, dict]:
    """没有请求统计时（插件刚加载、会话还没发过请求），从平台历史现场估算。

    返回 (总量, 分项构成)。拿不到请求现场的人格提示词与本轮输入，
    结果略低于请求路径的口径。
    """
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    try:
        mgr = plugin.context.conversation_manager
        cid = await mgr.get_curr_conversation_id(umo)
        if not cid:
            return 0, {}
        conversation = await mgr.get_conversation(umo, str(cid))
        raw = getattr(conversation, "history", "") or "[]"
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, list):
            return 0, {}
        contexts = [m for m in data if isinstance(m, dict)]
    except Exception:  # noqa: BLE001
        logger.debug(LOG_PREFIX + "现场估算读取历史失败", exc_info=True)
        return 0, {}
    if not contexts:
        return 0, {}
    memory_on = plugin._bool("enable_memory", True)
    estimator = tokens.TokenEstimator()
    block = ""
    if memory_on:
        block = await injection_flow.index_block(plugin, rt, event) or ""
    # 工具声明取全局工具管理器里的启用工具（近似请求现场的 func_tool）
    try:
        toolset = plugin.context.get_llm_tool_manager().get_full_tool_set()
        for tool in list(toolset):
            if not getattr(tool, "active", True):
                toolset.remove_tool(tool.name)
    except Exception:  # noqa: BLE001
        toolset = None
    tools_cost = (
        context_stats.tool_schema_cost(toolset, estimator)
        if toolset is not None
        else estimator.scale(context_stats.TOOL_SCHEMA_ALLOWANCE)
    )
    guidance = ""
    try:
        guidance = plugin._guidance(umo) if memory_on else ""
    except Exception:  # noqa: BLE001
        guidance = ""
    parts = {
        "system": estimator.text(guidance + ("\n\n" + block if block else "")),
        "plugin": estimator.text(block),
        "tools": tools_cost,
        "history": estimator.messages(contexts),
        "prompt": 0,
        "recall": 0,
    }
    return sum(
        value for key, value in parts.items() if key != "plugin"
    ), parts


def format_parts(parts: dict) -> str:
    """构成说明：系统提示词 → 插件开头块 → 工具声明 → 历史 → 本轮输入 → 召回。"""
    return (
        f"　构成：系统提示词 {parts.get('system', 0)}"
        f" + 插件开头块 {parts.get('plugin', 0)}"
        f" + 工具声明 {parts.get('tools', 0)}"
        f" + 历史 {parts.get('history', 0)}"
        f" + 本轮输入 {parts.get('prompt', 0)}"
        f" + 召回 {parts.get('recall', 0)}"
    )


async def status_lines(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent"
) -> list[str]:
    """组装 ``/mb_status`` 的正文行；不负责发送。"""
    umo = str(event.unified_msg_origin)
    rt = await runtime.get_runtime(plugin, umo)
    context = await plugin.context_status(umo)
    window = context["window"]
    window_note = context["windowNote"]
    board_files = plugin._board_scope().list_files()
    notebook_store = plugin._notebook_scope(event)
    notebook_files = notebook_store.list_files()
    whisper_store = plugin._whisper_scope(umo)
    whisper_files = whisper_store.list_files()
    try:
        long_files = await notebook_store.long_files()
    except Exception:  # noqa: BLE001 - 状态命令不能因单个文件读失败而崩掉
        logger.debug(LOG_PREFIX + "小本本长文件扫描失败", exc_info=True)
        long_files = []
    stats = rt.stats
    summary = await astrbot_summary(plugin, umo)

    estimate_lines: list[str] = []
    if stats.estimate > 0:
        estimate_lines.append(f"最近一次请求估算：{stats.estimate} tokens")
        estimate_lines.append(format_parts(stats.parts))
    else:
        live, live_parts = await estimate_live(plugin, event, rt)
        if live > 0:
            estimate_lines.append(
                f"当前上下文现场估算：{live} tokens"
                "（未含人格提示词与本轮输入）"
            )
            estimate_lines.append(format_parts(live_parts))
        else:
            estimate_lines.append("最近一次请求估算：0 tokens")
    estimate_lines.append(
        "最近一次实际上报："
        + (f"{stats.actual} tokens" if stats.actual > 0 else "提供商未上报")
        + "；缓存命中："
        + (
            f"{stats.cache_hit} tokens"
            if stats.cache_hit >= 0
            else "提供商未上报"
        )
    )
    limit = context["turnLimit"]
    percent = context.get("compressionPercent")
    compression_line = (
        f"插件压缩：占用 {context['warningPercent']}% 时提醒，{percent}% 时尝试压缩"
        if percent else "插件压缩：关闭，沿用 AstrBot 的上下文管理策略"
    )
    selected_tidy = plugin._tidy.selected_model()
    limit_line = (
        f"AstrBot 轮数上限：{limit}（由 AstrBot 自行截断）"
        if limit > 0
        else "AstrBot 轮数上限：未设置"
    )
    lines = [
        "鲸群记忆 状态",
        f"记忆：{'启用' if plugin._bool('enable_memory', True) else '停用'}"
        f"（留言板 {len(board_files)} 个文件 / 小本本 {len(notebook_files)} 个文件"
        f" / 本对话悄悄话 {len(whisper_files)} 个文件）",
        f"上下文窗口：{window if window > 0 else '未知'}（{window_note or 'AstrBot 未提供'}）",
        limit_line,
        compression_line,
        *estimate_lines,
        "上下文摘要："
        + (f"有（{len(summary)} 字）" if summary else "当前历史中没有摘要"),
        "记忆整理：管理页手动发起，使用选定的整理模型"
        + (
            f"（{selected_tidy['providerId']}）"
            if selected_tidy
            else "（还没有选择）"
        ),
        f"相关记忆召回：{recall_label(plugin)}",
        f"记忆遗忘：{forget_label(plugin, umo)}",
        f"小本本长文件：{long_files_label(long_files)}",
        "记忆管理页：AstrBot WebUI 侧边栏「插件页面」",
    ]
    if context["userIdentifier"]:
        lines.insert(
            -1,
            "提示：AstrBot 的「用户识别」开着，发送者会被标注两次；"
            "可以关掉 AstrBot 的「用户识别」，由本插件接管",
        )
    return lines


async def astrbot_summary(plugin: "MemoryPodPlugin", umo: str) -> str:
    """当前对话历史里 AstrBot 最近一次压缩摘要的正文；没有返回空串。

    AstrBot 4.30 把摘要写成一条以 `Our previous history conversation
    summary: ` 开头的 user 消息。这里只读平台保存的历史。
    """
    try:
        mgr = plugin.context.conversation_manager
        cid = await mgr.get_curr_conversation_id(umo)
        if not cid:
            return ""
        conversation = await mgr.get_conversation(umo, str(cid))
        raw = getattr(conversation, "history", "") or "[]"
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, list):
            return ""
        return context_stats.latest_astrbot_summary(data)
    except Exception:  # noqa: BLE001 - 面板读不到摘要不能影响其他功能
        logger.debug(LOG_PREFIX + "读取 AstrBot 摘要失败", exc_info=True)
        return ""


def long_files_label(files: list[insights.LongFile]) -> str:
    """当前会话里超过阈值的文件列表；没有就写"无"。"""
    if not files:
        return "无"
    return "；".join(
        f"{item.file}（{'，'.join(item.reasons)}）" for item in files
    )


def forget_label(plugin: "MemoryPodPlugin", umo: str) -> str:
    if not plugin._forgetting_on():
        return "关闭"
    count = len(plugin._whisper_scope(umo).forgotten_files())
    return (
        f"{plugin._forget_after_days()} 天没用到即遗忘"
        f"（本对话悄悄话已遗忘 {count} 条）"
    )


def recall_label(plugin: "MemoryPodPlugin") -> str:
    limit = plugin._int("recall_max_files", recall.DEFAULT_MAX_FILES)
    if limit <= 0:
        return "关闭"
    return f"关键词匹配，每轮最多 {limit} 条"
