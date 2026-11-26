"""按日期拆分多天混写日记（PLAN 3.13.5）。

只用合成数据；重点验证默认试运行、--apply 才写、每天一篇、原文件进
回收站、目标冲突不覆盖、开头正文不丢。
"""

from __future__ import annotations

from support import pkg_memstore, run

from scripts import split_journal_by_day


def seed(tmp_path, files, scope="notebook", platform="Bot-A"):
    """在临时数据目录里造一个作用域；返回 (store, 文件名 -> 原文)。"""
    store_root = pkg_memstore.MemoryStore(tmp_path / "memories")
    if scope == "notebook":
        store = store_root.notebook_scope(platform)
    else:
        store = store_root.whisper_scope(platform)
    originals = {}
    for name, body in files.items():
        content = pkg_memstore.compose_memory(
            name[: -len(".md")], f"{name} 的流水", "journal", body
        )
        report = run(store.write(name, content))
        assert report.ok, report.message
        # 写入会自动补 created/updated，比较时以落盘后的原文为准
        originals[name] = run(store.read(name))
    return store, originals


MULTI_DAY = (
    "## 2026-11-01\n\n第一天的事。\n\n"
    "## 2026-11-02\n\n第二天的事。"
)


def test_dry_run_writes_nothing(tmp_path):
    store, originals = seed(tmp_path, {"journal-2026-11-01.md": MULTI_DAY})
    code = split_journal_by_day.main(["--data-dir", str(tmp_path)])
    assert code == 0
    assert run(store.read("journal-2026-11-01.md")) == originals["journal-2026-11-01.md"]
    assert "journal-2026-11-02.md" not in store.list_files()
    assert store.trash_entries() == []


def test_apply_splits_each_day_and_trashes_original(tmp_path):
    store, originals = seed(tmp_path, {"journal-2026-11-01.md": MULTI_DAY})
    code = split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 0
    files = store.list_files()
    assert "journal-2026-11-01.md" in files
    assert "journal-2026-11-02.md" in files
    day1 = pkg_memstore.parse_memory(run(store.read("journal-2026-11-01.md"))).body
    day2 = pkg_memstore.parse_memory(run(store.read("journal-2026-11-02.md"))).body
    assert day1 == "## 2026-11-01\n\n第一天的事。"
    assert day2 == "## 2026-11-02\n\n第二天的事。"
    # 原文件（多天混写的那一版）在回收站里，可以恢复
    entries = [item for item in store.trash_entries() if item.file == "journal-2026-11-01.md"]
    assert entries
    restored = store.read_trash(entries[0].entry)
    assert "第一天的事" in restored and "第二天的事" in restored
    assert restored == originals["journal-2026-11-01.md"]


def test_apply_keeps_preamble_in_earliest_day(tmp_path):
    body = "这是没有日期标题的开头。\n\n" + MULTI_DAY
    store, _originals = seed(tmp_path, {"journal-2026-11-01.md": body})
    code = split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 0
    day1 = run(store.read("journal-2026-11-01.md"))
    assert day1.index("## 2026-11-01") < day1.index("这是没有日期标题的开头。")
    assert "这是没有日期标题的开头。" in day1
    assert "第一天的事。" in day1
    assert "第二天的事。" not in day1


def test_conflict_with_existing_day_file_skips_whole_journal(tmp_path):
    body = "## 2026-11-01\n\n第一天。\n\n## 2026-11-02\n\n第二天。"
    store, originals = seed(
        tmp_path,
        {
            "journal-2026-11-05.md": body,
            "journal-2026-11-01.md": "## 2026-11-01\n\n已经拆好的。",
        },
    )
    logs = []
    code = split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    # main 用默认 log=print；这里再跑一次带日志的入口确认冲突被报出来
    code_with_log = run(
        split_journal_by_day.run(tmp_path, True, log=logs.append)
    )
    assert code == 1 and code_with_log == 1
    assert any("目标已存在" in line for line in logs)
    # 冲突时不写任何目标，也不动原文件
    assert run(store.read("journal-2026-11-05.md")) == originals["journal-2026-11-05.md"]
    assert "journal-2026-11-02.md" not in store.list_files()
    assert run(store.read("journal-2026-11-01.md")) == originals["journal-2026-11-01.md"]


def test_single_day_journal_is_untouched(tmp_path):
    body = "## 2026-11-01\n\n只有一天。"
    store, originals = seed(tmp_path, {"journal-2026-11-01.md": body})
    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0
    assert run(store.read("journal-2026-11-01.md")) == originals["journal-2026-11-01.md"]
    assert store.trash_entries() == []


def test_whisper_scope_is_included(tmp_path):
    body = "## 2026-11-03\n\n悄悄话第一天。\n\n## 2026-11-04\n\n悄悄话第二天。"
    store, _originals = seed(
        tmp_path,
        {"journal-2026-11-03.md": body},
        scope="whisper",
        platform="Bot-A:FriendMessage:1",
    )
    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0
    files = store.list_files()
    assert "journal-2026-11-03.md" in files and "journal-2026-11-04.md" in files
    day1 = run(store.read("journal-2026-11-03.md"))
    day2 = run(store.read("journal-2026-11-04.md"))
    assert "悄悄话第一天。" in day1 and "悄悄话第二天。" not in day1
    assert "悄悄话第二天。" in day2


def test_second_run_is_noop(tmp_path):
    store, originals = seed(tmp_path, {"journal-2026-11-01.md": MULTI_DAY})
    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0
    trash_count = len(store.trash_entries())
    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0
    assert len(store.trash_entries()) == trash_count
    assert "journal-2026-11-02.md" in store.list_files()
