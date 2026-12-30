"""旧会话存档保留，分类按机器人归并。"""

import json

import pytest
from support import FakeEvent, make_plugin, pkg_memstore, run, thing


def seed(plugin, umo, content, register=True):
    key = pkg_memstore.safe_key(umo)
    if register:
        plugin._registry.touch(key, umo, name="好友")
    store = plugin._store.whisper_scope_by_key(key)
    run(store.write("note.md", thing("note", body=content)))
    return store


def test_upgrade_preserves_collisions_sources_and_deleted_items(tmp_path):
    plugin = make_plugin(tmp_path)
    first = seed(plugin, "Bot-A:FriendMessage:10001", "私聊记录")
    second = seed(plugin, "Bot-A:GroupMessage:22", "群聊记录", False)
    seed(plugin, "Bot-B:FriendMessage:10001", "另一台")
    seed(plugin, "Bot-A:FriendMessage:__whale_shared__", "原共享对话")
    run(plugin.initialize())
    dst = plugin._store.whisper_scope("Bot-A")
    assert set(dst.list_files()) == {"note.md", "note-2.md", "note-3.md"}
    text = "".join(run(dst.read(f)) for f in dst.list_files())
    assert all(t in text for t in ("私聊记录", "群聊记录", "原共享对话"))
    assert "另一台" not in text
    assert "另一台" in run(plugin._store.whisper_scope("Bot-B").read("note.md"))
    assert "群聊记录" in run(second.read("note.md"))
    assert "私聊记录" in run(first.read("note.md"))
    run(dst.delete("note.md", actor="test"))
    run(make_plugin(tmp_path).initialize())
    assert set(dst.list_files()) == {"note-2.md", "note-3.md"}


@pytest.mark.parametrize("kind", ["FriendMessage", "GroupMessage"])
def test_legacy_non_ascii_platform_requires_matching_hash(tmp_path, kind):
    plugin = make_plugin(tmp_path)
    platform = "Bot-小鲸"
    seed(plugin, f"{platform}:{kind}:789", "旧记录", False)
    plugin.context.get_config = lambda: {"platform": [{"id": "Bot-蓝鲸"}]}
    run(plugin.initialize())
    assert not plugin._store.whisper_scope("Bot-蓝鲸").list_files()
    plugin.context.get_config = lambda: {"platform": [{"id": platform}]}
    run(plugin.initialize())
    assert "旧记录" in run(plugin._store.whisper_scope(platform).read("note.md"))


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("old_state", ["on", "none", "readonly"])
def test_legacy_grants_do_not_affect_tools(tmp_path, shared, old_state):
    path = tmp_path / "state" / "whisper_grants.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"Bot-A": {"10001": old_state}}))
    plugin = make_plugin(tmp_path)
    plugin.shared.configure("Bot-A", shared)
    alice = FakeEvent("Bot-A", "10001")
    bob = FakeEvent("Bot-A", "10002")
    group = FakeEvent("Bot-A", "10003", umo="Bot-A:GroupMessage:123", group_id="123")
    assert "已写入" in run(
        plugin.memory_write(alice, "whisper", "a.md", "note", "伞", "伞在门口")
    )
    assert "伞在门口" in run(plugin.memory_read(bob, "whisper", "a.md"))
    assert "已修改" in run(
        plugin.memory_edit(group, "whisper", "a.md", "append", "", "红色")
    )
    assert "红色" in run(plugin.memory_search(alice, "红色", scope="whisper"))
    assert "已删除" in run(plugin.memory_delete(bob, "whisper", "a.md"))
    assert "不存在" in run(plugin.memory_read(group, "whisper", "a.md"))
    assert json.loads(path.read_text())["Bot-A"]["10001"] == old_state


def test_partial_upgrade_does_not_duplicate_numbered_files(tmp_path):
    plugin = make_plugin(tmp_path)
    old = seed(plugin, "Bot-A:FriendMessage:10001", "第二份")
    dst = plugin._store.whisper_scope("Bot-A")
    run(dst.write("note.md", thing("note", body="第一份")))
    run(dst.write("note-2.md", run(old.read("note.md"))))
    run(plugin.initialize())
    assert set(dst.list_files()) == {"note.md", "note-2.md"}


def test_platform_rename_includes_category(tmp_path):
    from support import import_core

    plugin = make_plugin(tmp_path)
    src = plugin._store.whisper_scope("Bot-A")
    run(src.write("walk.md", thing("memory", body="海边散步")))
    transfer = import_core("transfer").MemoryTransfer(plugin._store, plugin._registry)
    run(transfer.remap_platform("Bot-A", "Bot-B", mode="copy"))
    assert "海边散步" in run(plugin._store.whisper_scope("Bot-B").read("walk.md"))
    assert src.exists("walk.md")
