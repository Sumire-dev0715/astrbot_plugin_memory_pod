"""3.4 编辑与检索体验：section 替换、搜索排序/片段、链接与长文件判断。

全部使用临时目录里的合成数据，不读取真实记忆。
"""

import asyncio
import time
from datetime import date
from pathlib import Path

import pytest

from core import history, insights, journal, memstore
from core.memstore import INDEX_FILENAME, ScopeStore


def run(coro):
    return asyncio.run(coro)


def memory_md(
    name: str,
    description: str = "描述",
    mem_type: str = "note",
    body: str = "正文。",
    updated: str = "",
) -> str:
    stamp = f"  updated: {updated}\n" if updated else ""
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "metadata:\n"
        f"  type: {mem_type}\n"
        f"{stamp}"
        "---\n\n"
        f"{body}\n"
    )


def write_file(root: Path, filename: str, text: str) -> None:
    (root / filename).write_text(text, "utf-8")


# ---------------------------------------------------------------- section 替换


@pytest.mark.parametrize("heading", ["作息与习惯", "## 作息与习惯"])
def test_replace_section_keeps_heading_and_stops_at_same_level(heading):
    content = (
        "# 资料\n"
        "引言\n"
        "\n"
        "## 作息与习惯\n"
        "旧作息一\n"
        "旧作息二\n"
        "\n"
        "### 例外\n"
        "晚睡\n"
        "\n"
        "## 爱好\n"
        "阅读\n"
    )
    updated, error = insights.replace_section(
        content, heading, "早睡早起\n\n周末补觉"
    )
    assert error == ""
    assert updated == (
        "# 资料\n"
        "引言\n"
        "\n"
        "## 作息与习惯\n"
        "\n"
        "早睡早起\n"
        "\n"
        "周末补觉\n"
        "\n"
        "## 爱好\n"
        "阅读\n"
    )
    # 更深一层的子标题属于本节正文，已随旧正文一起替换掉
    assert "### 例外" not in updated and "晚睡" not in updated


def test_replace_section_can_clear_body():
    content = "## 甲\n旧正文\n\n## 乙\n乙正文\n"
    updated, error = insights.replace_section(content, "## 甲", "")
    assert error == ""
    assert updated == "## 甲\n\n## 乙\n乙正文\n"


def test_replace_section_errors_list_all_headings():
    """标题不存在或重复时报错，并列出文件里的全部标题（PLAN 3.4）。"""
    content = "## 甲\n一\n\n### 甲子\n二\n\n## 乙\n三\n"
    missing, error = insights.replace_section(content, "## 丙", "新")
    assert missing == ""
    assert "没有找到" in error
    for heading in ("## 甲", "### 甲子", "## 乙"):
        assert heading in error
    assert "## 丙" not in error

    duplicate = "## 甲\n一\n\n## 甲\n二\n"
    missing, error = insights.replace_section(duplicate, "## 甲", "新")
    assert missing == ""
    assert "出现了 2 处" in error
    assert error.count("## 甲") == 2  # 标题清单里两个同名标题各一行


def test_replace_section_matches_headings_only():
    missing, error = insights.replace_section("## 甲\n正文\n", "正文", "新")
    assert missing == ""
    assert "没有找到" in error and "## 甲" in error


@pytest.mark.parametrize("edit", [insights.replace_section, insights.append_section])
def test_plain_heading_must_be_unique_across_levels(edit):
    content = "## 作息\n旧正文\n\n### 作息 ###\n子节正文\n\n## 其他\n保留\n"
    updated, error = edit(content, "作息", "新正文")
    assert updated == ""
    assert "出现了 2 处" in error
    assert "## 作息" in error and "### 作息 ###" in error

    updated, error = edit(content, "### 作息 ###", "新正文")
    assert error == ""
    assert "新正文" in updated and "旧正文" in updated


