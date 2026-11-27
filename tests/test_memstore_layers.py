"""三层记忆的目录、写入、历史/回收站与日记落篇规则。"""

from __future__ import annotations

import asyncio
import re
import time

from support import pkg_journal, pkg_memstore, run, thing

NOW = 1_800_000_000.0  # 2027-01-15 16:00（本地时区）附近


def test_store_has_three_layers_and_separate_directories(tmp_path):
    store = pkg_memstore.MemoryStore(tmp_path / "memories")
    board = store.board_scope()
    notebook_a = store.notebook_scope("Bot-A")
    notebook_b = store.notebook_scope("Bot-B")
    whisper_1 = store.whisper_scope("Bot-A:FriendMessage:1")
    whisper_2 = store.whisper_scope("Bot-A:FriendMessage:2")

    assert board.root.name == "board"
    assert notebook_a.root.parent.name == "notebook"
    assert whisper_1.root.parent.name == "whisper"
    assert len({board.root, notebook_a.root, notebook_b.root, whisper_1.root, whisper_2.root}) == 5

    run(board.write("notice.md", thing("notice", body="告示")))
    run(notebook_a.write("note.md", thing("note", body="小本本")))
    run(whisper_1.write("secret.md", thing("secret", body="悄悄话")))
    assert not (notebook_b.root / "note.md").exists()
    assert not (whisper_2.root / "secret.md").exists()


def test_write_edit_delete_keep_history_and_trash(tmp_path):
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    report = run(store.write("note.md", thing("note", body="第一版")))
    assert report.ok and report.file == "note.md"

    report = run(store.edit("note.md", "", "追加内容", mode="append"))
    assert report.ok
    assert "追加内容" in run(store.read("note.md"))
    versions = store.history_versions("note.md")
    assert versions and "第一版" in store.read_history("note.md", versions[0].version)

    report = run(store.delete("note.md"))
    assert report.ok
    assert run(store.read("note.md")) is None
    entries = store.trash_entries()
    assert entries and entries[0].file == "note.md"
    assert "第一版" in store.read_trash(entries[0].entry)


def test_single_file_size_limit(tmp_path):
    store = pkg_memstore.MemoryStore(tmp_path / "memories").whisper_scope("s")
    huge = "x" * (pkg_memstore.MAX_FILE_BYTES + 1)
    report = run(store.write("huge.md", thing("huge", body=huge)))
    assert not report.ok
    assert run(store.read("huge.md")) is None


# ---------------------------------------------------------------- 日记落篇


