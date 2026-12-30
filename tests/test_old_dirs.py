"""数据目录里不认识的旧目录直接忽略：不读、不写、不删，也不报错。"""

from __future__ import annotations

from support import FakeEvent, make_plugin, pkg_memstore, run, thing

from test_web_api import query, raw, route, setup


def _make_old_dirs(tmp_path):
    marker_dirs = [
        tmp_path / "archive",
        tmp_path / "session",
        tmp_path / "people",
        tmp_path / "global",
        tmp_path / "memories" / "archive",
        tmp_path / "memories" / "unknown-layer",
        tmp_path / "memories" / "session" / "not a valid key",
    ]
    for directory in marker_dirs:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "old.md").write_text("旧目录里的内容", "utf-8")
    return marker_dirs


def test_unknown_old_dirs_are_ignored_and_left_untouched(tmp_path):
    markers = _make_old_dirs(tmp_path)
    store = pkg_memstore.MemoryStore(tmp_path / "memories")
    assert store.notebook_keys() == []
    assert store.whisper_keys() == []
    assert not (store.board_scope().root / "old.md").exists()

    run(store.board_scope().write("notice.md", thing("notice", body="新告示")))
    for directory in markers:
        assert (directory / "old.md").read_text("utf-8") == "旧目录里的内容"


def test_plugin_scopes_and_opening_ignore_old_dirs(tmp_path):
    _make_old_dirs(tmp_path)
    plugin = make_plugin(tmp_path)
    event = FakeEvent("Bot-A")
    rt = __import__("support").main.RuntimeSession()
    opening = run(plugin._index_block(rt, event))
    assert opening is None or "旧目录里的内容" not in opening
    board = plugin._store.board_scope()
    assert board.list_files() == []


def test_management_routes_ignore_old_dirs(tmp_path):
    markers = _make_old_dirs(tmp_path)
    _, dashboard = setup(tmp_path)

    overview = raw(route(dashboard, "overview"))
    assert overview["board"]["fileCount"] == 0
    assert overview["notebooks"] == [] and all(row["category"] and not row["fileCount"] for row in overview["whispers"])

    query(scope="board")
    detail = raw(route(dashboard, "scope_detail"))
    assert detail["files"] == [] and detail["forgotten"] == []
    assert detail["trashCount"] == 0

    query(scope="notebook", key="Bot-A")
    detail = raw(route(dashboard, "scope_detail"))
    assert detail["files"] == [] and detail["forgotten"] == []

    migrate = raw(route(dashboard, "migrate_info"))
    assert migrate["platforms"] == []
    assert migrate["adapters"] == ["Bot-A"]

    # 管理页只看三层记忆目录，旧目录原样不动
    for directory in markers:
        assert (directory / "old.md").read_text("utf-8") == "旧目录里的内容"