def test_append_section_matches_plain_heading_with_closing_hashes():
    content = "## 作息 ##\n早睡\n\n## 其他\n保留\n"
    updated, error = insights.append_section(content, "作息", "早起")
    assert error == ""
    assert updated == "## 作息 ##\n早睡\n\n早起\n\n## 其他\n保留\n"


@pytest.mark.parametrize("heading", ["", "甲\n乙", "甲\r乙"])
def test_section_requires_a_single_line_heading(heading):
    updated, error = insights.replace_section("## 甲\n正文\n", heading, "新")
    assert updated == ""
    assert "单行小节标题" in error


def test_scope_edit_section_goes_through_history(tmp_path):
    store = ScopeStore(tmp_path)
    original = memory_md(
        "user-1",
        "测试人物",
        "person",
        "## 基本信息\n\n职业：工程师\n\n## 作息与习惯\n\n旧作息，晚睡\n",
    )
    run(store.write("user-1.md", original, actor="Bot-A"))
    report = run(
        store.edit(
            "user-1.md",
            "## 作息与习惯",
            "早睡早起",
            mode="section",
            actor="Bot-A",
        )
    )
    assert report.ok, report.message
    updated = run(store.read("user-1.md"))
    assert "## 作息与习惯" in updated
    assert "早睡早起" in updated and "旧作息" not in updated
    assert "职业：工程师" in updated  # 其他小节不受影响

    versions = store.history_versions("user-1.md")
    assert versions and versions[0].action == history.ACTION_EDIT
    assert versions[0].actor == "Bot-A"
    old = store.read_history("user-1.md", versions[0].version)
    assert "旧作息，晚睡" in old and "早睡早起" not in old


def test_section_scan_skips_frontmatter_and_fenced_code():
    content = (
        "---\n"
        "name: x\n"
        "description: |\n"
        "  # 这不是标题\n"
        "  ---\n"
        "---\n"
        "\n"
        "# 用户档案\n"
        "正文\n"
        "\n"
        "## 代码\n"
        "```markdown\n"
        "## 代码里的示例标题\n"
        "```\n"
        "本节结尾\n"
        "\n"
        "## 下一节\n"
        "旧\n"
    )
    headings = [item.text for item in insights._scan_headings(content)[1]]
    assert headings == ["# 用户档案", "## 代码", "## 下一节"]

    # frontmatter 里的 # 行不能当标题：既不能删掉 frontmatter，也不能误判重复
    missing, error = insights.replace_section(content, "# 这不是标题", "新")
    assert missing == ""
    assert "没有找到" in error
    # frontmatter 里的 # 行不是标题；报错列出的只有正文里的真标题
    assert "# 这不是标题" not in error and "# 用户档案" in error

    updated, error = insights.replace_section(content, "## 代码", "新代码")
    assert error == ""
    assert updated.startswith("---\nname: x\n")
    assert "# 这不是标题" in updated
    assert "新代码" in updated
    assert "本节结尾" not in updated and "代码里的示例标题" not in updated
    assert "## 下一节\n旧\n" in updated

    # 围栏代码块里的同名标题不算重复，append 也把整节追加到正确位置
    appended, error = insights.append_section(content, "## 代码", "补充")
    assert error == ""
    assert appended.index("本节结尾") < appended.index("补充")
    assert appended.index("补充") < appended.index("## 下一节")


def test_section_edit_rejects_frontmatter_comment_without_touching_file(tmp_path):
    """回归：frontmatter 里的 # 行曾被当成标题，整份 frontmatter 被删掉。"""
    store = ScopeStore(tmp_path)
    content = (
        "---\n"
        "name: x\n"
        "description: 甲\n"
        "metadata:\n"
        "  type: person\n"
        "# 用户档案\n"
        "---\n"
        "\n"
        "正文\n"
    )
    run(store.write("x.md", content))
    before = run(store.read("x.md"))
    index_before = (tmp_path / INDEX_FILENAME).read_text("utf-8")

    report = run(store.edit("x.md", "# 用户档案", "新正文", mode="section"))
    assert not report.ok
    assert "没有找到" in report.message
    assert run(store.read("x.md")) == before
    assert (tmp_path / INDEX_FILENAME).read_text("utf-8") == index_before
    assert store.history_versions("x.md") == []


