"""persona-* 合并进 self.md 的迁移脚本（PLAN 3.13.4）。

只用合成数据；重点验证默认试运行、--apply 才写、按小节合并且不改原文、
原文件进回收站、已有 self.md 与超长内容不覆盖。
"""

from __future__ import annotations

from support import import_core, pkg_memstore, run

from scripts import migrate_persona_to_self

memstore = import_core("memstore")
self_profile = import_core("self_profile")


def seed(tmp_path, platform="Bot-A", files=None):
    """在临时数据目录里造一个小本本；返回 (store, 路径表)。"""
    store = memstore.MemoryStore(tmp_path / "memories").notebook_scope(platform)
    paths = {}
    for name, body in (files or {}).items():
        run(
            store.write(
                name,
                pkg_memstore.compose_memory(
                    name[: -len(".md")], "合成设定", "note", body
                ),
            )
        )
        paths[name] = body
    return store, paths


def notebook_files(tmp_path, platform="Bot-A"):
    store = memstore.MemoryStore(tmp_path / "memories").notebook_scope(platform)
    return store.list_files()


def read(tmp_path, name="self.md", platform="Bot-A"):
    store = memstore.MemoryStore(tmp_path / "memories").notebook_scope(platform)
    return run(store.read(name))


def test_dry_run_does_not_write(tmp_path):
    store, _ = seed(
        tmp_path,
        files={
            "persona-appearance.md": "银灰色短发，绿色眼睛。",
            "persona-private-settings.md": "围巾长度 120 厘米。",
            "persona-likes-and-growth.md": "喜欢下雨天。",
        },
    )
    code = migrate_persona_to_self.main(["--data-dir", str(tmp_path)])
    assert code == 0
    assert run(store.read("self.md")) is None
    assert set(notebook_files(tmp_path)) == {
        "persona-appearance.md",
        "persona-private-settings.md",
        "persona-likes-and-growth.md",
    }


def test_apply_merges_and_moves_originals_to_trash(tmp_path):
    bodies = {
        "persona-appearance.md": "银灰色短发，绿色眼睛。",
        "persona-private-settings.md": "围巾长度 120 厘米。",
        "persona-likes-and-growth.md": "喜欢下雨天。",
    }
    store, _ = seed(tmp_path, files=bodies)
    code = migrate_persona_to_self.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 0
    content = read(tmp_path)
    assert content is not None
    doc = pkg_memstore.parse_memory(content)
    assert doc.type == self_profile.SELF_TYPE
    # 原文措辞逐字保留，按小节整理出标题
    for body in bodies.values():
        assert body in doc.body
    assert "## 外貌" in doc.body
    assert "## 私密设定" in doc.body
    assert "## 喜好与成长" in doc.body
    assert set(notebook_files(tmp_path)) == {"self.md"}
    # 原文件在回收站里
    trash = list((store.root / ".trash").glob("*persona*"))
    assert len(trash) == 3
    audit = (store.root / ".audit.jsonl").read_text("utf-8")
    assert "合并进 self.md" in audit


def test_merge_by_existing_sections_without_rewording(tmp_path):
    """两个文件有同名小节时合并到一处，正文按文件顺序拼接。"""
    seed(
        tmp_path,
        files={
            "persona-appearance.md": "## 喜好\n\n喜欢蓝色。",
            "persona-likes-and-growth.md": "## 喜好\n\n喜欢晒太阳。",
        },
    )
    code = migrate_persona_to_self.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 0
    body = pkg_memstore.parse_memory(read(tmp_path)).body
    assert body.count("## 喜好") == 1
    assert body.index("喜欢蓝色。") < body.index("喜欢晒太阳。")
    # 两个原文件的标题都没有被改写
    assert "## 喜好" in body


