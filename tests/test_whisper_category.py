"""悄悄话分类遵守通用文件规则，所有私聊和群聊均可读写。"""

from support import FakeEvent, make_plugin, pkg_memstore, run, thing

PRIVATE_UMO = "Bot-A:FriendMessage:10001"
GROUP_UMO = "Bot-A:GroupMessage:900"


def private_event(**kwargs) -> FakeEvent:
    return FakeEvent("Bot-A", "10001", umo=PRIVATE_UMO, **kwargs)


def group_event(**kwargs) -> FakeEvent:
    return FakeEvent(
        "Bot-A",
        "10001",
        umo=GROUP_UMO,
        group_id="900",
        group_name="合成测试群",
        **kwargs,
    )


def whisper(plugin, event):
    return plugin._whisper_scope(event.unified_msg_origin)


def denied_rows(store) -> list[dict]:
    return [row for row in store.audit_entries() if row.get("action") == "deny"]


def test_journal_writes_refused_in_whisper(tmp_path):
    """日记只写在小本本（PLAN 3.13.5）：悄悄话开着也拒绝，回执指向小本本。"""
    plugin = make_plugin(tmp_path)
    event = private_event()
    store = whisper(plugin, event)

    receipt = run(
        plugin.memory_edit(event, "whisper", "journal", "append", "", "私密流水")
    )
    assert "日记只写在小本本" in receipt and "悄悄话分类" in receipt
    assert not [name for name in store.list_files() if name.startswith("journal-")]

    receipt = run(
        plugin.memory_write(event, "whisper", "journal", "note", "摘要", "私密流水")
    )
    assert "日记只写在小本本" in receipt
    receipt = run(
        plugin.memory_write(event, "whisper", "diary.md", "journal", "摘要", "私密流水")
    )
    assert "日记只写在小本本" in receipt
    assert not [name for name in store.list_files() if name == "diary.md"]
    assert not [name for name in store.list_files() if name.startswith("journal-")]
    # 日记拒绝也留审计（3.13.3 的悄悄话写入被拒要留档）
    assert len(denied_rows(store)) == 3


def test_journal_append_in_whisper_refused_even_when_open(tmp_path):
    plugin = make_plugin(tmp_path)
    event = private_event()
    receipt = run(
        plugin.memory_edit(event, "whisper", "journal", "append", "", "私密流水")
    )
    assert "日记只写在小本本" in receipt
    assert not [
        name
        for name in whisper(plugin, event).list_files()
        if name.startswith("journal-")
    ]


def test_group_whisper_writes_are_not_restricted(tmp_path):
    """群聊的悄悄话行为不变：即使这个发送者的私聊状态是「无」，群聊照写。"""
    plugin = make_plugin(tmp_path)
    event = group_event()
    store = whisper(plugin, event)

    assert "已写入 whisper/secret.md" in run(
        plugin.memory_write(
            event, "whisper", "secret.md", "note", "群里的事", "只在这个群"
        )
    )
    assert "已修改 whisper/secret.md" in run(
        plugin.memory_edit(event, "whisper", "secret.md", "append", "", "补充")
    )
    # 群聊的悄悄话同样没有日记层（PLAN 3.13.5）
    assert "日记只写在小本本" in run(
        plugin.memory_edit(event, "whisper", "journal", "append", "", "群里流水")
    )
    assert not [name for name in store.list_files() if name.startswith("journal-")]
    # 群聊的读取、召回照旧
    assert "只在这个群" in run(plugin.memory_read(event, "whisper", "secret.md"))
    assert "已删除 whisper/secret.md" in run(
        plugin.memory_delete(event, "whisper", "secret.md", "清理")
    )
    # 只有日记那次留下拒绝审计
    rows = denied_rows(store)
    assert len(rows) == 1 and rows[0]["file"] == "journal"