def test_scope_edit_section_preserves_crlf_end_to_end(tmp_path):
    store = ScopeStore(tmp_path)
    raw = (
        "---\r\nname: a\r\ndescription: 测试\r\nmetadata:\r\n"
        "  type: person\r\n---\r\n\r\n"
        "## 甲\r\n旧\r\n\r\n## 乙\r\n乙正文\r\n"
    )
    (tmp_path / "a.md").write_bytes(raw.encode("utf-8"))
    report = run(store.edit("a.md", "## 甲", "新正文", mode="section"))
    assert report.ok, report.message
    data = (tmp_path / "a.md").read_bytes()
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert "## 乙\r\n乙正文\r\n".encode("utf-8") in data
    assert "旧".encode("utf-8") not in data


def test_stamp_memory_preserves_crlf_frontmatter():
    raw = (
        "---\r\nname: a\r\ndescription: 测试\r\nmetadata:\r\n"
        "  type: person\r\n---\r\n\r\n正文\r\n"
    )
    stamped = memstore.stamp_memory(raw, time.time(), "111")
    assert b"\n" not in stamped.encode("utf-8").replace(b"\r\n", b"")
    assert "\r\n  created: " in stamped and "\r\n  updated: " in stamped
    assert "\r\n---\r\n\r\n正文\r\n" in stamped


def test_section_edits_preserve_crlf_outside_section():
    content = (
        "---\r\nname: x\r\n---\r\n\r\n"
        "## 甲\r\n旧一\r\n旧二\r\n\r\n"
        "## 乙\r\n乙正文\r\n"
    )
    updated, error = insights.replace_section(content, "## 甲", "新正文")
    assert error == ""
    assert updated.startswith("---\r\nname: x\r\n---\r\n\r\n## 甲\r\n")
    assert "## 乙\r\n乙正文\r\n" in updated
    assert "旧一" not in updated
    assert "\n" not in updated.replace("\r\n", "")

    appended, error = insights.append_section(content, "## 甲", "补一句")
    assert error == ""
    assert "## 乙\r\n乙正文\r\n" in appended
    assert "\n" not in appended.replace("\r\n", "")


# ---------------------------------------------------------------- 搜索模式与排序


def test_search_any_and_all_modes(tmp_path):
    store = ScopeStore(tmp_path)
    write_file(tmp_path, "alpha.md", memory_md("alpha", body="alpha 事实"))
    write_file(tmp_path, "beta.md", memory_md("beta", body="beta 事实"))

    assert run(store.search("alpha beta")) == []
    hits = run(store.search("alpha beta", mode="any"))
    assert {hit.partition(": ")[0] for hit in hits} == {"alpha.md", "beta.md"}
    # 默认 all 等价于原来的 AND 语义
    assert run(store.search("alpha 事实"))[0].startswith("alpha.md")


def test_search_ranking_non_journal_then_matched_then_updated(tmp_path):
    write_file(
        tmp_path, "both.md", memory_md("both", body="alpha beta", updated="2026-01-01")
    )
    write_file(
        tmp_path, "alpha.md", memory_md("alpha", body="alpha", updated="2026-01-03")
    )
    write_file(
        tmp_path, "beta.md", memory_md("beta", body="beta", updated="2026-01-02")
    )
    write_file(
        tmp_path,
        "journal-2026-01-01.md",
        memory_md(
            "journal-2026-01-01",
            "日志",
            "note",
            body="alpha beta",
            updated="2026-01-04",
        ),
    )
    store = ScopeStore(tmp_path)
    hits = run(store.search_hits("alpha beta", mode="any"))
    assert [hit.file for hit in hits] == [
        "both.md",  # 命中两个词，非日志，排最前
        "alpha.md",  # 命中一个词，updated 比 beta 新
        "beta.md",
        "journal-2026-01-01.md",  # 日志永远排在非日志后面
    ]
    assert [hit.matched for hit in hits] == [2, 1, 1, 2]
    assert [hit.journal for hit in hits] == [False, False, False, True]


