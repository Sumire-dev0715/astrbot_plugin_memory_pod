"""悄悄话按人授权（PLAN 3.13.3）：状态文件、一次性迁移与重复加载。"""

from __future__ import annotations

import json

from support import (
    FakeContext,
    main,
    pkg_memstore,
    pkg_registry,
    pkg_whisper_state,
    run,
    thing,
)

PRIVATE_A = "Bot-A:FriendMessage:10001"
PRIVATE_B = "Bot-A:FriendMessage:10002"
GROUP = "Bot-A:GroupMessage:900"


def _key(umo: str) -> str:
    return pkg_memstore.safe_key(umo)


def _seed_whisper(base, umo: str, files: int = 1) -> str:
    store = pkg_memstore.MemoryStore(base / "memories").whisper_scope(_key(umo))
    store.root.mkdir(parents=True, exist_ok=True)
    for index in range(files):
        run(
            store.write(
                f"secret-{index}.md",
                thing(f"secret-{index}", body="合成悄悄话"),
            )
        )
    return _key(umo)


def _seed_registry(base, *umos: str) -> pkg_registry.SessionRegistry:
    registry = pkg_registry.SessionRegistry(base / "sessions.json")
    for umo in umos:
        registry.touch(_key(umo), umo, name=umo.rsplit(":", 1)[-1])
    registry.flush()
    return registry


def _load_plugin(monkeypatch, base):
    monkeypatch.setattr(
        main.MemoryPodPlugin, "_resolve_data_dir", staticmethod(lambda: base)
    )
    return main.MemoryPodPlugin(FakeContext(), {})


def test_state_file_lives_under_plugin_state_dir(tmp_path, monkeypatch):
    base = tmp_path / "data"
    plugin = _load_plugin(monkeypatch, base)
    assert plugin._whisper_grants.path == (
        base / "state" / pkg_whisper_state.FILENAME
    )
    assert plugin._whisper_grants.migrated() is True


def test_migrate_marks_private_with_data_readonly(tmp_path, monkeypatch):
    base = tmp_path / "data"
    _seed_registry(base, PRIVATE_A, PRIVATE_B, GROUP)
    _seed_whisper(base, PRIVATE_A)
    _seed_whisper(base, PRIVATE_B, files=0)
    _seed_whisper(base, GROUP)

    plugin = _load_plugin(monkeypatch, base)
    grants = plugin._whisper_grants
    assert grants.state("Bot-A", "10001") == pkg_whisper_state.STATE_READONLY
    # 没有悄悄话内容的私聊、群聊都是「无」
    assert grants.state("Bot-A", "10002") == pkg_whisper_state.STATE_NONE
    assert grants.state("Bot-A", "900") == pkg_whisper_state.STATE_NONE
    payload = json.loads(grants.path.read_text("utf-8"))
    assert payload["migrated"] is True
    assert payload["bots"] == {"Bot-A": {"10001": "readonly"}}


def test_migrate_handles_legacy_key_without_registry(tmp_path, monkeypatch):
    """升级前留下的悄悄话目录没有登记记录，也要从目录名还原出私聊对象。"""
    base = tmp_path / "data"
    _seed_whisper(base, PRIVATE_A)
    plugin = _load_plugin(monkeypatch, base)
    assert (
        plugin._whisper_grants.state("Bot-A", "10001")
        == pkg_whisper_state.STATE_READONLY
    )


def test_migration_runs_only_once_and_keeps_later_choices(tmp_path, monkeypatch):
    base = tmp_path / "data"
    _seed_whisper(base, PRIVATE_A)
    first = _load_plugin(monkeypatch, base)
    assert (
        first._whisper_grants.state("Bot-A", "10001")
        == pkg_whisper_state.STATE_READONLY
    )
    assert first._whisper_grants.set_state(
        "Bot-A", "10001", pkg_whisper_state.STATE_ON
    )

    # 重复加载不出错，也不会把用户后来打开的对象改回只读
    for _ in range(2):
        again = _load_plugin(monkeypatch, base)
        assert again._whisper_grants.migrated() is True
        assert (
            again._whisper_grants.state("Bot-A", "10001")
            == pkg_whisper_state.STATE_ON
        )
    assert again._whisper_grants.migrate([("Bot-A", "10001")]) == 0


def test_grants_roundtrip_and_none_is_explicit(tmp_path):
    path = tmp_path / "state" / pkg_whisper_state.FILENAME
    grants = pkg_whisper_state.WhisperGrants(path, default=pkg_whisper_state.STATE_ON)
    assert grants.state("Bot-A", "10001") == pkg_whisper_state.STATE_ON
    assert grants.set_state("Bot-A", "10001", pkg_whisper_state.STATE_READONLY)
    assert not grants.set_state(
        "Bot-A", "10001", pkg_whisper_state.STATE_READONLY
    )

    reloaded = pkg_whisper_state.WhisperGrants(path)
    assert (
        reloaded.state("Bot-A", "10001")
        == pkg_whisper_state.STATE_READONLY
    )
    # 默认是「开」时关闭：必须明确记成「无」，不能回落到默认
    assert reloaded.set_state("Bot-A", "10001", pkg_whisper_state.STATE_NONE)
    payload = json.loads(path.read_text("utf-8"))
    assert payload["bots"] == {"Bot-A": {"10001": "none"}}
    assert (
        pkg_whisper_state.WhisperGrants(path, default=pkg_whisper_state.STATE_ON).state(
            "Bot-A", "10001"
        )
        == pkg_whisper_state.STATE_NONE
    )


def test_corrupt_state_file_falls_back_to_none(tmp_path):
    path = tmp_path / "state" / pkg_whisper_state.FILENAME
    path.parent.mkdir(parents=True)
    path.write_text("不是 JSON", encoding="utf-8")
    grants = pkg_whisper_state.WhisperGrants(path)
    assert grants.state("Bot-A", "10001") == pkg_whisper_state.STATE_NONE
    # 迁移能覆盖坏文件，重新建一份
    assert grants.migrate([("Bot-A", "10001")]) == 1
    assert grants.state("Bot-A", "10001") == pkg_whisper_state.STATE_READONLY


def test_unknown_state_is_rejected(tmp_path):
    grants = pkg_whisper_state.WhisperGrants(tmp_path / "grants.json")
    try:
        grants.set_state("Bot-A", "10001", "secret")
    except ValueError:
        pass
    else:  # pragma: no cover - 跑到这里说明校验丢了
        raise AssertionError("未知状态没有被拒绝")