def test_whisper_tools_reject_forgotten_links_to_another_conversation(tmp_path):
    plugin = make_plugin(tmp_path, enable_forgetting=True)
    event = private_event()
    foreign = whisper(plugin, FakeEvent("Bot-B", "20002"))
    run(foreign.write("other.md", thing("other", body="跨会话的私密内容")))
    current = whisper(plugin, event)
    forgotten = current.root / pkg_memstore.FORGOTTEN_DIRNAME
    forgotten.mkdir(parents=True)
    (forgotten / "linked.md").symlink_to(foreign.root / "other.md")

    for scope in ("whisper", "all"):
        result = run(
            plugin.memory_search(event, "私密内容", scope=scope, file="linked")
        )
        assert "没有找到" in result
    result = run(plugin.memory_read(event, "whisper", "/linked"))
    assert "不存在" in result and "跨会话的私密内容" not in result
    assert foreign.exists("other.md") and not current.exists("linked.md")


def test_open_state_still_restores_a_forgotten_whisper_memory(tmp_path):
    """状态为「开」时，读取已遗忘的悄悄话仍然顺手恢复在册。"""
    import os
    import time

    plugin = make_plugin(tmp_path, enable_forgetting=True, forget_after_days=1)
    event = private_event()
    store = whisper(plugin, event)
    store.root.mkdir(parents=True, exist_ok=True)
    path = store.root / "health.md"
    path.write_text(thing("health", body="以前写下的健康情况"), "utf-8")
    old = time.time() - 10 * 86400
    os.utime(path, (old, old))
    run(store.forget_stale(86400.0))

    receipt = run(plugin.memory_read(event, "whisper", "health.md"))
    assert "以前写下的健康情况" in receipt
    assert "恢复在册" in receipt
    assert store.exists("health.md")


def test_journal_md_and_undated_journal_are_refused_in_whisper(tmp_path):
    """file=journal.md 与已有的无日期 type=journal 也不能在悄悄话里写。"""
    plugin = make_plugin(tmp_path)
    event = private_event()
    store = whisper(plugin, event)

    receipt = run(
        plugin.memory_write(event, "whisper", "journal.md", "note", "摘要", "正文")
    )
    assert "日记只写在小本本" in receipt
    receipt = run(
        plugin.memory_edit(event, "whisper", "journal.md", "append", "", "追加")
    )
    assert "日记只写在小本本" in receipt
    assert not store.exists("journal.md")

    # 旧版管理页/导入可能留下 type=journal 但文件名不带日期的文件
    run(
        store.write(
            "diary.md",
            thing("diary", description="旧日记", body="旧正文", mem_type="journal"),
        )
    )
    receipt = run(plugin.memory_edit(event, "whisper", "diary", "append", "", "续写"))
    assert "日记只写在小本本" in receipt
    assert "续写" not in run(store.read("diary.md"))


def test_deleting_whisper_journal_does_not_change_opening_snapshot(tmp_path):
    """旧悄悄话日记始终不进入开头块，删除也不必重建快照。"""
    plugin = make_plugin(tmp_path)
    event = group_event()
    store = whisper(plugin, event)
    run(
        store.write(
            "journal-2026-11-27.md",
            thing("journal-2026-11-27", body="群里的旧日记", mem_type="journal"),
        )
    )
    rt = run(plugin._runtime(event.unified_msg_origin))
    opening = run(plugin._index_block(rt, event)) or ""
    assert "journal-2026-11-27.md" not in opening
    receipt = run(
        plugin.memory_delete(event, "whisper", "journal-2026-11-27.md", "清理旧日记")
    )
    assert "已删除" in receipt
    after = run(plugin._index_block(rt, event)) or ""
    assert rt.index_loaded and after == opening

    # 无日期的 type=journal 同样不进开头块
    run(
        store.write(
            "diary.md",
            thing("diary", body="群里的无日期旧日记", mem_type="journal"),
        )
    )
    rt.clear_index()
    assert "diary.md" not in (run(plugin._index_block(rt, event)) or "")
    assert "已删除" in run(
        plugin.memory_delete(event, "whisper", "diary.md", "清理旧日记")
    )
    assert "diary.md" not in (run(plugin._index_block(rt, event)) or "")