def test_search_is_not_crowded_out_by_daily_files(tmp_path):
    """回归：旧实现按文件名取前 8 条，journal-* 会把真正的记忆挤掉。"""
    write_file(
        tmp_path, "important.md", memory_md("important", body="项目 事实")
    )
    for day in range(1, 10):
        write_file(
            tmp_path,
            f"journal-2026-01-{day:02d}.md",
            memory_md(f"journal-2026-01-{day:02d}", "日志", "note", body="项目 日志"),
        )
    store = ScopeStore(tmp_path)

    hits = run(store.search("项目"))
    assert len(hits) == memstore.MAX_SEARCH_RESULTS == 8
    assert hits[0].startswith("important.md")
    assert any(hit.startswith("important.md") for hit in hits)

    # 结构化结果里也是非日志在前
    detailed = run(store.search_hits("项目"))
    assert detailed[0].file == "important.md"
    assert len(detailed) == 10


def test_search_hit_has_type_updated_and_two_snippets(tmp_path):
    long_line = "alpha " + "长" * 300
    write_file(
        tmp_path,
        "a.md",
        memory_md(
            "a",
            body=f"{long_line}\nalpha 第二行\nalpha 第三行\n",
            updated="2026-02-03",
        ),
    )
    store = ScopeStore(tmp_path)
    hits = run(store.search_hits("alpha"))
    assert len(hits) == 1
    hit = hits[0]
    assert hit.file == "a.md"
    assert hit.mem_type == "note"
    assert hit.updated == time.mktime((2026, 2, 3, 0, 0, 0, 0, 0, -1))
    assert len(hit.snippets) == 2
    assert hit.snippets[0].endswith("…")
    assert all(len(line) <= insights.SNIPPET_CHARS for line in hit.snippets)
    assert hit.snippets[1] == "alpha 第二行"


def test_search_forgotten_ranks_like_active_results(tmp_path):
    store = ScopeStore(tmp_path)
    write_file(
        tmp_path, "important.md", memory_md("important", body="项目 事实")
    )
    for day in range(1, 10):
        write_file(
            tmp_path,
            f"journal-2026-01-{day:02d}.md",
            memory_md(f"journal-2026-01-{day:02d}", "日志", "note", body="项目 日志"),
        )
    names = store.list_files()

    async def scenario():
        for name in names:
            report = await store.forget(name)
            assert report.ok, report.message
        hits = await store.search_forgotten_hits("项目")
        assert hits[0].file == "important.md"
        assert all(hit.journal for hit in hits[1:])
        strings = await store.search_forgotten("项目")
        assert len(strings) == memstore.MAX_SEARCH_RESULTS == 8
        assert strings[0].startswith("important.md")

    run(scenario())


def test_snippet_window_keeps_hit_beyond_160_chars():
    line = "x" * 300 + " alpha"
    hit = insights.build_hit("a.md", "person", 0.0, line, ["alpha"])
    assert hit is not None
    snippet = hit.snippets[0]
    assert "alpha" in snippet
    assert len(snippet) <= insights.SNIPPET_CHARS


def test_search_forgotten_keeps_old_format_and_supports_any(tmp_path):
    store = ScopeStore(tmp_path)
    write_file(tmp_path, "a.md", memory_md("a", body="alpha"))
    write_file(tmp_path, "b.md", memory_md("b", body="beta"))

    async def scenario():
        await store.forget("a.md")
        await store.forget("b.md")
        assert await store.search_forgotten("alpha beta") == []
        hits = await store.search_forgotten("alpha beta", mode="any")
        assert {hit.partition(": ")[0] for hit in hits} == {"a.md", "b.md"}

    run(scenario())


