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


@pytest.mark.parametrize("state", [STATE_ON, STATE_READONLY, STATE_NONE])
def test_journal_writes_refused_in_whisper_whatever_the_grant(tmp_path, state):
    """日记只写在小本本（PLAN 3.13.5）：悄悄话开着也拒绝，回执指向小本本。"""
    plugin = make_plugin(tmp_path)
    event = private_event()
    store = whisper(plugin, event)
    grant(plugin, state)

    receipt = run(
        plugin.memory_edit(event, "whisper", "journal", "append", "", "私密流水")
    )
    assert "日记只写在小本本" in receipt and "没开就不记" in receipt
    assert not [name for name in store.list_files() if name.startswith("journal-")]

    receipt = run(
        plugin.memory_write(
            event, "whisper", "journal", "note", "摘要", "私密流水"
        )
    )
    assert "日记只写在小本本" in receipt
    receipt = run(
        plugin.memory_write(
            event, "whisper", "diary.md", "journal", "摘要", "私密流水"
        )
    )
    assert "日记只写在小本本" in receipt
    assert not [name for name in store.list_files() if name == "diary.md"]
    assert not [name for name in store.list_files() if name.startswith("journal-")]
    # 日记拒绝也留审计（3.13.3 的悄悄话写入被拒要留档）
    assert len(denied_rows(store)) == 3


def test_journal_append_in_whisper_refused_even_when_open(tmp_path):
    plugin = make_plugin(tmp_path)
    event = private_event()
    grant(plugin, STATE_ON)
    receipt = run(
        plugin.memory_edit(event, "whisper", "journal", "append", "", "私密流水")
    )
    assert "日记只写在小本本" in receipt
    assert not [
        name
        for name in whisper(plugin, event).list_files()
        if name.startswith("journal-")
    ]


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


def test_group_opening_block_has_no_whisper_status(tmp_path):
    """开头块的悄悄话状态只属于私聊；群聊没有这一段。"""
    plugin = make_plugin(tmp_path)
    group = group_event()
    grant(plugin, STATE_NONE)
    run(whisper(plugin, group).write("g.md", thing("g", body="群里的内容")))
    block = run(plugin._index_block(main.RuntimeSession(), group))
    assert block is None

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


def test_readonly_still_reads_and_recalls_independently(tmp_path):
    """只读时保留显式读取与召回，开头块只显示授权。"""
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
    assert "health.md" not in opening and "状态：只读" in opening
    recall_block = run(
        plugin._recall_message(event, event.unified_msg_origin, "睡得不好", rt)
    )
    assert recall_block and "最近睡得不好" in recall_block


@pytest.mark.parametrize("state", [STATE_READONLY, STATE_NONE])
def test_whisper_grant_does_not_block_notebook_board_or_notebook_journal(
    tmp_path, state
):
    """授权只管悄悄话：私聊里小本本、留言板与写进小本本的日记照常可写。"""
    plugin = make_plugin(tmp_path)
    event = private_event(admin=True)
    grant(plugin, state)

    assert "已写入 notebook/note.md" in run(
        plugin.memory_write(event, "notebook", "note.md", "note", "摘要", "小本本正文")
    )
    assert "已修改 notebook/note.md" in run(
        plugin.memory_edit(event, "notebook", "note.md", "append", "", "补充")
    )
    assert "已写日记 notebook/" in run(
        plugin.memory_edit(event, "notebook", "journal", "append", "", "日记正文")
    )
    assert "已写入 board/notice.md" in run(
        plugin.memory_write(event, "board", "notice.md", "note", "告示", "公告正文")
    )
    # 同一事件写悄悄话仍按状态拒绝
    label = "只读" if state == STATE_READONLY else "无"
    assert f"「{label}」" in run(
        plugin.memory_write(event, "whisper", "secret.md", "note", "摘要", "正文")
    )
    # 只有悄悄话那次留下拒绝审计
    assert len(denied_rows(whisper(plugin, event))) == 1
    assert not denied_rows(plugin._store.notebook_scope("Bot-A"))


def test_production_default_none_still_allows_notebook_and_board(tmp_path):
    """生产默认「无」时，私聊里的小本本、留言板与日记不受影响（回归）。"""
    plugin = make_plugin(tmp_path, whisper_default=STATE_NONE)
    event = private_event(admin=True)

    assert "已写入 notebook/note.md" in run(
        plugin.memory_write(event, "notebook", "note.md", "note", "摘要", "小本本正文")
    )
    assert "已写日记 notebook/" in run(
        plugin.memory_edit(event, "notebook", "journal", "append", "", "日记正文")
    )
    assert "已写入 board/notice.md" in run(
        plugin.memory_write(event, "board", "notice.md", "note", "告示", "公告正文")
    )
    receipt = run(
        plugin.memory_write(event, "whisper", "secret.md", "note", "摘要", "正文")
    )
    assert "「无」" in receipt and "小本本" in receipt
    assert not plugin._store.whisper_scope(
        pkg_memstore.safe_key(PRIVATE_UMO)
    ).exists("secret.md")


def test_grants_are_per_bot_for_the_same_person(tmp_path):
    """同一个 QQ 号在两台机器人上互不影响（授权按机器人 + 对方记）。"""
    plugin = make_plugin(tmp_path, whisper_default=STATE_NONE)
    event_a = FakeEvent("Bot-A", "10001")
    event_b = FakeEvent("Bot-B", "10001")
    grant(plugin, STATE_ON, platform="Bot-A")

    assert "已写入 whisper/secret.md" in run(
        plugin.memory_write(event_a, "whisper", "secret.md", "note", "摘要", "A 的悄悄话")
    )
    assert "「无」" in run(
        plugin.memory_write(event_b, "whisper", "secret.md", "note", "摘要", "B 的悄悄话")
    )
    assert not whisper(plugin, event_b).exists("secret.md")


