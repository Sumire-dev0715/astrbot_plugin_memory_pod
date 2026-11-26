"""悄悄话按人授权在工具层的强制（PLAN 3.13.3）。

三种状态 × 三个写工具都要有拒绝/放行；群聊行为不变；只读时读取、召回
和开头块照旧；开头块写明状态，状态一改就刷新，不变时逐字稳定。
"""

from __future__ import annotations

import pytest

from support import (
    FakeEvent,
    main,
    make_plugin,
    pkg_memstore,
    pkg_whisper_state,
    run,
    thing,
)

STATE_ON = pkg_whisper_state.STATE_ON
STATE_READONLY = pkg_whisper_state.STATE_READONLY
STATE_NONE = pkg_whisper_state.STATE_NONE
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
    return plugin._store.whisper_scope(
        pkg_memstore.safe_key(event.unified_msg_origin)
    )


def grant(plugin, state: str, target: str = "10001", platform: str = "Bot-A"):
    plugin._whisper_grants.set_state(platform, target, state)


def denied_rows(store) -> list[dict]:
    return [row for row in store.audit_entries() if row.get("action") == "deny"]


@pytest.mark.parametrize("state", [STATE_ON, STATE_READONLY, STATE_NONE])
@pytest.mark.parametrize("tool", ["write", "edit", "delete"])
def test_three_states_times_three_write_tools(tmp_path, state, tool):
    """三种状态 × 三个写工具：只有「开」放行，其余一律拒绝并留审计。"""
    plugin = make_plugin(tmp_path)
    event = private_event()
    store = whisper(plugin, event)
    grant(plugin, state)
    if tool in ("edit", "delete"):
        # 「只读」和「无」也可能有存量内容（迁移、管理页搬入）；拒绝不依赖内容
        run(store.write("secret.md", thing("secret", body="原有的悄悄话")))

    if tool == "write":
        result = run(
            plugin.memory_write(
                event, "whisper", "secret.md", "note", "摘要", "新的悄悄话"
            )
        )
    elif tool == "edit":
        result = run(
            plugin.memory_edit(
                event, "whisper", "secret.md", "append", "", "补充"
            )
        )
    else:
        result = run(plugin.memory_delete(event, "whisper", "secret.md", "清理"))

    if state == STATE_ON:
        assert ("已写入" if tool == "write" else "已修改" if tool == "edit" else "已删除") in result
        return

    label = "只读" if state == STATE_READONLY else "无"
    assert f"「{label}」" in result
    assert "小本本" in result and "不要记" in result
    if tool == "write":
        assert run(store.read("secret.md")) is None
    elif tool == "edit":
        assert "补充" not in run(store.read("secret.md"))
    else:
        assert run(store.read("secret.md")) is not None
    rows = denied_rows(store)
    assert rows, "拒绝要写进审计"
    assert rows[-1]["file"] == "secret.md"
    assert "悄悄话" in str(rows[-1].get("reason") or "")


@pytest.mark.parametrize("state", [STATE_READONLY, STATE_NONE])
def test_journal_writes_refused_without_open(tmp_path, state):
    """file=journal 写悄悄话同样被拒绝：日记也是悄悄话内容。"""
    plugin = make_plugin(tmp_path)
    event = private_event()
    store = whisper(plugin, event)
    grant(plugin, state)

    receipt = run(
        plugin.memory_edit(event, "whisper", "journal", "append", "", "私密流水")
    )
    assert "小本本" in receipt and "不要记" in receipt
    assert not [name for name in store.list_files() if name.startswith("journal-")]

    receipt = run(
        plugin.memory_write(
            event, "whisper", "journal", "note", "摘要", "私密流水"
        )
    )
    assert "小本本" in receipt and "不要记" in receipt
    assert len(denied_rows(store)) == 2


def test_journal_write_allowed_when_open(tmp_path):
    plugin = make_plugin(tmp_path)
    event = private_event()
    grant(plugin, STATE_ON)
    receipt = run(
        plugin.memory_edit(event, "whisper", "journal", "append", "", "私密流水")
    )
    assert "已写日记" in receipt
    store = whisper(plugin, event)
    assert [name for name in store.list_files() if name.startswith("journal-")]