def test_existing_self_md_is_not_overwritten(tmp_path):
    seed(
        tmp_path,
        files={"persona-appearance.md": "新的外貌设定。"},
    )
    store = memstore.MemoryStore(tmp_path / "memories").notebook_scope("Bot-A")
    run(
        store.write(
            "self.md",
            pkg_memstore.compose_memory("self", "已有设定", "note", "旧的自我的设定。"),
        )
    )
    before = read(tmp_path)
    code = migrate_persona_to_self.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 1
    assert read(tmp_path) == before
    assert "persona-appearance.md" in notebook_files(tmp_path)


def test_merge_exactly_at_hard_limit_is_allowed(tmp_path):
    """合并后正文恰好 3000 字（上限）要能写，不能被末尾换行误判成 3001。"""
    heading = "## 外貌\n\n"
    body = "字" * (self_profile.HARD_LIMIT - len(heading))
    seed(tmp_path, files={"persona-appearance.md": body})
    code = migrate_persona_to_self.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 0
    content = read(tmp_path)
    assert content is not None
    assert len(pkg_memstore.parse_memory(content).body) == self_profile.HARD_LIMIT


def test_too_long_merge_is_refused_without_writing(tmp_path):
    seed(
        tmp_path,
        files={
            "persona-appearance.md": "字" * (self_profile.HARD_LIMIT + 1),
        },
    )
    code = migrate_persona_to_self.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 1
    assert read(tmp_path) is None
    assert "persona-appearance.md" in notebook_files(tmp_path)


def test_platform_filter_only_touches_selected_bot(tmp_path):
    seed(tmp_path, platform="Bot-A", files={"persona-appearance.md": "A 的设定。"})
    seed(tmp_path, platform="Bot-B", files={"persona-appearance.md": "B 的设定。"})
    code = migrate_persona_to_self.main(
        ["--data-dir", str(tmp_path), "--apply", "--platform", "Bot-A"]
    )
    assert code == 0
    assert "self.md" in notebook_files(tmp_path, "Bot-A")
    assert "self.md" not in notebook_files(tmp_path, "Bot-B")


def test_discovered_non_ascii_platform_opens_existing_directory(tmp_path):
    """自动发现时目录名已经过 safe_key，不能再哈希一次（非 ASCII 平台名）。"""
    platform = "Bot-深海小鲸"
    seed(tmp_path, platform=platform, files={"persona-appearance.md": "设定。"})
    code = migrate_persona_to_self.main(["--data-dir", str(tmp_path), "--apply"])
    assert code == 0
    assert "self.md" in notebook_files(tmp_path, platform)


def test_preamble_stays_under_its_own_section(tmp_path):
    """第一个标题前的正文放进该文件自己的小节，不再提前到全文最前面。"""
    seed(
        tmp_path,
        files={
            "persona-appearance.md": "## 外貌\n\n蓝发蓝眼。",
            "persona-likes-and-growth.md": "喜欢草莓。\n\n## 成长\n\n学会了做饭。",
        },
    )
    code = migrate_persona_to_self.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )
    assert code == 0
    body = pkg_memstore.parse_memory(read(tmp_path)).body
    assert body.index("## 外貌") < body.index("## 喜好与成长")
    assert body.index("## 喜好与成长") < body.index("喜欢草莓。")
    assert body.index("喜欢草莓。") < body.index("## 成长")
    assert "学会了做饭。" in body


def test_forgotten_persona_files_are_migrated(tmp_path):
    """已遗忘的 persona 文件也要扫到，否则内容永远进不了 self.md。"""
    bodies = {
        "persona-appearance.md": "银灰色短发，绿色眼睛。",
        "persona-private-settings.md": "围巾长度 120 厘米。",
    }
    store, _ = seed(tmp_path, files=bodies)
    run(store.forget_stale(0.0))
    assert store.list_files() == []
    assert set(store.forgotten_files()) == set(bodies)

    code = migrate_persona_to_self.main(
        ["--data-dir", str(tmp_path), "--apply"]
    )

    assert code == 0
    doc = pkg_memstore.parse_memory(read(tmp_path))
    for body in bodies.values():
        assert body in doc.body
    assert store.list_files() == ["self.md"]
    assert store.forgotten_files() == []
    trash = {item.file for item in store.trash_entries()}
    assert set(bodies) <= trash