def test_whisper_key_is_private_session_target_not_sender_id(tmp_path):
    """授权键取事件 UMO 里的对方 ID；webchat 这类会话 ID 不等于发送者 ID 的平台也能对上。"""
    plugin = make_plugin(tmp_path, whisper_default=STATE_NONE)
    umo = "webchat:FriendMessage:webchat!alice!cid"
    event = FakeEvent("webchat", "alice", umo=umo)
    grant(plugin, STATE_ON, platform="webchat", target="webchat!alice!cid")

    assert "已写入 whisper/secret.md" in run(
        plugin.memory_write(event, "whisper", "secret.md", "note", "摘要", "正文")
    )

    # 按发送者 ID（alice）记的授权不是这段私聊的键
    grant(plugin, STATE_NONE, platform="webchat", target="webchat!alice!cid")
    grant(plugin, STATE_ON, platform="webchat", target="alice")
    assert "「无」" in run(
        plugin.memory_write(event, "whisper", "other.md", "note", "摘要", "正文")
    )


def test_denied_audit_does_not_contain_content(tmp_path):
    """拒绝审计只记文件与原因，不把尝试写入的正文带进去。"""
    import json

    plugin = make_plugin(tmp_path)
    event = private_event()
    grant(plugin, STATE_NONE)
    secret = "审计里绝不能出现的合成正文"
    run(plugin.memory_write(event, "whisper", "secret.md", "note", "摘要", secret))
    rows = denied_rows(whisper(plugin, event))
    assert rows
    assert secret not in json.dumps(rows, ensure_ascii=False)
    assert "悄悄话" in rows[-1]["reason"]


@pytest.mark.parametrize("state", [STATE_READONLY, STATE_NONE])
def test_forgotten_whisper_is_read_but_not_restored_without_open(tmp_path, state):
    """状态不是「开」时读已遗忘的悄悄话只给内容，不恢复在册（3.13.3）。

    恢复会改动这段悄悄话的内容，属于写操作；只读与「无」都不允许。
    """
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
    assert store.has_forgotten("health.md")
    grant(plugin, state)

    for scope in ("whisper", "all"):
        result = run(plugin.memory_search(event, "健康情况", scope=scope, file="health"))
        assert "[whisper·已遗忘] health.md" in result
        assert "以前写下的健康情况" in result
        assert store.has_forgotten("health.md")

    receipt = run(plugin.memory_read(event, "whisper", " /health "))
    assert "以前写下的健康情况" in receipt
    assert "已遗忘状态" in receipt
    assert "刚刚已恢复在册" not in receipt
    assert not store.exists("health.md")
    assert not denied_rows(store)


def test_whisper_tools_reject_forgotten_links_to_another_conversation(tmp_path):
    plugin = make_plugin(tmp_path, enable_forgetting=True)
    event = private_event()
    foreign = whisper(plugin, FakeEvent("Bot-A", "20002"))
    run(foreign.write("other.md", thing("other", body="跨会话的私密内容")))
    current = whisper(plugin, event)
    forgotten = current.root / pkg_memstore.FORGOTTEN_DIRNAME
    forgotten.mkdir(parents=True)
    (forgotten / "linked.md").symlink_to(foreign.root / "other.md")

    for scope in ("whisper", "all"):
        result = run(plugin.memory_search(event, "私密内容", scope=scope, file="linked"))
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
    grant(plugin, STATE_ON)

    receipt = run(plugin.memory_read(event, "whisper", "health.md"))
    assert "以前写下的健康情况" in receipt
    assert "恢复在册" in receipt
    assert store.exists("health.md")


def test_other_message_type_cannot_bypass_whisper_grant(tmp_path):
    """OtherMessage 不是群聊，不能按「群聊不受限制」放行写悄悄话。"""
    plugin = make_plugin(tmp_path, whisper_default=STATE_NONE)
    event = FakeEvent(
        "Bot-A",
        "10001",
        umo="Bot-A:OtherMessage:10001",
    )
    store = plugin._store.whisper_scope(
        pkg_memstore.safe_key(event.unified_msg_origin)
    )

    receipt = run(
        plugin.memory_write(
            event, "whisper", "other.md", "note", "摘要", "不应写进悄悄话"
        )
    )

    assert "「无」" in receipt
    assert run(store.read("other.md")) is None
    assert denied_rows(store)


def test_journal_md_and_undated_journal_are_refused_in_whisper(tmp_path):
    """file=journal.md 与已有的无日期 type=journal 也不能在悄悄话里写。"""
    plugin = make_plugin(tmp_path)
    event = private_event()
    grant(plugin, STATE_ON)
    store = whisper(plugin, event)

    receipt = run(
        plugin.memory_write(
            event, "whisper", "journal.md", "note", "摘要", "正文"
        )
    )
    assert "日记只写在小本本" in receipt
    receipt = run(
        plugin.memory_edit(
            event, "whisper", "journal.md", "append", "", "追加"
        )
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
    receipt = run(
        plugin.memory_edit(event, "whisper", "diary", "append", "", "续写")
    )
    assert "日记只写在小本本" in receipt
    assert "续写" not in run(store.read("diary.md"))


def test_deleting_whisper_journal_does_not_change_opening_snapshot(tmp_path):
    """旧悄悄话日记始终不进入开头块，删除也不必重建快照。"""
    plugin = make_plugin(tmp_path)
    event = group_event()
    grant(plugin, STATE_ON)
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
        plugin.memory_delete(
            event, "whisper", "journal-2026-11-27.md", "清理旧日记"
        )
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
