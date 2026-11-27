"""journal 日记：判定规则、索引折叠与召回排除。"""

import asyncio
import time
from pathlib import Path

from core import consolidate, index_view, injection, journal, memstore, prompts, recall
from core.memstore import (
    INDEX_FILENAME,
    MemoryHeader,
    ScopeStore,
    _truncate_index,
    format_index_line,
)
from core.recall import Candidate


def run(coro):
    return asyncio.run(coro)


def memory_md(
    name: str, description: str, mem_type: str = "note", body: str = "正文。"
) -> str:
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "metadata:\n"
        f"  type: {mem_type}\n"
        "---\n\n"
        f"{body}\n"
    )


def header(file: str, description: str = "", mem_type: str = "person") -> MemoryHeader:
    text = (
        f"---\nname: {file[:-3]}\ndescription: {description}\n---\n\n{description}"
    ).lower()
    return MemoryHeader(
        file=file,
        name=file[:-3],
        description=description,
        type=mem_type,
        mtime=1_800_000_000.0,
        size=len(text),
        text=text,
    )


def cand(
    file: str, description: str = "", mem_type: str = "person", scope: str = "session"
) -> Candidate:
    return Candidate(scope, header(file, description, mem_type))


# ---------------------------------------------------------------- 判定规则


def test_is_journal_by_type_and_filename():
    # frontmatter 的 type 是 journal：文件名随意
    assert journal.is_journal("notes.md", "journal")
    assert journal.is_journal("notes.md", "JOURNAL")
    # 文件名带日期：即使 frontmatter 写着别的类型也按日记处理
    assert journal.is_journal("journal-2026-11-03.md", "note")
    assert journal.is_journal("journal-2026-10-15.md")
    assert journal.is_journal_name("journal-2026-11-03.md")
    # 只有日期在这个位置才算，普通名字里出现 journal 不算
    assert not journal.is_journal("plan-journal-log.md", "note")
    assert not journal.is_journal("journal-summary.md", "note")
    assert not journal.is_journal("journal-2026-11-3.md", "note")


def test_journal_date_from_filename():
    assert journal.journal_date("journal-2026-11-03.md") == "2026-11-03"
    assert journal.journal_date("journal-2026-10-15.md") == "2026-10-15"
    assert journal.journal_date("notes.md") == ""


# ---------------------------------------------------------------- 索引折叠


def test_fold_moves_journals_to_end_and_keeps_non_journal_order():
    lines = [
        "# 分组标题",
        "- [journal-2026-10-15](journal-2026-10-15.md) — 旧日志",
        "- [alpha](alpha.md) — 甲",
        "- [journal-2026-11-02](journal-2026-11-02.md) — 次新日志",
        "- [beta](beta.md) — 乙",
        "",
        "- [journal-2026-11-03](journal-2026-11-03.md) — 新日志",
    ]
    entries = [
        journal.JournalEntry("journal-2026-11-03.md", "新日志"),
        journal.JournalEntry("journal-2026-11-02.md", "次新日志"),
        journal.JournalEntry("journal-2026-10-15.md", "旧日志"),
    ]
    folded = journal.fold_index(lines, entries)
    assert folded == [
        "# 分组标题",
        "- [alpha](alpha.md) — 甲",
        "- [beta](beta.md) — 乙",
        "",
        "- [journal-2026-11-03](journal-2026-11-03.md) — 新日志（2026-11-03）",
        "- [journal-2026-11-02](journal-2026-11-02.md) — 次新日志（2026-11-02）",
        "- 日记共 3 篇（2026-10-15 ~ 2026-11-03），不自动召回；"
        "按日期用 memory_read 读日记文件，或用 memory_search 搜",
    ]
    # 重复折叠结果不变（每次索引同步都会跑一遍）
    assert journal.fold_index(folded, entries) == folded


def test_fold_removes_stale_block_when_no_journals_left():
    lines = [
        "- [alpha](alpha.md) — 甲",
        "- [journal-2026-11-03](journal-2026-11-03.md) — 新日志",
        "- 日记共 1 篇（2026-11-03），不自动召回；按日期用 memory_read 读 journal-<日期>.md，或用 memory_search 搜",
    ]
    assert journal.fold_index(lines, []) == ["- [alpha](alpha.md) — 甲"]


