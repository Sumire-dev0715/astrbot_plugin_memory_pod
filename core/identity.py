"""事件身份解析：平台 ID、发送者、会话类型与 UMO 前缀换算。

AstrBot 的事件只保证少数公开方法（get_platform_id、get_sender_id、
get_sender_name），不同平台适配器的实现不完全一致；UMO 也不是所有
平台都严格按「平台:消息类型:会话ID」构造。取不到或者格式不符时的
回退分支以前散在 main.py 各处，这里收拢到一处：

- ``parse_event_identity`` 一次解析出事件的身份字段；
- ``sender_raw_fields`` 从 OneBot 原始消息补 QQ 昵称与群名片；
- ``session_label`` 生成会话的可读名称（群名或对方昵称）；
- ``platform_of`` 把 UMO 前缀换成平台 ID，格式不符时按原串兜底；
- ``platform_key`` 给「事件所在机器人」的统一取法：事件平台 ID 优先，
  取不到退回 UMO 前缀。

旧目录名的还原（guess_from_key / umo_from_key / resolve_private_key）
留在 core.registry；这里只处理事件与 UMO 字符串本身，不读盘、不认
作用域。``main._bot_name`` 例外：它要拿未 strip 的平台 ID 与适配器
``meta().id`` 精确比较，直接换用这里的 strip 版会改变匹配结果，保留
自己的读取。
"""

from __future__ import annotations

from dataclasses import dataclass

from . import registry


@dataclass(frozen=True)
class IdentityInfo:
    """一次事件解析出的身份；取不到的字段为空串，不抛异常。

    platform_id 是平台适配器给出的机器人 ID，空串表示事件没有提供；
    umo_platform 是 UMO 里的平台前缀，AstrBot 正常构造时两者一致。
    session_type 是 UMO 的会话类型（group / private / other）；
    is_group_message 来自平台原始消息的 group_id，格式异常的 UMO 或
    KOOK 的广播频道等平台上，两者可能不一致，调用方按语义各取所需。
    """

    platform_id: str
    sender_id: str
    sender_name: str
    umo: str
    session_type: str
    session_target: str
    umo_platform: str
    is_group_message: bool
    # OneBot 原始 sender 里的 QQ 昵称与群名片；取不到为 None，
    # 发送者标注退化为通用的 名称｜ID 形式
    qq_name: str | None
    group_card: str | None

    @property
    def is_private(self) -> bool:
        """UMO 会话类型是不是私聊。"""
        return self.session_type == registry.KIND_PRIVATE

    @property
    def is_group(self) -> bool:
        """UMO 会话类型是不是群聊。"""
        return self.session_type == registry.KIND_GROUP


def _event_umo(event) -> str:
    """事件的 UMO；自定义事件把它做成会抛异常的 property 时按空串。"""
    try:
        return str(getattr(event, "memory_source_umo", None) or getattr(event, "unified_msg_origin", "") or "")
    except Exception:  # noqa: BLE001 - 身份取不到不能中断请求
        return ""


def _event_str(event, method: str) -> str:
    """调用事件上的可选方法并取字符串；缺方法或抛错都按空串。"""
    getter = getattr(event, method, None)
    if not callable(getter):
        return ""
    try:
        return str(getter() or "").strip()
    except Exception:  # noqa: BLE001 - 平台适配器实现不一，身份取不到不能中断请求
        return ""


