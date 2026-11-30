"""会话运行时视图：开头块快照的每个刷新条件各一条单元测试。

用固定的时间戳与 UTC 时区，不依赖本机时钟；每条用例只触发一个条件，
不触发时断言可以逐字复用旧快照（snapshot_stale 返回 False）。
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone

from core import expiry, journal, session_view

TZ = timezone.utc
DAY_START_HOUR = 5
# 2026-11-30 12:00 UTC，日历日与日记日都在这一天内
NOON = datetime(2026, 11, 30, 12, 0, tzinfo=TZ).timestamp()
PIN_KEY = ("pin", "Bot-A", "123")
WHISPER_GRANT = "on"
HISTORY_HEAD = "head-v1"


def fresh_session(now: float = NOON) -> session_view.RuntimeSession:
    """刚建好、所有条件都对得上的快照。"""
    session = session_view.RuntimeSession()
    session.index_block = "旧的开头块"
    session.index_loaded = True
    session.index_day = expiry.local_date(now, TZ)
    session.index_journal_day = journal.journal_day(now, DAY_START_HOUR, TZ)
    session.index_pin_key = PIN_KEY
    session.index_whisper_grant = WHISPER_GRANT
    session.history_head = HISTORY_HEAD
    return session


def reasons(
    session: session_view.RuntimeSession,
    *,
    now: float = NOON,
    history: str | None = HISTORY_HEAD,
    pin_key: tuple | None = PIN_KEY,
    grant: str | None = WHISPER_GRANT,
) -> tuple[str, ...]:
    return session_view.stale_reasons(
        session,
        now,
        history,
        tz=TZ,
        day_start_hour=DAY_START_HOUR,
        pin_key=pin_key,
        whisper_grant=grant,
    )


def stale(
    session: session_view.RuntimeSession,
    *,
    now: float = NOON,
    history: str | None = HISTORY_HEAD,
    pin_key: tuple | None = PIN_KEY,
    grant: str | None = WHISPER_GRANT,
) -> bool:
    return session_view.snapshot_stale(
        session,
        now,
        history,
        tz=TZ,
        day_start_hour=DAY_START_HOUR,
        pin_key=pin_key,
        whisper_grant=grant,
    )


# ------------------------------------------------------- 尚未构建 / 已作废


def test_never_built_snapshot_is_stale():
    """没有快照可复用时必须重建；其它字段未初始化也不影响判断。"""
    session = session_view.RuntimeSession()
    assert reasons(session) == (session_view.STALE_NEVER_BUILT,)
    assert stale(session) is True


def test_clear_index_marks_snapshot_stale():
    """对话切换、重置与管理页改动都走 clear_index，效果是没有快照可复用。"""
    session = fresh_session()
    assert stale(session) is False
    session.clear_index()
    assert reasons(session) == (session_view.STALE_NEVER_BUILT,)
    assert stale(session) is True


# ---------------------------------------------------------------- 跨天


def test_calendar_day_change_is_stale():
    """留言板告示按日历日期判断到期，跨天后要重建快照。"""
    session = fresh_session()
    assert stale(session, now=NOON) is False
    next_day = NOON + 24 * 3600
    # 把日记日也对齐到第二天，单独观察日历日这一条
    session.index_journal_day = journal.journal_day(
        next_day, DAY_START_HOUR, TZ
    )
    assert reasons(session, now=next_day) == (session_view.STALE_DAY_CHANGED,)
    assert stale(session, now=next_day) is True


def test_journal_day_change_is_stale():
    """跨过日界（默认 5 点）时日历日可能没变，日记清单仍要换。"""
    before = datetime(2026, 11, 30, 4, 59, tzinfo=TZ).timestamp()
    after = datetime(2026, 11, 30, 5, 1, tzinfo=TZ).timestamp()
    session = fresh_session(before)
    assert reasons(session, now=after) == (
        session_view.STALE_JOURNAL_DAY_CHANGED,
    )
    assert stale(session, now=after) is True
    assert stale(session, now=before) is False


# ---------------------------------------------------------------- 身份


def test_pin_key_change_is_stale():
    """私聊换了发送者（或档案从无到有）时，钉在开头块的人物档案要换。"""
    session = fresh_session()
    other = ("pin", "Bot-A", "456")
    assert reasons(session, pin_key=other) == (session_view.STALE_PIN_KEY_CHANGED,)
    assert stale(session, pin_key=other) is True
    assert stale(session, pin_key=PIN_KEY) is False


def test_whisper_grant_change_is_stale():
    """悄悄话授权状态写在开头块，授权变了提示文字要跟着变。"""
    session = fresh_session()
    assert reasons(session, grant="readonly") == (
        session_view.STALE_GRANT_CHANGED,
    )
    assert stale(session, grant="readonly") is True
    assert stale(session, grant=WHISPER_GRANT) is False


# ------------------------------------------------------------ 历史开头


def test_history_head_change_is_stale():
    """AstrBot 截断或压缩改动历史开头后，旧快照的锚点失效。"""
    session = fresh_session()
    assert reasons(session, history="head-v2") == (
        session_view.STALE_HISTORY_CHANGED,
    )
    assert stale(session, history="head-v2") is True
    # 历史被截断到空（只剩 system 消息）同样是改动
    assert stale(session, history="") is True
    assert stale(session, history=HISTORY_HEAD) is False


def test_first_history_does_not_rebuild_snapshot():
    """建快照时还没有历史：第一段历史出现只补记锚点，不重建。"""
    session = fresh_session()
    session.history_head = None
    assert reasons(session, history="first-history") == ()
    assert stale(session, history="first-history") is False


def test_missing_history_input_skips_the_condition():
    """调用方没有历史可比较（直接调用 _index_block）时不做历史判断。"""
    session = fresh_session()
    assert reasons(session, history=None) == ()
    assert stale(session, history=None) is False


# ---------------------------------------------------------------- LRU


def test_store_session_evicts_least_recently_used():
    """超过上限时淘汰最久没被取用的会话快照，只丢内存态。"""
    sessions: OrderedDict[str, session_view.RuntimeSession] = OrderedDict()
    first = session_view.RuntimeSession()
    session_view.store_session(sessions, "a", first, limit=2)
    session_view.store_session(sessions, "b", session_view.RuntimeSession(), limit=2)
    assert session_view.get_session(sessions, "a") is first
    session_view.store_session(sessions, "c", session_view.RuntimeSession(), limit=2)
    assert list(sessions) == ["a", "c"]
    assert session_view.get_session(sessions, "b") is None