def test_store_sync_folds_legacy_index_without_losing_non_journal(tmp_path):
    store = ScopeStore(tmp_path)
    (tmp_path / "alpha.md").write_text(memory_md("alpha", "甲"), "utf-8")
    (tmp_path / "beta.md").write_text(memory_md("beta", "乙"), "utf-8")
    (tmp_path / "journal-2026-10-15.md").write_text(
        memory_md("journal-2026-10-15", "旧日志"), "utf-8"
    )
    (tmp_path / "journal-2026-11-02.md").write_text(
        memory_md("journal-2026-11-02", "次新日志", "journal"), "utf-8"
    )
    (tmp_path / "journal-2026-11-03.md").write_text(
        memory_md("journal-2026-11-03", "新日志"), "utf-8"
    )
    old_index = (
        "# 分组标题\n"
        "- [journal-2026-10-15](journal-2026-10-15.md) — 旧日志\n"
        "- [alpha](alpha.md) — 旧钩子\n"
        "- [beta](beta.md) — 乙\n"
        "\n"
        "- [journal-2026-11-03](journal-2026-11-03.md) — 新日志\n"
        "- [journal-2026-11-02](journal-2026-11-02.md) — 次新日志\n"
    )
    (tmp_path / INDEX_FILENAME).write_text(old_index, "utf-8")

    # 升级后第一次同步：写一个普通记忆触发索引同步
    report = run(store.write("alpha.md", memory_md("alpha", "甲改")))
    assert report.ok
    lines = (tmp_path / INDEX_FILENAME).read_text("utf-8").splitlines()
    assert lines[:4] == [
        "# 分组标题",
        "- [alpha](alpha.md) — 甲改",
        "- [beta](beta.md) — 乙",
        "",
    ]
    assert lines[4:] == [
        "- [journal-2026-11-03](journal-2026-11-03.md) — 新日志（2026-11-03）",
        "- [journal-2026-11-02](journal-2026-11-02.md) — 次新日志（2026-11-02）",
        "- 日记共 3 篇（2026-10-15 ~ 2026-11-03），不自动召回；"
        "按日期用 memory_read 读日记文件，或用 memory_search 搜",
    ]
    # 日志没有独占行，也不算索引缺行
    assert store.index_report().missing == []

    # 再同步一次（写 beta）仍然保持同样顺序，折叠幂等
    run(store.write("beta.md", memory_md("beta", "乙改")))
    again = (tmp_path / INDEX_FILENAME).read_text("utf-8").splitlines()
    assert again == [
        "# 分组标题",
        "- [alpha](alpha.md) — 甲改",
        "- [beta](beta.md) — 乙改",
        "",
        *lines[4:],
    ]


def test_journal_write_keeps_only_recent_two_lines(tmp_path):
    store = ScopeStore(tmp_path)
    for day in ("01", "02", "03", "04"):
        name = f"journal-2026-11-{day}"
        run(store.write(f"{name}.md", memory_md(name, f"{day} 的日志")))
    lines = (tmp_path / INDEX_FILENAME).read_text("utf-8").splitlines()
    assert len(lines) == 3
    assert lines[0] == "- [journal-2026-11-04](journal-2026-11-04.md) — 04 的日志（2026-11-04）"
    assert lines[1] == "- [journal-2026-11-03](journal-2026-11-03.md) — 03 的日志（2026-11-03）"
    assert lines[2].startswith("- 日记共 4 篇（2026-11-01 ~ 2026-11-04），不自动召回")
    assert "journal-2026-11-02" not in "\n".join(lines)


def test_rebuild_index_folds_journals(tmp_path):
    store = ScopeStore(tmp_path)
    (tmp_path / "alpha.md").write_text(memory_md("alpha", "甲"), "utf-8")
    (tmp_path / "journal-2026-11-03.md").write_text(
        memory_md("journal-2026-11-03", "日志"), "utf-8"
    )
    (tmp_path / INDEX_FILENAME).write_text(
        "- [journal-2026-11-03](journal-2026-11-03.md) — 日志\n- [alpha](alpha.md) — 甲\n",
        "utf-8",
    )
    assert run(store.rebuild_index()) == 2
    lines = (tmp_path / INDEX_FILENAME).read_text("utf-8").splitlines()
    assert lines[0] == "- [alpha](alpha.md) — 甲"
    assert lines[1] == "- [journal-2026-11-03](journal-2026-11-03.md) — 日志（2026-11-03）"
    assert lines[2].startswith("- 日记共 1 篇（2026-11-03）")