def _raw_sender(event) -> tuple[bool, str | None, str | None]:
    """从平台原始消息提取 (是否群聊, QQ 昵称, 群名片)。

    OneBot（aiocqhttp）的 sender.nickname 是 QQ 昵称、sender.card 是
    群名片；AstrBot 的 MessageMember 只保留了"群名片优先"的单一名称，
    所以这两个字段必须从 raw_message 里取。取不到时昵称与群名片为
    None，发送者标注退化为通用的 名称｜ID 形式。

    平台原始消息可能是 dict、dict 子类（sender 也可能挂在属性上）或
    自定义对象，字段也可能实现成会抛异常的 property；身份解析不能
    因此中断请求，取不到就按空处理。
    """
    is_group = False
    try:
        msg_obj = getattr(event, "message_obj", None)
        is_group = bool(getattr(msg_obj, "group_id", "") or "")
        raw = getattr(msg_obj, "raw_message", None)
        raw_sender = raw.get("sender") if isinstance(raw, dict) else None
        if raw_sender is None:
            # 兼容 dict 子类把 sender 挂在属性上；旧实现同样先取键再取属性
            raw_sender = getattr(raw, "sender", None)
        if isinstance(raw_sender, dict) and (
            "nickname" in raw_sender or "card" in raw_sender
        ):
            return (
                is_group,
                str(raw_sender.get("nickname") or ""),
                str(raw_sender.get("card") or ""),
            )
    except Exception:  # noqa: BLE001 - 自定义事件的字段可能抛异常，按取不到处理
        pass
    return is_group, None, None


def parse_event_identity(event) -> IdentityInfo:
    """解析当前事件的身份：平台、发送者、UMO 与会话类型。

    UMO 先按 registry.parse_umo 拆；事件没有 get_platform_id 或它返回
    空时 platform_id 留空，调用方需要时用 umo_platform 或 platform_of
    兜底。任何字段取不到都不抛异常。
    """
    umo = _event_umo(event)
    umo_platform, session_type, session_target = registry.parse_umo(umo)
    is_group, qq_name, group_card = _raw_sender(event)
    return IdentityInfo(
        platform_id=_event_str(event, "get_platform_id"),
        sender_id=_event_str(event, "get_sender_id"),
        sender_name=_event_str(event, "get_sender_name"),
        umo=umo,
        session_type=session_type,
        session_target=session_target,
        umo_platform=umo_platform,
        is_group_message=is_group,
        qq_name=qq_name,
        group_card=group_card,
    )


def sender_raw_fields(event) -> tuple[str | None, str | None, bool]:
    """(QQ 昵称, 群名片, 是否群聊)；原始消息没有这两个字段时为 (None, None, …)。"""
    is_group, qq_name, group_card = _raw_sender(event)
    return qq_name, group_card, is_group


def session_label(event) -> str:
    """会话的可读名称：群聊取平台提供的群名，私聊取对方昵称。"""
    msg_obj = getattr(event, "message_obj", None)
    group = getattr(msg_obj, "group", None)
    group_name = str(getattr(group, "group_name", "") or "").strip()
    if group_name and group_name.upper() != "N/A":
        return group_name
    if getattr(msg_obj, "group_id", ""):
        return ""
    return _event_str(event, "get_sender_name")


def platform_of(umo: str) -> str:
    """UMO 的平台前缀；格式不符时退回第一个冒号前的部分，仍为空用 unknown。"""
    platform, _, _ = registry.parse_umo(umo)
    return platform or str(umo or "").split(":", 1)[0] or "unknown"


def platform_key(event) -> str:
    """事件所在机器人：平台 ID 优先，取不到退回 UMO 前缀。

    小本本、心情近况与审计都按这个键分机器人；AstrBot 正常构造时
    事件平台 ID 与 UMO 前缀一致，只在平台适配器缺方法或事件是旧格式
    时才有区别。
    """
    info = parse_event_identity(event)
    return info.platform_id or platform_of(info.umo)


def is_private_event(event) -> bool:
    """当前事件是不是私聊；群聊与其他会话类型都返回 False。"""
    _, kind, _ = registry.parse_umo(_event_umo(event))
    return kind == registry.KIND_PRIVATE


def is_chat_event(event) -> bool:
    """当前事件是不是私聊或群聊。

    self.md 只按用户 2026-11-27 的决定进这两种会话的开头块；
    OtherMessage（如 KOOK 的广播频道）和认不出来源的会话不注入，
    免得把私密设定放进范围不明的地方。
    """
    umo = _event_umo(event)
    _, kind, _ = registry.parse_umo(umo)
    return kind in (registry.KIND_PRIVATE, registry.KIND_GROUP)
