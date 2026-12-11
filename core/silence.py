"""沉默工具：结束本回合，但不产生回复正文。

语义参考 DSH 的 ``dsh-silence``：只结束当前回合，不删历史、不删工具调用。
AstrBot 没有 ``concludeTurn``，这里用公开的 ``agent_stop_requested`` 结束
工具循环，再在 ``on_agent_done`` 里清空最终回复。与鲸醒的 skip 不同，本
模块不碰 ``run_context.messages``：这一轮已经执行过的 ``memory_write`` 等
工具调用和结果都留在会话历史里，下一轮模型能看到自己调用过 ``silence``。

工具本身的回执只进工具结果，不会变成用户可见的回复。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.provider import LLMResponse

    from ..main import MemoryPodPlugin

# 本轮调用过 silence；on_agent_done 清掉它并改置 SUPPRESSED_FLAG
SILENCE_FLAG = "_memory_pod_silence"
# 本轮回复已被沉默钩子清空，供测试与其他插件观察
SUPPRESSED_FLAG = "_memory_pod_silence_suppressed"
# AstrBot 自己的停止标记：工具循环在下一个检查点结束
STOP_FLAG = "agent_stop_requested"
# AstrBot 的推理内容暂存位置：结果装饰阶段会把它拼进回复
REASONING_EXTRA = "_llm_reasoning_content"

RECEIPT = "已沉默。"
DISABLED_RECEIPT = "沉默未启用。"


def enabled(plugin: "MemoryPodPlugin") -> bool:
    """沉默是否可用：跟长期记忆总开关一起，另有自己的开关。"""
    return plugin._bool("enable_memory", True) and plugin._bool(
        "enable_silence", True
    )


def request(plugin: "MemoryPodPlugin", event: "AstrMessageEvent") -> str:
    """工具入口：置沉默与停止标记；配置关闭时一个标记都不设。"""
    if not enabled(plugin):
        return DISABLED_RECEIPT
    event.set_extra(SILENCE_FLAG, True)
    event.set_extra(STOP_FLAG, True)
    return RECEIPT


def should_suppress(event: "AstrMessageEvent") -> bool:
    """本轮是不是调用过 silence。"""
    getter = getattr(event, "get_extra", None)
    return bool(callable(getter) and getter(SILENCE_FLAG))


def suppress(event: "AstrMessageEvent", llm_response: "LLMResponse | None") -> None:
    """on_agent_done：清空回复正文与推理，不改对话历史。

    工具调用与工具结果已经由 AstrBot 写进 ``run_context.messages``，这里
    刻意不接收也不修改它；下一轮模型仍能看到本轮调用过 silence 与
    memory_write。
    """
    if not should_suppress(event):
        return
    if llm_response is not None:
        # AstrBot 用这两个字段拼最终回复与流式结束帧
        llm_response.completion_text = ""
        llm_response.result_chain = None
        llm_response.reasoning_content = None
    event.set_extra(REASONING_EXTRA, None)
    event.set_extra(SUPPRESSED_FLAG, True)
    event.set_extra(SILENCE_FLAG, None)
