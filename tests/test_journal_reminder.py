"""日记提醒（PLAN 3.13.5）：每个机器人在日界内的每一天提醒一次。"""

from __future__ import annotations

import asyncio
import json
import time
import types

from support import FakeEvent, main, make_plugin, pkg_journal, pkg_reminder, run, thing

PRIVATE_A = "Bot-A:FriendMessage:10001"
PRIVATE_B = "Bot-A:FriendMessage:10002"
GROUP = "Bot-A:GroupMessage:900"


class Clock:
    """可控时钟；把 main.time.time 换成它，验证提醒时刻与日界。"""

    def __init__(self):
        self.now = time.mktime((2026, 11, 27, 21, 0, 0, 0, 0, -1))

    def at(self, year: int, month: int, day: int, hour: int, minute: int = 0) -> None:
        self.now = time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def make_request(prompt: str = "你好"):
    return types.SimpleNamespace(
        prompt=prompt,
        contexts=[
            {"role": "user", "content": "早"},
            {"role": "assistant", "content": "早"},
        ],
        system_prompt="你是测试机器人。",
        conversation=types.SimpleNamespace(cid="conv-1"),
        func_tool=None,
        image_urls=[],
        extra_user_content_parts=[],
    )


def private_event(sender_id: str = "10001", umo: str = PRIVATE_A) -> FakeEvent:
    return FakeEvent("Bot-A", sender_id, umo=umo)


def group_event() -> FakeEvent:
    return FakeEvent(
        "Bot-A",
        "10001",
        umo=GROUP,
        group_id="900",
        group_name="合成测试群",
    )


def process(plugin, event) -> str:
    """跑一轮请求，返回本轮 <memory_pod_reminder> 块（没有就空串）。"""
    req = make_request()
    run(plugin._process_request(event, req))
    return "\n".join(
        part["text"]
        for part in req.extra_user_content_parts
        if part.get("text", "").startswith(pkg_reminder.REMINDER_BLOCK_OPEN)
    )