def test_delete_forget_restore_update_journal_block(tmp_path):
    store = ScopeStore(tmp_path)
    for day in (1, 2, 3):
        name = f"journal-2026-11-0{day}"
        run(store.write(f"{name}.md", memory_md(name, f"{day} 的日志")))

    def index_lines():
        return (tmp_path / INDEX_FILENAME).read_text("utf-8").splitlines()

    assert index_lines()[0].startswith("- [journal-2026-11-03]")
    assert index_lines()[-1].startswith("- 日记共 3 篇")

    run(store.delete("journal-2026-11-03.md"))
    lines = index_lines()
    assert lines[0].startswith("- [journal-2026-11-02]")
    assert lines[1].startswith("- [journal-2026-11-01]")
    assert lines[2].startswith("- 日记共 2 篇（2026-11-01 ~ 2026-11-02）")

    run(store.forget("journal-2026-11-02.md"))
    lines = index_lines()
    assert lines[0].startswith("- [journal-2026-11-01]")
    assert lines[1].startswith("- 日记共 1 篇（2026-11-01）")

    run(store.restore("journal-2026-11-02.md"))
    lines = index_lines()
    assert lines[0].startswith("- [journal-2026-11-02]")
    assert lines[1].startswith("- [journal-2026-11-01]")
    assert lines[2].startswith("- 日记共 2 篇")


def test_index_report_flags_missing_or_stale_journal_block(tmp_path):
    store = ScopeStore(tmp_path)
    run(store.write("alpha.md", memory_md("alpha", "甲")))
    run(store.write("journal-2026-11-03.md", memory_md("journal-2026-11-03", "日志")))
    assert store.index_report().missing == []
    index_path = tmp_path / INDEX_FILENAME

    # 折叠块被手工删掉：日志应在体检里报出来
    index_path.write_text("- [alpha](alpha.md) — 甲\n", "utf-8")
    assert store.index_report().missing == ["journal-2026-11-03.md"]

    run(store.rebuild_index())
    assert store.index_report().missing == []

    # 折叠块过期（汇总行对不上）：同样报缺行，提示重建
    lines = index_path.read_text("utf-8").splitlines()
    lines[-1] = (
        "- 日记共 9 篇（2026-11-03），不自动召回；"
        "按日期用 memory_read 读 journal-<日期>.md，或用 memory_search 搜"
    )
    index_path.write_text("\n".join(lines) + "\n", "utf-8")
    assert store.index_report().missing == ["journal-2026-11-03.md"]


def test_index_report_recognizes_type_only_journal_block(tmp_path):
    store = ScopeStore(tmp_path)
    run(store.write("alpha.md", memory_md("alpha", "甲")))
    run(store.write("notes.md", memory_md("notes", "随手日志", "journal")))
    index_path = tmp_path / INDEX_FILENAME
    assert store.index_report().missing == []
    index_path.write_text("- [alpha](alpha.md) — 甲\n", "utf-8")
    assert store.index_report().missing == ["notes.md"]


def test_journal_is_searchable(tmp_path):
    store = ScopeStore(tmp_path)
    run(
        store.write(
            "journal-2026-11-03.md",
            memory_md("journal-2026-11-03", "日志", body="今天去开黑，输了两把。"),
        )
    )
    results = run(store.search("开黑"))
    assert len(results) == 1
    assert results[0].startswith("journal-2026-11-03.md: ")


def test_non_date_journal_can_be_recent(tmp_path):
    """type: journal 但文件名不带日期时，按最近修改参与最近两篇与汇总区间。"""
    entries = [
        journal.JournalEntry(
            "journal-2026-01-01.md",
            "元旦",
            "2026-01-01",
            time.mktime((2026, 1, 1, 12, 0, 0, 0, 0, -1)),
        ),
        journal.JournalEntry(
            "journal-2026-01-02.md",
            "第二天",
            "2026-01-02",
            time.mktime((2026, 1, 2, 12, 0, 0, 0, 0, -1)),
        ),
        journal.JournalEntry(
            "notes.md",
            "随手日志",
            "",
            time.mktime((2026, 3, 5, 12, 0, 0, 0, 0, -1)),
        ),
    ]
    block = journal.build_block(entries)
    assert block[0].startswith("- [notes](notes.md)")
    assert block[1].startswith("- [journal-2026-01-02]")
    assert "（2026-01-01 ~ 2026-03-05）" in block[2]


