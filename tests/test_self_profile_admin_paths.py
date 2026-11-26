"""self.md 的固定规则在管理页各条写盘路径上同样生效（PLAN 3.13.4）。

`_commit` 之外的导入、历史恢复、回收站恢复、遗忘恢复和跨作用域迁移都
直接写原文件；这里逐条验证超长或非 note 的内容不会被写回去。
"""

from __future__ import annotations

from support import (
    import_core,
    make_plugin,
    pkg_history,
    pkg_memstore,
    run,
)

transfer = import_core("transfer")
memstore = import_core("memstore")
self_profile = import_core("self_profile")


def notebook(plugin, platform="Bot-A"):
    return plugin._store.notebook_scope(platform)


def content(body="我是测试机器人。", mem_type="note"):
    return pkg_memstore.compose_memory("self", "我的设定", mem_type, body)


def overlimit():
    return content("字" * (self_profile.HARD_LIMIT + 1))


def test_history_restore_rejects_overlimit_and_wrong_type(tmp_path):
    plugin = make_plugin(tmp_path)
    store = notebook(plugin)
    run(store.write("self.md", content("当前版本。")))
    current = run(store.read("self.md"))

    store._history.save_version(
        "self.md", overlimit(), pkg_history.ACTION_WRITE
    )
    version = store.history_versions("self.md")[0]
    report = run(store.restore_history("self.md", version.version))
    assert not report.ok and "超过 3000" in report.message
    assert run(store.read("self.md")) == current

    store._history.save_version(
        "self.md",
        content("旧的约定。", mem_type="agreement"),
        pkg_history.ACTION_WRITE,
    )
    version = store.history_versions("self.md")[0]
    report = run(store.restore_history("self.md", version.version))
    assert not report.ok and "类型固定" in report.message
    assert run(store.read("self.md")) == current


def test_trash_restore_rejects_overlimit_self(tmp_path):
    plugin = make_plugin(tmp_path)
    store = notebook(plugin)
    store.root.mkdir(parents=True, exist_ok=True)
    path = store.root / "self.md"
    path.write_text(overlimit(), "utf-8")
    entry = store._history.move_to_trash(
        path, "self.md", pkg_history.ACTION_DELETE
    )
    report = run(store.restore_trash(entry.entry))
    assert not report.ok and "超过 3000" in report.message
    assert not (store.root / "self.md").exists()


def test_forgotten_restore_rejects_overlimit_and_wrong_type(tmp_path):
    plugin = make_plugin(tmp_path)
    store = notebook(plugin)
    forgotten = store._forgotten_path("self.md")
    forgotten.parent.mkdir(parents=True, exist_ok=True)

    forgotten.write_text(overlimit(), "utf-8")
    report = run(store.restore("self.md"))
    assert not report.ok and "超过 3000" in report.message
    assert not (store.root / "self.md").exists()

    forgotten.write_text(content("旧的约定。", mem_type="agreement"), "utf-8")
    report = run(store.restore("self.md"))
    assert not report.ok and "类型固定" in report.message
    assert not (store.root / "self.md").exists()


def test_import_rejects_overlimit_wrong_type_and_forgotten_self(tmp_path):
    plugin = make_plugin(tmp_path)
    store = notebook(plugin)
    for label, entry in (
        (
            "overlimit",
            memstore.ImportEntry("self.md", overlimit()),
        ),
        (
            "wrong-type",
            memstore.ImportEntry(
                "self.md", content("旧的约定。", mem_type="agreement")
            ),
        ),
        (
            "forgotten",
            memstore.ImportEntry(
                "self.md", content("旧的约定。"), forgotten=True
            ),
        ),
    ):
        results = run(
            store.import_files(
                [entry], policy=memstore.CONFLICT_OVERWRITE, dry_run=False
            )
        )
        assert results[0].outcome == memstore.IMPORT_INVALID, label
        assert "self.md" in results[0].reason
        assert not (store.root / "self.md").exists()

    # 合法的 self.md 仍可导入
    results = run(
        store.import_files(
            [memstore.ImportEntry("self.md", content("合法设定。"))],
            policy=memstore.CONFLICT_OVERWRITE,
        )
    )
    assert results[0].landed
    assert "合法设定。" in run(store.read("self.md"))


def test_transfer_into_notebook_rejects_invalid_self(tmp_path):
    plugin = make_plugin(tmp_path)
    store = plugin._store
    src = store.whisper_scope("src-session")
    run(src.write("self.md", overlimit()))
    manager = transfer.MemoryTransfer(store, plugin._registry)
    report = run(
        manager.transfer(
            transfer.ScopeRef("whisper", "src-session"),
            transfer.ScopeRef("notebook", memstore.safe_key("Bot-A")),
            mode="copy",
        )
    )
    assert report["counts"]["invalid"] == 1
    assert not store.notebook_scope("Bot-A").exists("self.md")