def test_reminder_not_before_hour_then_once_per_day(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    plugin = make_plugin(
        tmp_path, journal_day_start_hour=5, journal_reminder_hour=22
    )
    a = private_event()
    b = private_event("10002", PRIVATE_B)

    clock.at(2026, 11, 27, 21, 59)
    assert "日记提醒" not in process(plugin, a)

    clock.at(2026, 11, 27, 22, 0)
    text = process(plugin, a)
    assert "日记提醒" in text
    assert "今天还没写日记" in text
    assert "第一人称" in text and "不抄" in text
    assert "别人的私事不写进日记" in text
    assert "self.md" in text and "没有就不写" in text
    assert "这是系统提醒，不要向用户提起它" in text

    # 同一天别的私聊、同一私聊后续轮次都不再出现
    clock.at(2026, 11, 27, 22, 5)
    assert "日记提醒" not in process(plugin, b)
    clock.at(2026, 11, 27, 22, 10)
    assert "日记提醒" not in process(plugin, a)

    # 第二天到了提醒时刻照常出现
    clock.at(2026, 11, 28, 22, 0)
    assert "日记提醒" in process(plugin, b)


def test_reminder_respects_day_boundary(tmp_path, monkeypatch):
    """日界 5 点：04:59 仍算前一天（已提醒过），05:00 才是新一天。"""
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    plugin = make_plugin(
        tmp_path, journal_day_start_hour=5, journal_reminder_hour=22
    )
    a = private_event()

    clock.at(2026, 11, 27, 23, 0)
    assert "日记提醒" in process(plugin, a)
    clock.at(2026, 11, 28, 0, 30)
    assert "日记提醒" not in process(plugin, a)
    clock.at(2026, 11, 28, 4, 59)
    assert "日记提醒" not in process(plugin, a)
    # 新的一天刚开始，还没到 22 点
    clock.at(2026, 11, 28, 5, 0)
    assert "日记提醒" not in process(plugin, a)
    clock.at(2026, 11, 28, 22, 0)
    assert "日记提醒" in process(plugin, a)


def test_reminder_not_shown_after_journal_written(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    plugin = make_plugin(
        tmp_path, journal_day_start_hour=5, journal_reminder_hour=22
    )
    a = private_event()
    clock.at(2026, 11, 27, 10, 0)
    receipt = run(
        plugin.memory_edit(a, "notebook", "journal", "append", "", "今天的日记")
    )
    assert "已写日记" in receipt
    clock.at(2026, 11, 27, 22, 30)
    assert "日记提醒" not in process(plugin, a)


def test_reminder_not_repeated_after_restart(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    first = make_plugin(
        tmp_path, journal_day_start_hour=5, journal_reminder_hour=22
    )
    a = private_event()
    clock.at(2026, 11, 27, 22, 0)
    assert "日记提醒" in process(first, a)
    state = tmp_path / "state" / "journal_reminder.json"
    payload = json.loads(state.read_text("utf-8"))
    assert payload["bots"]["Bot-A"] == "2026-11-27"

    # 重启：同一数据目录重新构造插件，同一天不再提醒
    second = make_plugin(
        tmp_path, journal_day_start_hour=5, journal_reminder_hour=22
    )
    clock.at(2026, 11, 27, 22, 30)
    assert "日记提醒" not in process(second, a)


def test_group_chat_never_gets_journal_reminder(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    plugin = make_plugin(
        tmp_path, journal_day_start_hour=5, journal_reminder_hour=22
    )
    clock.at(2026, 11, 27, 22, 30)
    assert "日记提醒" not in process(plugin, group_event())
    # 群聊不写提醒状态；私聊仍然会提醒
    assert not (tmp_path / "state" / "journal_reminder.json").is_file()


def test_invalid_hour_configs_fall_back_with_warning(tmp_path, caplog):
    plugin = make_plugin(
        tmp_path, journal_day_start_hour=24, journal_reminder_hour="abc"
    )
    with caplog.at_level("WARNING"):
        assert plugin.journal_day_start_hour() == 5
        assert plugin.journal_reminder_hour() == 22
    messages = [record.getMessage() for record in caplog.records]
    assert any("journal_day_start_hour" in text and "默认值 5" in text for text in messages)
    assert any("journal_reminder_hour" in text and "默认值 22" in text for text in messages)


def test_journal_day_and_reminder_functions_agree(tmp_path):
    """日界 0 时提醒就是当天 22 点；日界 5 时提醒落在当天 22 点。"""
    morning = time.mktime((2026, 11, 28, 0, 30, 0, 0, 0, -1))
    assert pkg_journal.journal_day(morning, 0).isoformat() == "2026-11-28"
    assert pkg_journal.journal_day(morning, 5).isoformat() == "2026-11-27"
    assert pkg_journal.reminder_due(morning, 0, 22) is False
    assert pkg_journal.reminder_due(morning, 5, 22) is True


def test_opening_block_today_and_yesterday_follow_day_boundary(tmp_path, monkeypatch):
    """开头块的今天/昨天按日界算，不按日历日期（PLAN 3.13.5）。"""
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    plugin = make_plugin(tmp_path, journal_day_start_hour=5)
    store = plugin._store.notebook_scope("Bot-A")
    run(
        store.write(
            "journal-2026-11-26.md",
            thing("journal-2026-11-26", body="26 日", mem_type="journal"),
        )
    )
    run(
        store.write(
            "journal-2026-11-27.md",
            thing("journal-2026-11-27", body="27 日", mem_type="journal"),
        )
    )
    a = private_event()

    clock.at(2026, 11, 27, 23, 0)
    block = run(plugin._index_block(main.RuntimeSession(), a)) or ""
    assert "今天：小本本/journal-2026-11-27.md" in block
    assert "昨天：小本本/journal-2026-11-26.md" in block

    # 过了零点但还没到日界：今天仍是 27 日
    clock.at(2026, 11, 28, 0, 30)
    block = run(plugin._index_block(main.RuntimeSession(), a)) or ""
    assert "今天：小本本/journal-2026-11-27.md" in block
    assert "昨天：小本本/journal-2026-11-26.md" in block

    # 到了日界：今天变成 28 日（28 日那篇写出来后出现）
    run(
        store.write(
            "journal-2026-11-28.md",
            thing("journal-2026-11-28", body="28 日", mem_type="journal"),
        )
    )
    clock.at(2026, 11, 28, 5, 0)
    block = run(plugin._index_block(main.RuntimeSession(), a)) or ""
    assert "今天：小本本/journal-2026-11-28.md" in block
    assert "昨天：小本本/journal-2026-11-27.md" in block


def test_concurrent_private_chats_remind_only_once(tmp_path, monkeypatch):
    """两个私聊同一晚并发处理：同一机器人同一天只收到一次日记提醒。"""
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    plugin = make_plugin(
        tmp_path, journal_day_start_hour=5, journal_reminder_hour=22
    )
    clock.at(2026, 11, 27, 22, 0)
    a = private_event()
    b = private_event("10002", PRIVATE_B)
    req_a = make_request()
    req_b = make_request()

    async def both():
        await asyncio.gather(
            plugin._process_request(a, req_a),
            plugin._process_request(b, req_b),
        )

    run(both())
    texts = [
        part["text"]
        for req in (req_a, req_b)
        for part in req.extra_user_content_parts
        if part.get("text", "").startswith(pkg_reminder.REMINDER_BLOCK_OPEN)
    ]
    assert sum("日记提醒" in text for text in texts) == 1
    payload = json.loads((tmp_path / "state" / "journal_reminder.json").read_text("utf-8"))
    assert payload["bots"]["Bot-A"] == "2026-11-27"


def test_undated_journal_in_notebook_counts_as_written(tmp_path, monkeypatch):
    """type=journal 但不带日期的日记也算写过（管理页可以这样建）。"""
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    plugin = make_plugin(
        tmp_path, journal_day_start_hour=5, journal_reminder_hour=22
    )
    store = plugin._store.notebook_scope("Bot-A")
    clock.at(2026, 11, 27, 10, 0)
    run(
        store.write(
            "diary.md",
            thing("diary", body="今天的一篇", mem_type="journal"),
        )
    )
    clock.at(2026, 11, 27, 22, 30)
    assert "日记提醒" not in process(plugin, private_event())