def test_undated_journal_orders_by_updated():
    """无日期的 type:journal 不能因为 date 为空就永远排在带日期日志之后。"""
    block = journal.build_block(
        [
            journal.JournalEntry("journal-2026-01-01.md", "元旦", "2026-01-01", 100.0),
            journal.JournalEntry("journal-2026-01-02.md", "第二天", "2026-01-02", 200.0),
            journal.JournalEntry("notes.md", "随手日志", "", 900.0),
        ]
    )
    assert block[0].startswith("- [notes](notes.md)")
    assert block[1].startswith("- [journal-2026-01-02]")


def test_load_index_truncates_type_only_journal_block(tmp_path, monkeypatch):
    monkeypatch.setattr(memstore, "INDEX_MAX_LINES", 200)
    store = ScopeStore(tmp_path)
    (tmp_path / "notes.md").write_text(
        memory_md("notes", "随手日志", "journal"), "utf-8"
    )
    normal = [format_index_line(f"m{i}.md", f"钩子{i}") for i in range(199)]
    block = journal.build_block([journal.JournalEntry("notes.md", "随手日志")])
    (tmp_path / INDEX_FILENAME).write_text(
        "\n".join(normal + block) + "\n", "utf-8"
    )
    snap = run(store.load_index())
    assert snap.truncated and snap.loaded_lines == 199
    assert "notes.md" not in snap.text
    assert "日记共" not in snap.text


# ---------------------------------------------------------------- 召回


def test_select_by_keywords_excludes_journals_even_when_forced():
    cands = [
        cand("journal-2026-11-03.md", "今天聊了开黑", "journal"),
        cand("notes.md", "开黑流水账", "journal"),
        cand("plan-game.md", "每周六晚上的开黑活动"),
    ]
    chosen = recall.select_by_keywords(
        cands, "开黑", ["journal-2026-11-03.md", "notes.md"], 5
    )
    assert [item.header.file for item in chosen] == ["plan-game.md"]



# ---------------------------------------------------------------- 截断


def _compact(lines: list[str]) -> list[str]:
    """注入视图里的紧凑行；MEMORY.md 本身仍是链接格式。"""
    return [index_view.compact_index_line(line) for line in lines]


def test_truncate_index_drops_whole_journal_block_first(monkeypatch):
    monkeypatch.setattr(memstore, "INDEX_MAX_LINES", 200)
    normal = [format_index_line(f"m{i}.md", f"钩子{i}") for i in range(198)]
    entries = [
        journal.JournalEntry(f"journal-2026-11-0{day}.md", f"{day} 的日志")
        for day in (1, 2, 3)
    ]
    block = journal.build_block(entries)
    raw = "\n".join(normal + block)
    snap = _truncate_index(raw)
    assert snap.truncated
    # 日志块要么完整显示，要么整块让位：不显示半截
    assert snap.loaded_lines == 198
    assert all(line in snap.text for line in _compact(normal))
    assert "journal-2026" not in snap.text
    assert "日记共" not in snap.text
    # 汇总行说 3 篇日志，条数按篇数而不是行数算
    assert "还有 3 条未加载" in snap.text


def test_truncate_index_drops_type_only_journal_block(monkeypatch):
    monkeypatch.setattr(memstore, "INDEX_MAX_LINES", 200)
    normal = [format_index_line(f"m{i}.md", f"钩子{i}") for i in range(199)]
    block = journal.build_block([journal.JournalEntry("notes.md", "日志")])
    raw = "\n".join(normal + block)
    # notes.md 不按文件名算日志，靠当前在册日志文件名集合认出来
    snap = _truncate_index(raw, {"notes.md"})
    assert snap.loaded_lines == 199
    assert "notes.md" not in snap.text
    assert "日记共" not in snap.text
    assert "还有 1 条未加载" in snap.text


