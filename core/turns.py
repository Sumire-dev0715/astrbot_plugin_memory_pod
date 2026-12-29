"""消息工具的公共判定。"""

from __future__ import annotations


def is_internal_message(message) -> bool:
    """平台内部记录（role 以下划线开头，如 AstrBot 的 _checkpoint）。

    这类记录跟着历史一起传进来，但不是对话内容，发给模型前平台会剔除：
    估算与展示都要跳过。
    """
    role = message.get("role") if isinstance(message, dict) else None
    return isinstance(role, str) and role.startswith("_")


def starts_turn(message) -> bool:
    """请求历史是字典，组装后的 Agent 消息是 AstrBot Message。"""
    if isinstance(message, dict):
        return message.get("role") == "user" and not message.get("_turn_continuation")
    return getattr(message, "role", None) == "user" and not getattr(
        message, "_turn_continuation", False
    )


def conversation_turns(messages) -> int:
    """4.30 只在真实 user 消息处起新轮，工具结果与续接消息留在原轮。"""
    return sum(1 for message in messages or [] if starts_turn(message))
