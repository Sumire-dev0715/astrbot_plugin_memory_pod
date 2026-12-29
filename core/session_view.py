"""会话运行时视图：开头块快照、快照刷新条件与 LRU 表。

``RuntimeSession`` 是一个会话的内存态：开头块快照与最近一次请求的
上下文统计。开头块在对话开始时读盘一次、之后复用快照（prompt caching
按前缀匹配，开头的注入内容一变，整段历史的缓存全部失效）。对话中途
模型新写的记忆只落盘、不刷新快照——需要时由每轮的相关记忆召回带上全文。

以前「什么时候重建快照」的判断散在 main.py 的两处（请求钩子里的对话
切换 / 历史变化，以及 ``_index_block`` 里的跨天 / 身份 / 授权变化），
互相之间有隐含依赖。现在收拢到纯函数 ``snapshot_stale``：每个条件
一个具名常量与注释，调用方只负责把「当前值」传进来。

会话表本身仍是 ``OrderedDict``（管理页按 UMO 直接取），这里只提供
取用与淘汰的 LRU 规则，不持有插件实例、不读盘。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, tzinfo

from . import context_stats, expiry, journal

# 会话运行时缓存上限（LRU 淘汰，仅内存快照，磁盘状态不受影响）。
MAX_RUNTIME_SESSIONS = 256

# 快照刷新的具名原因。顺序即 snapshot_stale 的检查顺序；测试与日志
# 按名字引用，避免条件散落后只剩布尔值、看不出是哪一条触发的。
STALE_NEVER_BUILT = "never-built"
STALE_DAY_CHANGED = "day-changed"
STALE_JOURNAL_DAY_CHANGED = "journal-day-changed"
STALE_PIN_KEY_CHANGED = "pin-key-changed"
STALE_GRANT_CHANGED = "grant-changed"
STALE_HISTORY_CHANGED = "history-changed"


@dataclass
class RuntimeSession:
    """一个会话的内存态：开头块快照与最近一次请求的上下文统计。

    开头块在对话开始时读盘一次、之后复用快照（prompt caching 按前缀匹配，
    开头的注入内容一变，整段历史的缓存全部失效）。对话中途模型新写的
    记忆只落盘、不刷新快照——需要时由每轮的相关记忆召回带上全文。
    对话切换、重置、管理员在 WebUI 改动记忆、检测到 AstrBot 截断或压缩
    改动了历史开头时刷新快照（那时提示词缓存本来就已经失效）。此外每天
    的第一轮也刷新一次，让过期的留言板告示最晚第二天撤下（PLAN 3.9.2）。
    两个例外：留言板的任何改动马上刷新所有会话（PLAN 3.9.2 第 5 条）；
    小本本的 agreement 是对机器人自己的要求，管理员写下的要马上对所有
    会话生效（PLAN 3.10.1 继承 3.9.1 第 5 条）。
    """

    # 快照锚定的对话 id；变了说明换了对话或被重置
    cid: str = ""
    index_block: str | None = None
    # 单独保留本次快照获准展示的角色背景，压缩时无需解析整个开头块。
    self_text: str = ""
    index_loaded: bool = False
    # 生成快照时的本地日期；跨天后第一轮重建（按 AstrBot 配置的时区算）
    index_day: date | None = None
    # 生成快照时的"日记日"；到日界后的第一轮也要重建，今天/昨天的
    # 日记文件名与日记提醒都按它算（PLAN 3.13.5）
    index_journal_day: date | None = None
    # 私聊人物档案的快照签名（(pin, 平台, 发送者)）；身份变了就重建
    index_pin_key: tuple = ()
    index_whisper_grant: str = ""
    # 开头块里已钉住的人物档案：ref -> 注入时的内容摘要（检测快照后的修改）
    index_pinned: dict[str, str] = field(default_factory=dict)
    # 开头块索引里实际出现过的文件引用；指针行据此决定是否附描述
    index_refs: set[str] = field(default_factory=set)
    # 构建本次开头块时真正带全文的文件：ref -> 内容 sha1
    index_seen: dict[str, str] = field(default_factory=dict)
    # 模型看过全文的记忆：ref -> 内容 sha1。整篇重写前必须命中当前内容
    #（PLAN 3.8.4），换对话或重置时清空。
    seen: dict[str, str] = field(default_factory=dict)
    # 本会话经过的对话请求数；写记忆提醒按它判断"每 N 轮"
    turn_count: int = 0
    # 上一次注入的心情近况块里显示的近况（按显示顺序，1 是最新）。
    # memory_now 按序号删时用它定位；请求期间到期或另一个私聊改了列表，
    # 也不会把序号错位到另一条上（PLAN 3.13.4）。
    now_statuses: tuple = ()
    # 上下文触发的提醒已经发过；AstrBot 截断/压缩后或回到安全水位后复位
    reminder_sent: bool = False
    # 构建快照时历史开头的指纹；None 表示当时还没有历史，下一轮补记
    history_head: str | None = None
    # 最近一次请求的估算分项、总额与提供商上报值（供 /mb_status 与面板）
    stats: context_stats.ContextStats = field(
        default_factory=context_stats.ContextStats
    )

    def clear_index(self) -> None:
        """作废开头块快照以及随快照生成的人物档案与索引引用集合。"""
        self.index_block = None
        self.self_text = ""
        self.index_loaded = False
        self.index_day = None
        self.index_journal_day = None
        self.index_pin_key = ()
        self.index_whisper_grant = ""
        self.index_pinned = {}
        self.index_refs = set()
        self.index_seen = {}
        self.history_head = None


def get_session(
    sessions: OrderedDict[str, RuntimeSession], umo: str
) -> RuntimeSession | None:
    """取已加载的会话运行时并标为最近使用；没有返回 None。"""
    rt = sessions.get(umo)
    if rt is not None:
        sessions.move_to_end(umo)
    return rt


def store_session(
    sessions: OrderedDict[str, RuntimeSession],
    umo: str,
    rt: RuntimeSession,
    limit: int = MAX_RUNTIME_SESSIONS,
) -> None:
    """放进会话表；超过上限时淘汰最久没被用到的快照（LRU）。

    只丢内存快照，磁盘上的上下文统计与记忆不受影响；下次用到时
    重新读盘。
    """
    sessions[umo] = rt
    while len(sessions) > limit:
        sessions.popitem(last=False)


def history_head_changed(session: RuntimeSession, history_fingerprint: str) -> bool:
    """历史开头指纹是否被 AstrBot 的截断或压缩改动。

    history_head 为 None 表示建快照时还没有历史：第一段历史出现时
    主流程只补记锚点，不重建快照（此时提示词缓存还没有内容可失效）。
    """
    if session.history_head is None:
        return False
    return history_fingerprint != session.history_head


def stale_reasons(
    session: RuntimeSession,
    now: float,
    history_fingerprint: str | None,
    *,
    tz: tzinfo | None = None,
    day_start_hour: int = journal.DEFAULT_DAY_START_HOUR,
    pin_key: tuple | None = None,
    whisper_grant: str | None = None,
) -> tuple[str, ...]:
    """快照需要重建的全部原因；空元组表示可以逐字复用旧快照。

    参数都是「当前值」：now 决定日历日与日记日；pin_key 与 whisper_grant
    来自当前事件与授权状态；history_fingerprint 来自本轮请求的历史开头。
    后三项传 None 表示调用方不掌握这一项（例如直接调用 _index_block 时
    没有历史），对应条件不参与判断。
    """
    if not session.index_loaded:
        # 首次请求、对话切换 / 重置、管理页改动都会 clear_index()：
        # 没有快照可复用，必须重建
        return (STALE_NEVER_BUILT,)

    reasons: list[str] = []
    if session.index_day != expiry.local_date(now, tz):
        # 留言板告示按日历日期判断到期：跨天后要撤下过期告示，
        # 新告示的「今天」也变了（PLAN 3.9.2）
        reasons.append(STALE_DAY_CHANGED)
    if session.index_journal_day != journal.journal_day(now, day_start_hour, tz):
        # 日记的今天 / 昨天与日记提醒按日界算，跨过日界后文件名清单
        # 要换；日历日可能没变（PLAN 3.13.5）
        reasons.append(STALE_JOURNAL_DAY_CHANGED)
    if pin_key is not None and session.index_pin_key != pin_key:
        # 私聊人物档案按发送者钉在开头块：换了人、或档案从无到有时，
        # 开头块的内容与使用统计都要跟着换
        reasons.append(STALE_PIN_KEY_CHANGED)
    if whisper_grant is not None and session.index_whisper_grant != whisper_grant:
        # 悄悄话授权状态写在开头块：授权变了，提示文字要跟着变
        reasons.append(STALE_GRANT_CHANGED)
    if history_fingerprint is not None and history_head_changed(
        session, history_fingerprint
    ):
        # AstrBot 截断或压缩改动了历史开头；此时提示词缓存本来就已经
        # 失效，重建开头块不会额外损失缓存（PLAN 3.8.5）
        reasons.append(STALE_HISTORY_CHANGED)
    return tuple(reasons)


def snapshot_stale(
    session: RuntimeSession,
    now: float,
    history_fingerprint: str | None,
    *,
    tz: tzinfo | None = None,
    day_start_hour: int = journal.DEFAULT_DAY_START_HOUR,
    pin_key: tuple | None = None,
    whisper_grant: str | None = None,
) -> bool:
    """开头块快照是否已过期；True 表示下一轮要重建。

    条件与原因见 ``stale_reasons``。只要有一条成立就不再逐字复用旧
    快照：宁可多重建一次，也不能把过期的告示、日记清单、授权提示或
    被截断前的历史锚点留在开头块里。
    """
    return bool(
        stale_reasons(
            session,
            now,
            history_fingerprint,
            tz=tz,
            day_start_hour=day_start_hour,
            pin_key=pin_key,
            whisper_grant=whisper_grant,
        )
    )