def test_truncate_index_ignores_trailing_blank_lines(monkeypatch):
    monkeypatch.setattr(memstore, "INDEX_MAX_LINES", 6)
    normal = [format_index_line(f"m{i}.md", f"钩子{i}") for i in range(5)]
    block = journal.build_block(
        [
            journal.JournalEntry(f"journal-2026-11-0{day}.md", f"{day} 的日志")
            for day in (1, 2, 3)
        ]
    )
    raw = "\n".join(normal + block) + "\n\n"
    snap = _truncate_index(raw)
    assert snap.truncated
    assert snap.loaded_lines == 5
    assert all(line in snap.text for line in _compact(normal))
    assert "journal-2026" not in snap.text
    assert "日记共" not in snap.text


def test_truncate_index_drops_journal_block_under_byte_limit(monkeypatch):
    monkeypatch.setattr(memstore, "INDEX_MAX_LINES", 1000)
    normal = [format_index_line(f"m{i}.md", f"钩子{i}") for i in range(8)]
    block = journal.build_block(
        [
            journal.JournalEntry(f"journal-2026-11-0{day}.md", f"{day} 的日志")
            for day in (1, 2, 3)
        ]
    )
    normal_bytes = sum(
        len(line.encode("utf-8")) + 1 for line in _compact(normal)
    )
    note_bytes = len(index_view._drop_note(3).encode("utf-8")) + 1
    # 只够装正常行和"还有 N 条"说明，日志块一条都装不下
    monkeypatch.setattr(memstore, "INDEX_MAX_BYTES", normal_bytes + note_bytes)
    snap = _truncate_index("\n".join(normal + block))
    assert snap.truncated
    # 字节上限只允许装下第一条日志行：整块让位，不显示半截
    assert snap.loaded_lines == len(normal)
    assert all(line in snap.text for line in _compact(normal))
    assert "日记共" not in snap.text


def test_truncate_index_keeps_journal_block_when_it_fits():
    normal = [format_index_line(f"m{i}.md", f"钩子{i}") for i in range(3)]
    block = journal.build_block(
        [journal.JournalEntry("journal-2026-11-03.md", "日志")]
    )
    raw = "\n".join(normal + block)
    snap = _truncate_index(raw)
    assert not snap.truncated
    assert snap.text == "\n".join(_compact(normal + block))


# ---------------------------------------------------------------- 记忆规范


def test_chat_guidance_leaves_journal_rules_to_write_layer():
    """聊天规范不写日记文件名；写到哪一篇由 ScopeStore 决定。"""
    text = prompts.memory_guidance()
    assert "journal-<日期>.md" not in text


def test_consolidate_prompt_and_store_know_journal():
    from core import memstore

    assert journal.HARD_LIMIT == 3000
    assert "journal" in consolidate.CONSOLIDATE_PROMPT
    assert "整理不新建、不改写、不删除日记" in consolidate.CONSOLIDATE_PROMPT
    assert "journal-<日期>.md" in consolidate.CONSOLIDATE_PROMPT
    assert memstore.MEMORY_TYPES == ("person", "agreement", "note", "journal")


def test_management_page_offers_journal_type_only_in_notebook():
    page = Path(__file__).resolve().parent.parent / "pages" / "memory"
    expected = 'const TYPES = ["person", "agreement", "note", "journal"];'
    assert expected in (page / "memory.js").read_text("utf-8")
    assert expected in (page / "store.js").read_text("utf-8")
    source = (page / "memory.js").read_text("utf-8")
    # 悄悄话/留言板的类型下拉不列日记；小本本才列
    assert "r.scope === \"notebook\" ? TYPES.slice()" in source
    i18n_js = (page / "i18n.js").read_text("utf-8")
    assert '"type_journal": "日记"' in i18n_js
    assert '"typeHint_journal":' in i18n_js
    # 日记在文件列表里折叠成一组，不参与自动召回
    assert 't("journalGroup"' in (page / "memory.js").read_text("utf-8")


# ---------------------------------------------------------------- 索引折叠与体检


