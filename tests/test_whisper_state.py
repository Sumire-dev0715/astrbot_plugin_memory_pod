"""悄悄话按人授权（PLAN 3.13.3）：状态文件、一次性迁移与重复加载。"""

from __future__ import annotations

import json

from support import (
    FakeContext,
    FakeEvent,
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
    _seed_registry(base, PRIVATE_A)
    _seed_whisper(base, PRIVATE_A)
    plugin = _load_plugin(monkeypatch, base)
    assert plugin._whisper_grants.path == (
        base / "state" / pkg_whisper_state.FILENAME
    )
    assert plugin._whisper_grants.migrated() is True


def test_empty_data_dir_load_does_not_create_state_file(tmp_path, monkeypatch):
    """没有旧悄悄话时首次加载不写 state/whisper_grants.json（PLAN 3.13.3 的迁移只做一次）。"""
    base = tmp_path / "data"
    plugin = _load_plugin(monkeypatch, base)
    assert plugin._whisper_grants.path.exists() is False
    assert plugin._whisper_grants.migrated() is False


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


def test_state_does_not_read_the_file_after_construction(tmp_path):
    """构造时读一次状态文件；之后 state() 只查内存，不在事件循环里读盘。"""
    path = tmp_path / "state" / pkg_whisper_state.FILENAME
    grants = pkg_whisper_state.WhisperGrants(path)
    assert grants.set_state("Bot-A", "10001", pkg_whisper_state.STATE_ON)
    path.unlink()
    assert (
        grants.state("Bot-A", "10001") == pkg_whisper_state.STATE_ON
    )


def test_resolve_private_key_recovers_non_ascii_platform():
    """目录名还原不出真平台时，用候选平台 ID 核对哈希。"""
    umo = "Bot-深海小鲸:FriendMessage:10001"
    key = pkg_memstore.safe_key(umo)
    assert pkg_registry.resolve_private_key(key, []) == (
        "",
        pkg_registry.KIND_PRIVATE,
        "10001",
    )
    assert pkg_registry.resolve_private_key(key, ["Bot-A", "Bot-深海小鲸"]) == (
        "Bot-深海小鲸",
        pkg_registry.KIND_PRIVATE,
        "10001",
    )


def test_migrate_resolves_non_ascii_platform_from_config(tmp_path, monkeypatch):
    """旧目录没有登记记录时，用 AstrBot 配置里的真实平台 ID 还原并记为只读。"""
    base = tmp_path / "data"
    umo = "Bot-深海小鲸:FriendMessage:10001"
    _seed_whisper(base, umo)
    monkeypatch.setattr(
        main.MemoryPodPlugin,
        "_astrbot_config",
        lambda self, umo=None: {"platform": [{"id": "Bot-深海小鲸"}]},
    )
    plugin = _load_plugin(monkeypatch, base)
    assert (
        plugin._whisper_grants.state("Bot-深海小鲸", "10001")
        == pkg_whisper_state.STATE_READONLY
    )
    payload = json.loads(plugin._whisper_grants.path.read_text("utf-8"))
    assert payload["bots"] == {"Bot-深海小鲸": {"10001": "readonly"}}


def test_migrate_skips_unrecoverable_legacy_identity(tmp_path, monkeypatch):
    """平台名和对方 ID 都含非 ASCII 时还原不出来：跳过，不写猜出来的平台。"""
    base = tmp_path / "data"
    umo = "Bot-深海小鲸:FriendMessage:用户甲"
    _seed_whisper(base, umo)
    monkeypatch.setattr(
        main.MemoryPodPlugin,
        "_astrbot_config",
        lambda self, umo=None: {"platform": [{"id": "Bot-深海小鲸"}]},
    )
    plugin = _load_plugin(monkeypatch, base)
    # 没有可登记的对象：不写状态文件，也不写猜出来的平台
    assert plugin._whisper_grants.path.exists() is False
    assert (
        plugin._whisper_grants.state("Bot-深海小鲸", "用户甲")
        == pkg_whisper_state.STATE_NONE
    )


def test_first_message_migrates_unrecoverable_legacy_dir(tmp_path, monkeypatch):
    """加载时还原不出身份的旧目录，第一次收到消息时补记为只读。"""
    base = tmp_path / "data"
    umo = "Bot-深海小鲸:FriendMessage:用户甲"
    _seed_whisper(base, umo)
    monkeypatch.setattr(
        main.MemoryPodPlugin,
        "_astrbot_config",
        lambda self, umo=None: {"platform": [{"id": "Bot-深海小鲸"}]},
    )
    plugin = _load_plugin(monkeypatch, base)
    assert plugin._whisper_grants.state("Bot-深海小鲸", "用户甲") == "none"

    event = FakeEvent("Bot-深海小鲸", "用户甲", umo=umo)
    assert (
        plugin._whisper_grant_state(event) == pkg_whisper_state.STATE_READONLY
    )
    assert (
        plugin._whisper_grants.state("Bot-深海小鲸", "用户甲")
        == pkg_whisper_state.STATE_READONLY
    )


def test_first_message_without_content_stays_none(tmp_path, monkeypatch):
    """没登记过也没有悄悄话内容的私聊，第一句话不会凭空变成只读。"""
    base = tmp_path / "data"
    plugin = _load_plugin(monkeypatch, base)
    event = FakeEvent("Bot-A", "10001", umo="Bot-A:FriendMessage:10001")
    assert plugin._whisper_grant_state(event) == pkg_whisper_state.STATE_NONE
    assert not plugin._whisper_grants.has_entry("Bot-A", "10001")