def test_admin_also_needs_open(tmp_path):
    """管理员也要开了才有（PLAN 3.13.3）。"""
    plugin = make_plugin(tmp_path)
    event = private_event(admin=True)
    grant(plugin, STATE_NONE)
    receipt = run(
        plugin.memory_write(
            event, "whisper", "secret.md", "note", "摘要", "正文"
        )
    )
    assert "「无」" in receipt
    assert run(whisper(plugin, event).read("secret.md")) is None


def test_group_whisper_writes_are_not_restricted(tmp_path):
    """群聊的悄悄话行为不变：即使这个发送者的私聊状态是「无」，群聊照写。"""
    plugin = make_plugin(tmp_path)
    event = group_event()
    grant(plugin, STATE_NONE)
    store = whisper(plugin, event)

    assert "已写入 whisper/secret.md" in run(
        plugin.memory_write(
            event, "whisper", "secret.md", "note", "群里的事", "只在这个群"
        )
    )
    assert "已修改 whisper/secret.md" in run(
        plugin.memory_edit(event, "whisper", "secret.md", "append", "", "补充")
    )
    assert "已写日记" in run(
        plugin.memory_edit(event, "whisper", "journal", "append", "", "群里流水")
    )
    assert "已删除 whisper/secret.md" in run(
        plugin.memory_delete(event, "whisper", "secret.md", "清理")
    )
    assert not denied_rows(store)
    # 群聊的读取、召回照旧
    journal = next(name for name in store.list_files() if name.startswith("journal-"))
    assert "群里流水" in run(plugin.memory_read(event, "whisper", journal))
    assert journal in store.list_files()


def test_group_opening_block_has_no_whisper_status(tmp_path):
    """开头块的悄悄话状态只属于私聊；群聊没有这一段。"""
    plugin = make_plugin(tmp_path)
    group = group_event()
    grant(plugin, STATE_NONE)
    run(whisper(plugin, group).write("g.md", thing("g", body="群里的内容")))
    block = run(plugin._index_block(main.RuntimeSession(), group))
    assert block is not None
    assert "状态：" not in block

    private = private_event()
    block = run(plugin._index_block(main.RuntimeSession(), private))
    assert "状态：无" in block


def test_private_opening_block_states_and_refresh(tmp_path):
    """私聊开头块写明开 / 只读 / 无；状态改了就刷新，不变时逐字不变。"""
    plugin = make_plugin(tmp_path)
    event = private_event()
    rt = run(plugin._runtime(PRIVATE_UMO))
    grant(plugin, STATE_ON)
    first = run(plugin._index_block(rt, event))
    assert "状态：开" in first
    # 状态不变：逐轮逐字不变（PLAN 3.6 / 3.13.3）
    assert run(plugin._index_block(rt, event)) == first

    grant(plugin, STATE_READONLY)
    plugin.invalidate_scope("whisper", pkg_memstore.safe_key(PRIVATE_UMO))
    second = run(plugin._index_block(rt, event))
    assert "状态：只读" in second and second != first
    assert run(plugin._index_block(rt, event)) == second

    grant(plugin, STATE_NONE)
    plugin.invalidate_scope("whisper", pkg_memstore.safe_key(PRIVATE_UMO))
    third = run(plugin._index_block(rt, event))
    assert "状态：无" in third and third != second


def test_readonly_still_reads_recalls_and_pins_opening(tmp_path):
    """只读时 memory_read、召回与开头块索引照旧。"""
    plugin = make_plugin(tmp_path)
    event = private_event()
    store = whisper(plugin, event)
    run(
        store.write(
            "health.md",
            thing("health", description="小红的健康情况", body="最近睡得不好"),
        )
    )
    grant(plugin, STATE_READONLY)

    assert "最近睡得不好" in run(
        plugin.memory_read(event, "whisper", "health.md")
    )
    rt = main.RuntimeSession()
    opening = run(plugin._index_block(rt, event))
    assert "health.md" in opening and "状态：只读" in opening
    recall_block = run(
        plugin._recall_message(event, event.unified_msg_origin, "睡得不好", rt)
    )
    assert recall_block and "最近睡得不好" in recall_block