def test_load_index_folds_journal_lines_in_injection_view(tmp_path):
    """load_index 只读地折叠注入视图；磁盘上的索引文件保持原样。"""
    store = ScopeStore(tmp_path)
    a = memory_md("alpha", "甲", "note")
    b = memory_md("beta", "乙", "note")
    d1 = memory_md("journal-2026-11-01", "一号", "note")
    d2 = memory_md("journal-2026-11-02", "二号", "note")
    (tmp_path / "alpha.md").write_text(a, "utf-8")
    (tmp_path / "beta.md").write_text(b, "utf-8")
    (tmp_path / "journal-2026-11-01.md").write_text(d1, "utf-8")
    (tmp_path / "journal-2026-11-02.md").write_text(d2, "utf-8")
    legacy = [
        format_index_line("alpha.md", "甲"),
        format_index_line("journal-2026-11-01.md", "一号"),
        format_index_line("beta.md", "乙"),
        format_index_line("journal-2026-11-02.md", "二号"),
    ]
    (tmp_path / INDEX_FILENAME).write_text("\n".join(legacy) + "\n", "utf-8")

    snap = run(store.load_index())
    # 注入视图已经折叠：非日志保持原顺序，日志只在末尾块里出现
    assert snap.text.splitlines()[:2] == [
        index_view.compact_index_line(legacy[0]),
        index_view.compact_index_line(legacy[2]),
    ]
    assert "日记共 2 篇" in snap.text
    assert snap.text.count("journal-2026-11-01.md") == 1
    assert snap.text.count("journal-2026-11-02.md") == 1
    # load_index 只读：磁盘上仍是旧格式
    disk = (tmp_path / INDEX_FILENAME).read_text("utf-8")
    assert "- [journal-2026-11-01](journal-2026-11-01.md)" in disk
    assert "日记共" not in disk


def test_block_span_allows_manual_line_after_summary():
    """汇总行之后的手工行不影响索引体检识别日志块（与注入侧一致）。"""
    normal = [format_index_line("alpha.md", "甲")]
    entries = [
        journal.JournalEntry(f"journal-2026-11-0{day}.md", f"{day} 号")
        for day in (1, 2)
    ]
    lines = normal + journal.build_block(entries) + ["# 手工补充"]
    assert journal.block_span(lines, {e.name for e in entries}) == (1, 3)



# ---------------------------------------------------------------- 日界与一天一篇（PLAN 3.13.5）


