"""三层记忆的目录、写入、历史/回收站与日记落篇规则。"""

from __future__ import annotations

import asyncio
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
    """本地时区的可控时钟；跨零点、时段边界都用它构造。"""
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


def test_journal_cross_midnight_opens_next_day_file(tmp_path):
    """跨过零点就写新一天的文件，不再接着昨天那一篇写（PLAN 3.13.5）。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    before = _local(2026, 11, 27, 23, 50)
    after = _local(2026, 11, 28, 0, 10)
    first = run(store.write_journal("睡前写一段", now=before))
    second = run(store.write_journal("零点以后补一段", now=after))
    assert first.file == "journal-2026-11-27.md"
    assert second.ok and second.new
    assert second.file == "journal-2026-11-28.md"
    yesterday = run(store.read(first.file))
    today = run(store.read(second.file))
    assert yesterday.count("## 2026-11-27") == 1
    assert "零点以后补一段" not in yesterday
    assert today.count("## 2026-11-28") == 1
    assert "零点以后补一段" in today and "睡前写一段" not in today


def test_journal_full_file_opens_period_suffixed_file(tmp_path):
    """当天这一篇写满 3000 字时按时段另开一篇，而不是撑过上限。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    morning = _local(2026, 11, 27, 9, 0)
    first = run(store.write_journal("a" * 2000, now=morning))
    assert first.ok and first.file == "journal-2026-11-27.md"
    # 再写 2000 字会让正文超过 3000，另开一篇；此时是上午
    second = run(store.write_journal("b" * 2000, now=morning + 600))
    assert second.ok and second.new
    assert second.file == "journal-2026-11-27-morning.md"
    # 这一篇还有空间，就接着写它
    third = run(store.write_journal("新的流水", now=morning + 1200))
    assert third.ok and not third.new
    assert third.file == second.file


def test_journal_same_period_full_adds_serial(tmp_path):
    """同一时段又写满，按时段加序号；不回到更早的篇里。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    morning = _local(2026, 11, 27, 9, 0)
    run(store.write_journal("a" * 2000, now=morning))
    run(store.write_journal("b" * 2000, now=morning + 600))
    third = run(store.write_journal("c" * 2000, now=morning + 1200))
    assert third.ok and third.new
    assert third.file == "journal-2026-11-27-morning-2.md"
    # 序号篇没写满时继续写它，而不是再开一篇
    fourth = run(store.write_journal("补一句", now=morning + 1800))
    assert fourth.ok and not fourth.new
    assert fourth.file == third.file


def test_journal_uses_configured_timezone_for_date_and_period(tmp_path):
    """日期与时段按传入的时区算：UTC 17:30 在 +8 时区已是第二天凌晨。"""
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    first_moment = datetime(2026, 11, 27, 17, 30, tzinfo=timezone.utc).timestamp()
    first = run(
        store.write_journal("a" * 2000, now=first_moment, tz=tz)
    )
    assert first.file == "journal-2026-11-28.md"
    second_moment = datetime(2026, 11, 27, 17, 40, tzinfo=timezone.utc).timestamp()
    second = run(
        store.write_journal("b" * 2000, now=second_moment, tz=tz)
    )
    assert second.ok and second.new
    assert second.file == "journal-2026-11-28-night.md"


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


def test_journal_full_base_opens_period_file(tmp_path):
    """当天无后缀那篇已经写满时，按开篇时段另开一篇。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    moment = _local(2026, 11, 27, 20, 0)
    run(
        store.write(
            "journal-2026-11-27.md",
            thing("journal-2026-11-27", body="x" * 4000, mem_type="journal"),
            now=moment,
        )
    )
    report = run(store.write_journal("新的一篇", now=moment))
    assert report.ok and report.new
    assert report.file == "journal-2026-11-27-evening.md"


def test_journal_appends_to_legacy_numbered_file(tmp_path):
    """旧版同一天写满留下的 journal-<日期>-N.md 仍是当天最新一篇。"""
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    moment = _local(2026, 11, 27, 20, 0)
    run(
        store.write(
            "journal-2026-11-27.md",
            thing("journal-2026-11-27", body="## 2026-11-27\n\n第一篇", mem_type="journal"),
            now=moment,
        )
    )
    run(
        store.write(
            "journal-2026-11-27-2.md",
            thing("journal-2026-11-27-2", body="## 2026-11-27\n\n第二篇", mem_type="journal"),
            now=moment + 60,
        )
    )
    report = run(store.write_journal("第三篇", now=moment + 120))
    assert report.ok and not report.new
    assert report.file == "journal-2026-11-27-2.md"
    content = run(store.read("journal-2026-11-27-2.md"))
    assert "第二篇" in content and "第三篇" in content


def test_journal_is_folded_in_index(tmp_path):
    date = _day_of(NOW)
    store = pkg_memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    run(store.write("note.md", thing("note", body="普通记忆")))
    run(store.write_journal("第一篇", now=NOW))
    snapshot = run(store.load_index())
    assert "note.md" in snapshot.text
    assert "篇" in snapshot.text
    journal_lines = [
        line for line in snapshot.text.splitlines() if "journal-" in line
    ]
    assert len(journal_lines) <= 2
    assert "不自动召回" in snapshot.text
    assert pkg_journal.is_journal_name(f"journal-{date}.md")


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
    report = run(store.write_journal("甲" * 3000, now=NOW))
    assert report.ok
    body = pkg_memstore.parse_memory(run(store.read(report.file))).body
    assert len(body) >= 3000
    over = run(
        store.write_journal(
            "乙" * (pkg_memstore.MAX_JOURNAL_APPEND_CHARS + 1), now=NOW + 1
        )
    )
    assert not over.ok
    assert "上限" in over.message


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
