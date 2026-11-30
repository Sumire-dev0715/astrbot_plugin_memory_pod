"""管理页保留功能的接口：详情、搜索、历史、回收站、索引、上下文、迁移。"""

from __future__ import annotations

from support import (
    pkg_context_stats,
    pkg_memstore,
    pkg_whisper_state,
    run,
    thing,
)

from test_web_api import body, call, query, raw, route, setup


def test_file_detail_and_search(tmp_path):
    plugin, dashboard = setup(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    call(notebook.write("note.md", thing("note", description="作息", body="早睡早起")))
    query(scope="notebook", key="Bot-A", file="note.md")
    data = raw(route(dashboard, "file_detail"))
    assert data["description"] == "作息"
    assert "早睡早起" in data["body"]

    query(scope="notebook", key="Bot-A", q="早睡", file="other.md", end_date="2000-01-01")
    assert raw(route(dashboard, "search")) == {
        "results": [{"file": "note.md", "excerpt": "早睡早起"}]
    }
    query(scope="notebook", key="Bot-A", q="作息 早睡")
    assert raw(route(dashboard, "search")) == {
        "results": [{"file": "note.md", "excerpt": "description: 作息"}]
    }


def test_forgotten_view_restore_and_delete(tmp_path):
    plugin, dashboard = setup(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    call(notebook.write("note.md", thing("note", body="正文")))
    call(notebook.forget("note.md"))
    query(scope="notebook", key="Bot-A", file="note.md")
    assert route(dashboard, "forgotten_file")["status"] == "ok"
    body({"scope": "notebook", "key": "Bot-A", "file": "note.md"})
    assert route(dashboard, "forgotten_restore")["status"] == "ok"
    assert call(notebook.read("note.md"))

    body({"scope": "notebook", "key": "Bot-A", "file": "note.md"})
    call(notebook.forget("note.md"))
    assert route(dashboard, "forgotten_delete")["status"] == "ok"
    assert notebook.trash_entries()


def test_history_versions_file_and_restore(tmp_path):
    plugin, dashboard = setup(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    call(notebook.write("note.md", thing("note", body="第一版")))
    call(notebook.write("note.md", thing("note", body="第二版")))
    query(scope="notebook", key="Bot-A", file="note.md")
    versions = raw(route(dashboard, "history_versions"))["versions"]
    assert versions
    version = versions[-1]["version"]
    query(scope="notebook", key="Bot-A", file="note.md", version=version)
    assert "第一版" in raw(route(dashboard, "history_file"))["content"]
    body({"scope": "notebook", "key": "Bot-A", "file": "note.md", "version": version})
    assert route(dashboard, "history_restore")["status"] == "ok"
    assert "第一版" in call(notebook.read("note.md"))


def test_trash_file_and_delete(tmp_path):
    plugin, dashboard = setup(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    call(notebook.write("note.md", thing("note", body="正文")))
    call(notebook.delete("note.md"))
    query(scope="notebook", key="Bot-A")
    entries = raw(route(dashboard, "trash_entries"))["entries"]
    entry = entries[0]["entry"]
    query(scope="notebook", key="Bot-A", entry=entry)
    data = raw(route(dashboard, "trash_file"))
    assert "正文" in data["content"]
    body({"scope": "notebook", "key": "Bot-A", "entry": entry})
    assert route(dashboard, "trash_delete")["status"] == "ok"
    assert notebook.trash_entries() == []


def test_index_rebuild_only(tmp_path):
    plugin, dashboard = setup(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    call(notebook.write("note.md", thing("note", description="甲", body="内容")))
    # 手工编辑索引的接口已经删除（PLAN 3.12.3），只能改磁盘上的旧索引再重建
    (notebook.root / "MEMORY.md").write_text("- [note](note.md) — 手工\n", encoding="utf-8")
    body({"scope": "notebook", "key": "Bot-A"})
    data = raw(route(dashboard, "index_rebuild"))
    assert data["count"] == 1
    assert "手工" not in call(notebook.read("MEMORY.md"))
    routes = {path for path, _method, _handler, _desc in dashboard._routes()}
    assert "index/save" not in routes
    assert not hasattr(dashboard, "index_save")


def test_trash_list_never_shows_index_copies(tmp_path):
    plugin, dashboard = setup(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    call(notebook.write("note.md", thing("note", body="正文")))
    call(notebook.delete("note.md"))
    trash = notebook.root / ".trash"
    trash.mkdir(exist_ok=True)
    old_index = trash / "20260101-000000-000__MEMORY.md"
    old_index.write_text("# 旧索引\n", encoding="utf-8")

    query(scope="notebook", key="Bot-A")
    entries = raw(route(dashboard, "trash_entries"))["entries"]
    assert [item["file"] for item in entries] == ["note.md"]
    # 恢复旧索引的分支已经删掉：这条副本既看不到，也恢复不了
    body({"scope": "notebook", "key": "Bot-A", "entry": old_index.name})
    assert route(dashboard, "trash_restore")["status"] == "error"
    assert "# 旧索引" not in (call(notebook.read("MEMORY.md")) or "")
    assert old_index.is_file()


def test_whisper_context_remark_and_purge(tmp_path):
    plugin, dashboard = setup(tmp_path)
    umo = "Bot-A:FriendMessage:1"
    key = pkg_memstore.safe_key(umo)
    plugin._sessions[umo] = type(
        "Runtime",
        (),
        {"stats": pkg_context_stats.ContextStats(parts={"system": 10}, estimate=10)},
    )()
    query(key=key)
    data = raw(route(dashboard, "whisper_context"))
    assert data["live"] is True
    assert data["parts"]["system"] == 10

    body({"key": key, "remark": "小明"})
    assert route(dashboard, "whisper_remark")["status"] == "ok"
    assert plugin._registry.get(key).remark == "小明"

    call(plugin._store.whisper_scope(key).write("secret.md", thing("secret", body="正文")))
    body({"key": key, "target": "all"})
    assert route(dashboard, "whisper_purge")["status"] == "ok"
    assert call(plugin._store.whisper_scope(key).read("secret.md")) is None


def test_migrate_info_and_platform_dry_run(tmp_path):
    plugin, dashboard = setup(tmp_path)
    call(plugin._store.notebook_scope("Bot-A").write("note.md", thing("note", body="内容")))
    data = raw(route(dashboard, "migrate_info"))
    assert any(item["platform"] == "Bot-A" for item in data["platforms"])

    body(
        {
            "from": "Bot-A",
            "to": "Bot-B",
            "mode": "move",
            "includeNotebook": True,
            "dryRun": True,
        }
    )
    result = route(dashboard, "migrate_platform")
    assert result["status"] == "ok"
    assert result["data"]["items"]
    # dry run 不落盘
    assert call(plugin._store.notebook_scope("Bot-A").read("note.md"))


def test_export_board_and_notebook_scopes(tmp_path):
    plugin, dashboard = setup(tmp_path)
    call(
        plugin._store.board_scope().write(
            "notice.md", thing("notice", body="告示", signature="管理员")
        )
    )
    call(plugin._store.notebook_scope("Bot-A").write("note.md", thing("note", body="内容")))
    body({"scopes": [{"scope": "board"}, {"scope": "notebook", "key": "Bot-A"}]})
    prepared = route(dashboard, "export_prepare")
    assert prepared["status"] == "ok", prepared
    token = raw(prepared)["token"]
    query(token=token)
    bundle = route(dashboard, "export_file")
    assert {item["scope"] for item in bundle["scopes"]} == {"board", "notebook"}


def test_file_forget_and_purge_routes(tmp_path):
    plugin, dashboard = setup(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    call(notebook.write("note.md", thing("note", body="正文")))
    body({"scope": "notebook", "key": "Bot-A", "file": "note.md"})
    assert route(dashboard, "file_forget")["status"] == "ok"
    assert notebook.has_forgotten("note.md")
    body({"scope": "notebook", "key": "Bot-A", "file": "note.md"})
    assert route(dashboard, "file_purge")["status"] == "ok"
    assert run(notebook.read_forgotten("note.md")) is None


def test_rename_file_keeps_content(tmp_path):
    plugin, dashboard = setup(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    call(notebook.write("old.md", thing("old", description="旧", body="正文")))
    mtime = notebook.mtime("old.md")
    body(
        {
            "scope": "notebook",
            "key": "Bot-A",
            "file": "new.md",
            "oldFile": "old.md",
            "mode": "fields",
            "type": "note",
            "description": "新",
            "body": "正文",
            "baseMtime": mtime,
        }
    )
    assert route(dashboard, "file_save")["status"] == "ok"
    assert run(notebook.read("old.md")) is None
    assert "正文" in run(notebook.read("new.md"))


def test_migrate_scope_dry_run(tmp_path):
    plugin, dashboard = setup(tmp_path)
    call(plugin._store.notebook_scope("Bot-A").write("note.md", thing("note", body="内容")))
    body(
        {
            "from": {"scope": "notebook", "key": "Bot-A"},
            "to": {"umo": "Bot-A:GroupMessage:9"},
            "dryRun": True,
        }
    )
    result = route(dashboard, "migrate_scope")
    assert result["status"] == "ok", result
    assert result["data"]["counts"]["added"] == 1
    assert run(plugin._store.whisper_scope(pkg_memstore.safe_key("Bot-A:GroupMessage:9")).read("note.md")) is None


def _private_key(umo: str) -> str:
    return pkg_memstore.safe_key(umo)


def test_migrate_scope_requires_open_whisper_target(tmp_path):
    """批量迁移和单文件移动一样：目标悄悄话不是「开」就拒绝（PLAN 3.13.3）。"""
    plugin, dashboard = setup(tmp_path)
    call(
        plugin._store.notebook_scope("Bot-A").write(
            "note.md", thing("note", body="内容")
        )
    )
    umo = "Bot-A:FriendMessage:10001"
    key = _private_key(umo)
    plugin._whisper_grants.set_state("Bot-A", "10001", pkg_whisper_state.STATE_NONE)

    body(
        {
            "from": {"scope": "notebook", "key": "Bot-A"},
            "to": {"scope": "whisper", "key": key},
            "dryRun": True,
        }
    )
    preview = route(dashboard, "migrate_scope")
    assert preview["status"] == "error"
    assert "开" in preview["message"]

    body(
        {
            "from": {"scope": "notebook", "key": "Bot-A"},
            "to": {"scope": "whisper", "key": key},
            "mode": "move",
        }
    )
    moved = route(dashboard, "migrate_scope")
    assert moved["status"] == "error"
    assert run(plugin._store.notebook_scope("Bot-A").read("note.md"))
    assert not run(plugin._store.whisper_scope_by_key(key).read("note.md"))

    plugin._whisper_grants.set_state("Bot-A", "10001", pkg_whisper_state.STATE_ON)
    body(
        {
            "from": {"scope": "notebook", "key": "Bot-A"},
            "to": {"scope": "whisper", "key": key},
        }
    )
    allowed = route(dashboard, "migrate_scope")
    assert allowed["status"] == "ok", allowed
    assert run(plugin._store.whisper_scope_by_key(key).read("note.md"))


def test_migrate_scope_requires_open_target_for_new_umo(tmp_path):
    """页面里手填的新会话 UMO 也要先打开授权，不能凭一个 key 新建悄悄话。"""
    plugin, dashboard = setup(tmp_path)
    call(
        plugin._store.notebook_scope("Bot-A").write(
            "note.md", thing("note", body="内容")
        )
    )
    body(
        {
            "from": {"scope": "notebook", "key": "Bot-A"},
            "to": {"scope": "whisper", "umo": "Bot-A:FriendMessage:10002"},
        }
    )
    result = route(dashboard, "migrate_scope")
    assert result["status"] == "error"
    assert "开" in result["message"]
    assert not run(
        plugin._store.whisper_scope_by_key(
            _private_key("Bot-A:FriendMessage:10002")
        ).read("note.md")
    )


def test_migrate_file_rejects_unrecognized_whisper_key(tmp_path):
    """还原不出私聊/群聊身份的 key 不能当成群聊放行。"""
    plugin, dashboard = setup(tmp_path)
    call(
        plugin._store.notebook_scope("Bot-A").write(
            "note.md", thing("note", body="内容")
        )
    )
    body(
        {
            "from": {"scope": "notebook", "key": "Bot-A"},
            "to": {"scope": "whisper", "key": "unrecognized_key"},
            "file": "note.md",
            "conflict": "overwrite",
            "dryRun": True,
        }
    )

    result = route(dashboard, "migrate_file")

    assert result["status"] == "error"
    assert "私聊" in result["message"]
    assert not plugin._store.whisper_scope_by_key("unrecognized_key").exists(
        "note.md"
    )


def test_import_into_none_whisper_becomes_readonly(tmp_path):
    """导入是管理员恢复备份；写进「无」的悄悄话后要记成只读，不留「无却有内容」。"""
    plugin, dashboard = setup(tmp_path)
    source_umo = "Bot-A:FriendMessage:10001"
    source_key = _private_key(source_umo)
    call(
        plugin._store.whisper_scope_by_key(source_key).write(
            "secret.md", thing("secret", body="A 的秘密")
        )
    )
    body({"scopes": [{"scope": "whisper", "key": source_key}]})
    token = raw(route(dashboard, "export_prepare"))["token"]
    query(token=token)
    bundle = route(dashboard, "export_file")

    target_umo = "Bot-A:FriendMessage:10002"
    target_key = _private_key(target_umo)
    plugin._whisper_grants.set_state("Bot-A", "10002", pkg_whisper_state.STATE_NONE)
    bundle["scopes"][0]["key"] = target_key
    bundle["scopes"][0]["session"] = {"umo": target_umo}

    body({"bundle": bundle, "policy": "newer"})
    preview = route(dashboard, "import_preview")
    assert preview["status"] == "ok"
    body({"token": raw(preview)["token"], "policy": "newer"})
    applied = route(dashboard, "import_apply")

    assert applied["status"] == "ok", applied
    assert run(plugin._store.whisper_scope_by_key(target_key).read("secret.md"))
    assert (
        plugin._whisper_grants.state("Bot-A", "10002")
        == pkg_whisper_state.STATE_READONLY
    )