def _at(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def test_journal_day_uses_day_start_boundary():
    """默认日界 5 点：23:00、00:30、04:59 都算前一天，05:00 才算新一天。"""
    cases = (
        (_at(2026, 11, 27, 23, 0), "2026-11-27"),
        (_at(2026, 11, 28, 0, 30), "2026-11-27"),
        (_at(2026, 11, 28, 4, 59), "2026-11-27"),
        (_at(2026, 11, 28, 5, 0), "2026-11-28"),
    )
    for moment, expected in cases:
        assert journal.journal_day(moment, 5).isoformat() == expected


def test_journal_day_start_zero_is_plain_calendar_date():
    assert journal.journal_day(_at(2026, 11, 28, 0, 30), 0).isoformat() == "2026-11-28"
    assert journal.journal_day(_at(2026, 11, 28, 4, 59), 0).isoformat() == "2026-11-28"
    assert journal.journal_day(_at(2026, 11, 28, 23, 59), 0).isoformat() == "2026-11-28"


def test_journal_day_uses_configured_timezone():
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    moment = datetime(2026, 11, 27, 17, 30, tzinfo=timezone.utc).timestamp()
    # UTC 17:30 = +8 的第二天 01:30，仍在日界 5 点之前
    assert journal.journal_day(moment, 5, tz).isoformat() == "2026-11-27"


def test_parse_hour_accepts_only_0_to_23_integers():
    for raw, expected in (
        (0, 0),
        (23, 23),
        ("5", 5),
        (5, 5),
    ):
        assert journal.parse_hour(raw, 7) == (expected, True)
    for raw in (-1, 24, 5.5, True, "abc", None, "  "):
        assert journal.parse_hour(raw, 7) == (7, False)


def test_reminder_due_follows_day_boundary_and_hour():
    """日界 5、提醒 22：22:00 到第二天 05:00 之间算这一天的提醒时段。"""
    assert not journal.reminder_due(_at(2026, 11, 27, 21, 59), 5, 22)
    assert journal.reminder_due(_at(2026, 11, 27, 22, 0), 5, 22)
    assert journal.reminder_due(_at(2026, 11, 28, 0, 30), 5, 22)
    assert journal.reminder_due(_at(2026, 11, 28, 4, 59), 5, 22)
    # 05:00 已经是新的一天，新一天的 22 点还没到
    assert not journal.reminder_due(_at(2026, 11, 28, 5, 0), 5, 22)


def test_reminder_time_wraps_when_hour_is_before_day_start():
    """日界 5、提醒 0 点：提醒在第二天 0 点；日界 0 时就是当天 22 点。"""
    day = journal.journal_day(_at(2026, 11, 27, 12, 0), 5)
    moment = journal.reminder_time(day, 5, 0)
    assert time.strftime("%Y-%m-%d %H:%M", time.localtime(moment)) == (
        "2026-11-28 00:00"
    )
    moment = journal.reminder_time(day, 0, 22)
    assert time.strftime("%Y-%m-%d %H:%M", time.localtime(moment)) == (
        "2026-11-27 22:00"
    )


def test_journal_soft_and_hard_limits():
    assert journal.SOFT_LIMIT == 2500 and journal.HARD_LIMIT == 3000
    assert journal.hard_limit_problem("字" * 3000) == ""
    problem = journal.hard_limit_problem("字" * 3001)
    assert "超过 3000" in problem and "精简" in problem
    assert journal.soft_limit_hint("字" * 2500) == ""
    hint = journal.soft_limit_hint("字" * 2501)
    assert "2500" in hint and "写短一点" in hint


def test_reminder_lines_name_only_notebook_and_private_notes():
    text = "\n".join(journal.reminder_lines())
    assert "今天还没写日记" in text
    assert "第一人称" in text and "不抄" in text
    assert "别人的私事不写进日记" in text
    assert "笔记" in text and "没开就不记" in text
    assert "self.md" in text and "没有就不写" in text


def test_is_journal_name_still_recognizes_legacy_suffixes():
    """旧数据的时段/序号后缀仍按日记认出来，方便读取与一次性拆分。"""
    for name in (
        "journal-2026-11-27.md",
        "journal-2026-11-27-morning.md",
        "journal-2026-11-27-morning-2.md",
        "journal-2026-11-27-2.md",
    ):
        assert journal.is_journal_name(name)
        assert journal.journal_date(name) == "2026-11-27"
    assert not journal.is_journal_name("journal-summary.md")


def test_split_days_keeps_text_and_merges_repeated_dates():
    text = (
        "开头的一段说明。\n\n"
        "## 2026-11-01\n\n第一天。\n\n"
        "## 2026-11-02\n\n第二天。\n\n"
        "## 2026-11-01\n\n又回到第一天。"
    )
    preamble, sections = journal.split_days(text)
    assert preamble == "开头的一段说明。"
    assert sections == [
        ("2026-11-01", "## 2026-11-01\n\n第一天。\n\n又回到第一天。"),
        ("2026-11-02", "## 2026-11-02\n\n第二天。"),
    ]


def test_split_days_without_headings():
    assert journal.split_days("没有日期标题的流水") == ("没有日期标题的流水", [])


def test_opening_block_lists_today_and_yesterday_journals():
    files = injection.journal_files_text(
        ["小本本/journal-2026-11-27.md"],
        ["小本本/journal-2026-11-26.md"],
    )
    block = injection.build_opening_block(
        "", "", "", [], journal_files=files
    )
    assert block is not None
    assert "# 日记文件" in block
    assert "今天：小本本/journal-2026-11-27.md" in block
    assert "昨天：小本本/journal-2026-11-26.md" in block
    assert injection.journal_files_text([], []) == ""


def test_split_days_ignores_date_headings_in_code_fences():
    text = (
        "## 2026-11-01\n\n"
        "```\n## 2026-11-02\n```\n\n"
        "## 2026-11-03\n\n第三天。"
    )
    preamble, sections = journal.split_days(text)
    assert preamble == ""
    assert [date for date, _body in sections] == ["2026-11-01", "2026-11-03"]
    assert "## 2026-11-02" in sections[0][1]
    # 围栏成对留在同一天里，不会被日期行劈开
    assert sections[0][1].count("```") == 2
    assert "```" not in sections[1][1]


def test_split_days_accepts_non_padded_and_annotated_headings():
    text = (
        "## 2026-11-1 晴\n\n第一天。\n\n"
        "## 2026-11-2\n\n第二天。"
    )
    _preamble, sections = journal.split_days(text)
    assert [date for date, _body in sections] == ["2026-11-01", "2026-11-02"]
    # 标题行里的说明原样保留
    assert sections[0][1] == "## 2026-11-1 晴\n\n第一天。"
    assert journal.heading_dates(text) == ["2026-11-01", "2026-11-02"]
