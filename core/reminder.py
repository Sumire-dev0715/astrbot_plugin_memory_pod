"""周期提醒和压缩前提醒。前者按请求计数，后者按窗口占用和用户回合判断。"""

from __future__ import annotations

from dataclasses import dataclass

from . import self_profile

REMINDER_BLOCK_OPEN = "<memory_pod_reminder>"
REMINDER_BLOCK_CLOSE = "</memory_pod_reminder>"
# 估算的上下文超过窗口的这个比例就提前提醒；AstrBot 在 0.82 处理
CONTEXT_DANGER_RATIO = 0.70
TURN_LIMIT_MARGIN = 2


def warning_percent(compression_percent: int | None) -> int:
    """插件开启时在触发线前 10 个百分点提醒，关闭时维持原有 70%。"""
    return compression_percent - 10 if compression_percent else int(CONTEXT_DANGER_RATIO * 100)


@dataclass(frozen=True)
class ReminderPlan:
    """一次请求的提醒结果：两种触发原因分开记，便于调用方决定是否置位。"""

    periodic: bool = False
    # 上下文触发的具体原因（空表示没到危险水位）
    context_reasons: tuple[str, ...] = ()

    @property
    def wanted(self) -> bool:
        return self.periodic or bool(self.context_reasons)


def plan_reminder(
    *,
    turn_count: int,
    every: int,
    estimate: int,
    window: int,
    turns: int,
    turn_limit: int,
    compression_percent: int | None = None,
) -> ReminderPlan:
    """判断这次请求要不要提醒；只返回原因，不处理"已经提醒过"的抑制。"""
    periodic = every > 0 and turn_count > 0 and turn_count % every == 0
    reasons: list[str] = []
    margin = TURN_LIMIT_MARGIN
    if compression_percent is None:
        if window > 0 and estimate > window * CONTEXT_DANGER_RATIO:
            reasons.append("上下文快满了，AstrBot 即将截断或压缩")
    else:
        margin += 1
        if window > 0 and estimate * 100 >= window * warning_percent(compression_percent):
            reasons.append("即将压缩上下文，请先整理值得长期记住的内容")
    warn_at = max(1, turn_limit - margin)
    if turn_limit > 0 and turns >= warn_at:
        reasons.append(f"已经达到 AstrBot 的轮数上限减 {margin}（{warn_at} 轮）")
    return ReminderPlan(periodic=periodic, context_reasons=tuple(reasons))


def build_block(
    plan: ReminderPlan, every: int, extra: tuple[str, ...] | list[str] = ()
) -> str:
    """把提醒拼成 _no_save 数据块；没有任何原因时返回空串。

    extra 是同一位置的其他提醒（日记提醒，PLAN 3.13.5），接在写记忆
    提醒之后、系统提示之前。每 N 轮的提醒不再提 self.md：那句只在压缩
    前的提醒里出现（PLAN 3.13.4，2026-11-28 改）；日记提醒自己带上那句。
    """
    reasons: list[str] = []
    if plan.periodic:
        reasons.append(f"已经聊了 {every} 轮")
    reasons.extend(plan.context_reasons)
    extras = [str(item).strip() for item in extra if str(item).strip()]
    if not reasons and not extras:
        return ""
    lines = [REMINDER_BLOCK_OPEN]
    if reasons:
        lines.append(
            f"写记忆提醒：{'；'.join(reasons)}。先回顾最近的对话，把值得长期记住的"
            "写进记忆（memory_write 新建或整篇重写、memory_edit 局部修改、"
            "memory_delete 删除），放哪一层按记忆规范判断，然后照常回复。"
        )
        if plan.context_reasons:
            # 压缩前的提醒照旧带这一句；每 N 轮的提醒不再提（PLAN 3.13.4）
            lines.append(
                "另外回顾这段时间，有没有新的喜好、讨厌、经历值得写进 "
                f"{self_profile.SELF_FILENAME}；没有就不写。"
            )
    lines.extend(extras)
    lines.append("这是系统提醒，不要向用户提起它。")
    lines.append(REMINDER_BLOCK_CLOSE)
    return "\n".join(lines)
