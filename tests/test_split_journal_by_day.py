"""按日期拆分多天混写日记（PLAN 3.13.5）。

只用合成数据；重点验证默认试运行、--apply 才写、每天一篇、原文件进
回收站、目标冲突不覆盖、开头正文不丢。
"""

from __future__ import annotations

from support import pkg_memstore, run, thing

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
        report = run(store.write(name, content, enforce_limits=False))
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


def test_overlapping_sources_do_not_silently_overwrite(tmp_path):
    """两个多天文件含同一天时，后一个整篇跳过，不覆盖先写出的单日文件。"""
    store, _originals = seed(
        tmp_path,
        {
            "journal-2026-11-05.md": (
                "## 2026-11-01\n\nA的第一天。\n\n"
                "## 2026-11-02\n\nA的第二天。"
            ),
            "journal-2026-11-06.md": (
                "## 2026-11-02\n\nB的第二天。\n\n"
                "## 2026-11-03\n\nB的第三天。"
            ),
        },
    )
    code = split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 1
    day2 = run(store.read("journal-2026-11-02.md"))
    assert "A的第二天" in day2
    assert "B的第二天" not in day2
    # 冲突的那篇原文件保留，等人工处理
    assert "journal-2026-11-06.md" in store.list_files()
    assert "B的第二天" in run(store.read("journal-2026-11-06.md"))


def test_partial_failure_rolls_back_and_can_rerun(tmp_path, monkeypatch):
    """部分目标写失败时回滚本次已写文件，修好后重跑不会卡在“目标已存在”。"""
    body = (
        "## 2026-11-01\n\n第一天。\n\n"
        "## 2026-11-02\n\n第二天。\n\n"
        "## 2026-11-03\n\n第三天。"
    )
    store, originals = seed(tmp_path, {"journal-2026-11-01.md": body})
    # 脚本从顶层 core 包导入，和 support 里的测试包是两个模块实例；
    # 这里必须 patch 脚本实际用的那个 ScopeStore。
    from core import memstore as core_memstore

    original_write = core_memstore.ScopeStore.write
    state = {"fail": True}

    async def flaky_write(self, name, content, **kwargs):
        if state["fail"] and name == "journal-2026-11-03.md":
            return core_memstore.WriteReport(False, "模拟磁盘错误")
        return await original_write(self, name, content, **kwargs)

    monkeypatch.setattr(core_memstore.ScopeStore, "write", flaky_write)
    logs = []
    assert run(split_journal_by_day.run(tmp_path, True, log=logs.append)) == 1
    assert any("模拟磁盘错误" in line for line in logs)
    # 回滚后源文件原样保留，已写的第二天目标也不在册
    assert run(store.read("journal-2026-11-01.md")) == originals["journal-2026-11-01.md"]
    assert "journal-2026-11-02.md" not in store.list_files()
    assert "journal-2026-11-03.md" not in store.list_files()

    state["fail"] = False
    logs.clear()
    assert run(split_journal_by_day.run(tmp_path, True, log=logs.append)) == 0
    files = store.list_files()
    assert "journal-2026-11-01.md" in files
    assert "journal-2026-11-02.md" in files
    assert "journal-2026-11-03.md" in files
    assert "第二天。" in run(store.read("journal-2026-11-02.md"))
    assert "第三天。" in run(store.read("journal-2026-11-03.md"))


def test_legacy_same_day_numbered_files_are_merged(tmp_path):
    """旧版同一天写满留下的 -2 文件合并回 base，保证每天只有一篇基础文件。"""
    store, _originals = seed(
        tmp_path,
        {
            "journal-2026-11-01.md": (
                "## 2026-11-01\n\n第一天。\n\n"
                "## 2026-11-02\n\n第二天。"
            ),
            "journal-2026-11-02-2.md": (
                "## 2026-11-02\n\n第二篇的另一段。"
            ),
        },
    )
    code = split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 0
    files = store.list_files()
    assert "journal-2026-11-02.md" in files
    assert "journal-2026-11-02-2.md" not in files
    merged = run(store.read("journal-2026-11-02.md"))
    assert "第二天。" in merged and "第二篇的另一段。" in merged
    trash = [item.file for item in store.trash_entries()]
    assert "journal-2026-11-02-2.md" in trash


def test_legacy_same_day_period_files_are_merged(tmp_path):
    """dev.1 到 dev.3 留下的时段分篇也合并回 journal-<日期>.md。"""
    store, _originals = seed(
        tmp_path,
        {
            "journal-2026-11-01.md": "## 2026-11-01\n\n早上的正文。",
            "journal-2026-11-01-morning.md": "## 2026-11-01\n\n上午的正文。",
            "journal-2026-11-01-night-2.md": "## 2026-11-01\n\n夜里补的正文。",
        },
    )
    code = split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 0
    files = store.list_files()
    assert "journal-2026-11-01.md" in files
    assert not [name for name in files if name.startswith("journal-2026-11-01-")]
    merged = run(store.read("journal-2026-11-01.md"))
    for text in ("早上的正文。", "上午的正文。", "夜里补的正文。"):
        assert text in merged
    trash = [item.file for item in store.trash_entries()]
    assert "journal-2026-11-01-morning.md" in trash
    assert "journal-2026-11-01-night-2.md" in trash