def _local(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
    """本地时区的可控时钟；跨日界与提醒时刻都用它构造。"""
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def _day_of(moment: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(moment))


def test_journal_new_file_then_continue_same_day(tmp_path):
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    date = _day_of(NOW)
    first = run(store.write_journal("今天认识了一个人", now=NOW))
    assert first.ok and first.new
    assert first.file == f"journal-{date}.md"
    content = run(store.read(first.file))
    assert content.count(f"## {date}") == 1

    later = NOW + 60
    second = run(store.write_journal("下午又聊了一次", now=later))
    assert second.ok and not second.new
    assert second.file == first.file
    content = run(store.read(first.file))
    assert content.count(f"## {date}") == 1
    assert "今天认识了一个人" in content and "下午又聊了一次" in content



def test_journal_before_day_start_belongs_to_previous_day(tmp_path):
    """日界 5 点：00:30 写的仍算前一天，05:00 起进新一天（PLAN 3.13.5）。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    before = _local(2026, 11, 27, 23, 50)
    after_midnight = _local(2026, 11, 28, 0, 30)
    next_day = _local(2026, 11, 28, 5, 0)
    first = run(store.write_journal("睡前写一段", now=before))
    second = run(store.write_journal("零点以后补一段", now=after_midnight))
    third = run(store.write_journal("天亮后的新一天", now=next_day))
    assert first.file == "journal-2026-11-27.md"
    assert second.ok and not second.new and second.file == first.file
    assert third.ok and third.new and third.file == "journal-2026-11-28.md"
    yesterday = run(store.read(first.file))
    today = run(store.read(third.file))
    assert yesterday.count("## 2026-11-27") == 1
    assert "零点以后补一段" in yesterday
    assert "天亮后的新一天" not in yesterday
    assert today.count("## 2026-11-28") == 1
    assert "天亮后的新一天" in today and "睡前写一段" not in today


def test_journal_one_file_per_day_even_when_full(tmp_path):
    """一天只写一个文件：超过 3000 字的追加被拒绝，不再按时段另开。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    moment = _local(2026, 11, 27, 9, 0)
    first = run(store.write_journal("a" * 2000, now=moment))
    assert first.ok and first.file == "journal-2026-11-27.md"
    second = run(store.write_journal("b" * 2000, now=moment + 600))
    assert not second.ok
    assert "超过 3000" in second.message and "精简" in second.message
    assert not [name for name in store.list_files() if name != "journal-2026-11-27.md"]
    body = pkg_memstore.parse_memory(run(store.read(first.file))).body
    assert "b" * 20 not in body


def test_journal_over_soft_limit_writes_with_hint(tmp_path):
    """超过 2500 字照常写入，回执提醒写短一点；超过 3000 字才拒绝。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    moment = _local(2026, 11, 27, 9, 0)
    first = run(store.write_journal("a" * 2495, now=moment))
    assert first.ok and first.file == "journal-2026-11-27.md"
    second = run(store.write_journal("补一段", now=moment + 60))
    assert second.ok
    assert "2500" in second.message and "写短一点" in second.message


def test_journal_uses_configured_timezone_and_day_start(tmp_path):
    """日期按传入的时区与日界算：UTC 17:30 在 +8 时区仍是前一天的日记。"""
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    moment = datetime(2026, 11, 27, 17, 30, tzinfo=timezone.utc).timestamp()
    report = run(store.write_journal("夜里的一段", now=moment, tz=tz))
    assert report.file == "journal-2026-11-27.md"
    # 同一时刻按纯日历日期分天就是 11 月 28 日
    report = run(
        store.write_journal("夜里的一段", now=moment, tz=tz, day_start_hour=0)
    )
    assert report.file == "journal-2026-11-28.md"


def test_journal_ignores_older_multi_day_file(tmp_path):
    """旧的多天混写文件不再续写；今天照样新开一篇（拆分脚本另有处理）。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    old = "journal-2026-11-25.md"
    body = "## 2026-11-25\n\n旧流水\n\n## 2026-11-26\n\n昨天的流水"
    run(
        store.write(
            old,
            thing("journal-2026-11-25", body=body, mem_type="journal"),
            now=_local(2026, 11, 26, 22, 0),
        )
    )
    report = run(store.write_journal("今天的流水", now=_local(2026, 11, 27, 10, 0)))
    assert report.ok and report.new
    assert report.file == "journal-2026-11-27.md"
    assert "今天的流水" not in (run(store.read(old)) or "")


def test_journal_does_not_append_to_legacy_numbered_file(tmp_path):
    """新规则只写 journal-<日期>.md；旧序号文件不再作为续写目标。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    moment = _local(2026, 11, 27, 20, 0)
    run(
        store.write(
            "journal-2026-11-27-2.md",
            thing(
                "journal-2026-11-27-2",
                body="## 2026-11-27\n\n旧分篇",
                mem_type="journal",
            ),
            now=moment,
        )
    )
    report = run(store.write_journal("第三篇", now=moment + 120))
    assert report.ok and report.new
    assert report.file == "journal-2026-11-27.md"
    assert "第三篇" in (run(store.read("journal-2026-11-27.md")) or "")
    assert "第三篇" not in (
        run(store.read("journal-2026-11-27-2.md")) or ""
    )


def test_journal_append_has_no_time_or_source_line(tmp_path):
    """PLAN 3.13.5：日记正文全由她自己写，插件不再加时间 + 来源行。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    moment = _local(2026, 11, 27, 20, 0)
    report = run(store.write_journal("今天修好了 bug", now=moment))
    assert report.ok
    body = pkg_memstore.parse_memory(run(store.read(report.file))).body
    assert "今天修好了 bug" in body
    assert not re.search(r"^\d{2}:\d{2} .+（(群聊|私聊)）$", body, re.M)


def test_concurrent_journal_writes_do_not_overwrite_each_other(tmp_path, monkeypatch):
    """两个会话同时写同一个机器人的日记：只有一个当天文件，两条都在。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    original_headers = store.headers

    def slow_headers():
        # 让两个任务都进入"查当天文件"的窗口，没有专用锁时都会新建同一篇
        time.sleep(0.05)
        return original_headers()

    monkeypatch.setattr(store, "headers", slow_headers)

    async def both():
        await asyncio.gather(
            store.write_journal("来自会话甲", now=NOW),
            store.write_journal("来自会话乙", now=NOW),
        )

    run(both())
    names = [name for name in store.list_files() if name.startswith("journal-")]
    assert names == [f"journal-{_day_of(NOW)}.md"]
    content = run(store.read(names[0]))
    assert "来自会话甲" in content and "来自会话乙" in content


def test_journal_append_is_not_silently_truncated(tmp_path):
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    report = run(store.write_journal("甲" * 2980, now=NOW))
    assert report.ok
    before = run(store.read(report.file))
    over = run(store.write_journal("乙" * 20, now=NOW + 1))
    assert not over.ok
    assert "超过 3000" in over.message
    assert run(store.read(report.file)) == before


def test_person_file_name_is_case_insensitive():
    assert pkg_memstore.is_person_file("USER-123.md")
    assert pkg_memstore.is_person_file("user-123.MD")
    assert pkg_memstore.is_person_file("User-123.md")


def test_person_file_name_accepts_non_numeric_platform_ids():
    """PLAN 3.10.2 说的是平台 ID：Slack 之类平台的 ID 带字母也认。"""
    assert pkg_memstore.is_person_file("user-U0123ABC.md")
    assert pkg_memstore.is_person_file("user-U0123ABC-games.md")
    assert pkg_memstore.is_primary_person_file("user-U0123ABC.md")
    assert pkg_memstore.person_id("user-U0123ABC.md") == "U0123ABC"
    # 不合规的 user- 写法仍按这个人的档案执行所有权规则
    assert pkg_memstore.person_owner("user-123-Games.md") == "123"
    assert pkg_memstore.person_owner("user-U0123ABC-work_notes.md") == "U0123ABC"
    assert pkg_memstore.person_owner("notes.md") == ""


def test_person_file_name_accepts_lowercase_topics_only():
    assert pkg_memstore.is_person_file("user-123-games.md")
    assert pkg_memstore.is_person_file("user-123-games-2026.md")
    assert not pkg_memstore.is_person_file("user-123-Games.md")
    assert not pkg_memstore.is_person_file("user-123-工作.md")
    assert not pkg_memstore.is_person_file("user-123-.md")
    assert not pkg_memstore.is_person_file("user-123--games.md")
    assert pkg_memstore.is_primary_person_file("user-123.md")
    assert not pkg_memstore.is_primary_person_file("user-123-games.md")
    assert pkg_memstore.person_id("user-123-games.md") == "123"
    assert pkg_memstore.person_id("user-123.md") == "123"
    assert pkg_memstore.person_id("someone.md") == ""
    # 未知类型按笔记处理；人物档案由文件名决定
    assert pkg_memstore.effective_type("note.md", "legacy") == "note"
    assert pkg_memstore.effective_type("user-123-games.md", "legacy") == "person"
    assert pkg_memstore.effective_type("user-123.md", "journal") == "person"