@pytest.mark.parametrize("forgotten", [False, True])
def test_search_prefilters_exact_file_and_date_before_reading_body(tmp_path, monkeypatch, forgotten):
    store = ScopeStore(tmp_path)
    folder = tmp_path / memstore.FORGOTTEN_DIRNAME if forgotten else tmp_path
    folder.mkdir(exist_ok=True)
    for name, updated in (("wanted.md", "2026-02-03"), ("old.md", "2026-02-02")):
        write_file(folder, name, memory_md(name, body="needle", updated=updated))

    opened, full_reads = [], []
    real_open = Path.open

    def track_open(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        opened.append(path.name)
        read = handle.read

        def track_read(*args, **kwargs):
            full_reads.append(path.name)
            return read(*args, **kwargs)

        handle.read = track_read
        return handle

    monkeypatch.setattr(Path, "open", track_open)
    search = store.search_forgotten_hits if forgotten else store.search_hits
    on_date = date(2026, 2, 3)
    assert [hit.file for hit in run(search("needle", start_date=on_date))] == ["wanted.md"]
    assert sorted(opened) == ["old.md", "wanted.md"]
    assert full_reads == ["wanted.md"]
    opened.clear()
    full_reads.clear()

    def unexpected_scan(path):
        raise AssertionError(f"exact search enumerated {path}")

    monkeypatch.setattr(Path, "iterdir", unexpected_scan)
    assert run(search("needle", file="wanted.md", end_date=date(2026, 2, 2))) == []
    assert opened == ["wanted.md"] and full_reads == []
    assert run(search("needle", file="../wanted.md")) == []


def test_search_date_falls_back_to_full_parse_for_oversized_frontmatter(tmp_path):
    content = memory_md(
        "legacy", description="x" * memstore.MAX_FILE_BYTES,
        body="needle", updated="2026-02-03",
    )
    write_file(tmp_path, "legacy.md", content)
    store = ScopeStore(tmp_path)
    hits = run(store.search_hits("needle", end_date=date(2026, 2, 3)))
    assert [hit.file for hit in hits] == ["legacy.md"]
    assert run(store.search_hits("needle", start_date=date(2026, 2, 4))) == []


@pytest.mark.parametrize("forgotten", [False, True])
def test_search_skips_bad_paths_and_utf8_and_redacts_imported_origin(tmp_path, forgotten):
    root = tmp_path / "scope"
    store = ScopeStore(root)
    folder = root / memstore.FORGOTTEN_DIRNAME if forgotten else root
    folder.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("needle foreign", encoding="utf-8")
    (folder / "external.md").symlink_to(outside)
    (folder / "loop.md").symlink_to("loop.md")
    (folder / "bad-encoding.md").write_bytes(b"needle\n" + b"x" * 9000 + b"\xff")
    write_file(folder, "invalid name.md", "needle")
    write_file(folder, INDEX_FILENAME, "needle")
    (folder / "index-alias.md").symlink_to(INDEX_FILENAME)
    write_file(
        folder, "valid.md",
        "\ufeff---\r\nname: note\r\nmetadata:\r\n"
        "  updated: 2026-02-03\r\n  Origin: >-\r\n"
        "    needle hidden-source-token\r\n  type: agreement\r\n"
        "---\r\n\r\n    needle visible正文\r\n",
    )
    search = store.search_forgotten_hits if forgotten else store.search_hits
    lines = store.search_forgotten if forgotten else store.search
    assert run(lines("needle")) == ["valid.md: needle visible正文"]
    assert run(search("hidden-source-token")) == []
    assert run(search("needle", file=INDEX_FILENAME)) == []
    assert run(search("needle", file="external.md")) == []
    hits = run(search("needle", start_date=date(2026, 2, 3), include_paragraphs=True))
    assert [(hit.file, hit.paragraphs, hit.mem_type) for hit in hits] == [
        ("valid.md", ("    needle visible正文",), "agreement")
    ]


def test_search_rejects_symlinked_forgotten_directory(tmp_path):
    root = tmp_path / "scope"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    write_file(outside, "secret.md", "needle")
    (root / memstore.FORGOTTEN_DIRNAME).symlink_to(outside, target_is_directory=True)
    store = ScopeStore(root)

    assert run(store.search_forgotten_hits("needle")) == []
    assert run(store.search_forgotten_hits("needle", file="secret.md")) == []
    assert not store.has_forgotten("secret.md")
    assert run(store.read_forgotten("secret.md")) is None


def test_line_excerpt_keeps_match_after_unicode_lowercase_expansion():
    hit = insights.build_hit("a.md", "note", 0, "İ" * 300 + " needle", ["needle"])
    assert hit is not None
    assert "needle" in hit.excerpt
    assert len(hit.excerpt) <= insights.SNIPPET_CHARS


# ---------------------------------------------------------------- 悬空链接


def test_dangling_links_normalize_and_ignore_existing():
    assert insights.dangling_links(["b", " c.md ", "b.md"], {"b.md", "c.md"}) == []
    missing = insights.dangling_links(["missing", "x.md", "missing.md"], set())
    assert missing == ["missing.md", "x.md"]


# ---------------------------------------------------------------- 长文件阈值


def test_long_file_size_threshold_is_strict_and_journal_ignores_dates():
    assert insights.long_file_reasons("a.md", "person", "短正文", 8 * 1024) == []
    reasons = insights.long_file_reasons("a.md", "person", "短正文", 8 * 1024 + 1)
    assert reasons == ["约 8.1KB，超过 8KB"]

    body = "2026-01-01 " * 20
    reasons = insights.long_file_reasons("a.md", "person", body, 100)
    assert reasons == ["正文里有 20 个日期"]

    # 日志只看体积，日期再多也不提示
    assert insights.long_file_reasons("journal-2026-11-03.md", "note", body, 100) == []
    journal_reasons = insights.long_file_reasons(
        "journal-2026-11-03.md", "note", body, 8 * 1024 + 1
    )
    assert len(journal_reasons) == 1 and "超过 8KB" in journal_reasons[0]


def test_date_threshold_is_fifteen():
    fifteen = "2026-01-01 " * 15
    sixteen = "2026-01-01 " * 16
    assert insights.count_dates(fifteen) == 15
    assert insights.long_file_reasons("a.md", "person", fifteen, 100) == []
    reasons = insights.long_file_reasons("a.md", "person", sixteen, 100)
    assert any("16 个日期" in reason for reason in reasons)
    # 非日期形态的编号不算
    assert insights.count_dates("编号 20260101 和 2026-1-1") == 0


def test_long_files_lists_only_over_threshold(tmp_path):
    store = ScopeStore(tmp_path)
    write_file(tmp_path, "short.md", memory_md("short", body="短正文"))
    write_file(
        tmp_path,
        "long.md",
        memory_md("long", body="x" * (8 * 1024)),
    )
    write_file(
        tmp_path,
        "journal-2026-11-03.md",
        memory_md(
            "journal-2026-11-03",
            "日志",
            "note",
            body="2026-01-01 " * 20,
        ),
    )
    write_file(
        tmp_path,
        "dense.md",
        memory_md("dense", body="2026-01-01 " * 16),
    )
    long_files = run(store.long_files())
    assert [item.file for item in long_files] == ["dense.md", "long.md"]
    # 日志的日期不触发；它的体积也没超过阈值
    assert all(item.file != "journal-2026-11-03.md" for item in long_files)
    assert INDEX_FILENAME not in [item.file for item in long_files]



def test_is_journal_names_still_used_for_ordering():
    assert journal.is_journal("journal-2026-11-03.md", "note")
    assert not journal.is_journal("daily-2026-11-03.md", "note")