def test_split_output_has_no_period_suffix(tmp_path):
    body = "## 2026-11-01\n\n第一天。\n\n## 2026-11-02\n\n第二天。"
    store, _originals = seed(tmp_path, {"journal-2026-11-01.md": body})
    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0
    assert sorted(store.list_files()) == [
        "journal-2026-11-01.md",
        "journal-2026-11-02.md",
    ]


def test_code_block_date_heading_is_not_split(tmp_path):
    """代码块里的日期行不是分界，脚本不会把围栏劈到两个文件。"""
    body = (
        "## 2026-11-01\n\n"
        "```\n## 2026-11-02\n```\n\n"
        "## 2026-11-03\n\n第三天。"
    )
    store, _originals = seed(tmp_path, {"journal-2026-11-01.md": body})
    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0
    assert "journal-2026-11-02.md" not in store.list_files()
    day1 = run(store.read("journal-2026-11-01.md"))
    day3 = run(store.read("journal-2026-11-03.md"))
    assert day1.count("```") == 2 and "## 2026-11-02" in day1
    assert "第三天。" in day3


def test_same_name_target_failure_restores_source(tmp_path, monkeypatch):
    """原文件已经进回收站、同名单日文件又写失败时，把原文件写回来。"""
    body = "## 2026-11-01\n\n第一天。\n\n## 2026-11-02\n\n第二天。"
    store, originals = seed(tmp_path, {"journal-2026-11-01.md": body})
    from core import memstore as core_memstore

    original_write = core_memstore.ScopeStore.write
    state = {"fail": True}

    async def flaky_write(self, name, content, **kwargs):
        if state["fail"] and name == "journal-2026-11-01.md":
            state["fail"] = False
            return core_memstore.WriteReport(False, "模拟单日文件写入失败")
        return await original_write(self, name, content, **kwargs)

    monkeypatch.setattr(core_memstore.ScopeStore, "write", flaky_write)
    logs = []
    assert run(split_journal_by_day.run(tmp_path, True, log=logs.append)) == 1
    # 原文件被写回来了，第二天目标也回滚了
    assert run(store.read("journal-2026-11-01.md")) == originals["journal-2026-11-01.md"]
    assert "journal-2026-11-02.md" not in store.list_files()

    assert run(split_journal_by_day.run(tmp_path, True, log=logs.append)) == 0
    assert "journal-2026-11-01.md" in store.list_files()
    assert "journal-2026-11-02.md" in store.list_files()


def test_pending_target_recovers_after_interrupted_apply(tmp_path):
    """删源之后、写同名单日文件之前中断：下次运行从临时文件补完。"""
    store, originals = seed(tmp_path, {"journal-2026-11-01.md": MULTI_DAY})
    source = "journal-2026-11-01.md"
    doc = pkg_memstore.parse_memory(originals[source])
    day1_body = "## 2026-11-01\n\n第一天的事。"
    day2_body = "## 2026-11-02\n\n第二天的事。"
    # 模拟上次已经写完第二天、暂存了第一天、并把源文件移进回收站后被杀
    run(
        store.write(
            "journal-2026-11-02.md",
            split_journal_by_day._day_content(doc, "2026-11-02", day2_body),
        )
    )
    pending = split_journal_by_day._pending_name(source)
    run(
        store.write(
            pending,
            split_journal_by_day._day_content(doc, "2026-11-01", day1_body),
        )
    )
    run(store.delete(source, actor="test"))

    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0

    assert pending not in store.list_files()
    assert pkg_memstore.parse_memory(run(store.read(source))).body == day1_body
    assert (
        pkg_memstore.parse_memory(run(store.read("journal-2026-11-02.md"))).body
        == day2_body
    )
    assert [item.file for item in store.trash_entries()].count(source) == 1


def test_stale_pending_file_is_discarded_when_source_still_exists(tmp_path):
    """临时文件已写下但源文件还在：以源文件为准，丢掉临时文件再正常拆分。"""
    store, _originals = seed(tmp_path, {"journal-2026-11-01.md": MULTI_DAY})
    source = "journal-2026-11-01.md"
    pending = split_journal_by_day._pending_name(source)
    run(store.write(pending, thing("pending", body="## 2026-11-01\n\n临时")))

    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0

    assert pending not in store.list_files()
    assert "第二天的事。" in run(store.read("journal-2026-11-02.md"))


def test_migration_script_is_not_limited_by_journal_size(tmp_path):
    """一次性迁移脚本不受 3000 字上限限制（PLAN 3.13.5）。"""
    big = "字" * 3200
    body = f"## 2026-11-01\n\n{big}\n\n## 2026-11-02\n\n第二天。"
    store, _originals = seed(tmp_path, {"journal-2026-11-01.md": body})
    assert split_journal_by_day.main(
        ["--data-dir", str(tmp_path), "--apply"]
    ) == 0
    day1 = pkg_memstore.parse_memory(run(store.read("journal-2026-11-01.md"))).body
    assert len(day1) > 3000
    assert big in day1
