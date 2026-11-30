"""真实请求路径：历史开头变化必须由 snapshot_stale 触发快照重建。"""

from __future__ import annotations

import types

from support import FakeEvent, import_core, main, make_plugin, run

pkg_injection_flow = import_core("injection_flow")
pkg_session_view = import_core("session_view")


def make_request(contexts, cid="conv-1"):
    return types.SimpleNamespace(
        prompt="你好",
        contexts=contexts,
        system_prompt="你是测试机器人。",
        conversation=types.SimpleNamespace(cid=cid),
        func_tool=None,
        image_urls=[],
        extra_user_content_parts=[],
    )


def test_history_truncation_rebuilds_through_snapshot_stale(tmp_path, monkeypatch):
    """截断后 _process_request 不再预先 clear_index，重建由 _index_block 判断。"""
    plugin = make_plugin(tmp_path)
    plugin._astrbot_window = lambda provider, umo: (0, "")
    plugin._astrbot_turn_limit = lambda umo=None: -1
    event = FakeEvent("Bot-A", sender_id="123")
    contexts = [
        {"role": "user", "content": "早"},
        {"role": "assistant", "content": "早"},
    ]
    run(plugin._process_request(event, make_request(contexts)))
    rt = plugin._sessions[event.unified_msg_origin]
    assert rt.index_loaded

    seen = []
    original_stale = pkg_session_view.snapshot_stale

    def spy(session, now, history_fingerprint, **kwargs):
        reasons = pkg_session_view.stale_reasons(
            session, now, history_fingerprint, **kwargs
        )
        seen.append(reasons)
        return original_stale(session, now, history_fingerprint, **kwargs)

    rebuilds = {"count": 0}
    original_notices = pkg_injection_flow.board_notices

    async def counting_notices(owner, now=None):
        rebuilds["count"] += 1
        return await original_notices(owner, now)

    monkeypatch.setattr(pkg_session_view, "snapshot_stale", spy)
    monkeypatch.setattr(pkg_injection_flow, "board_notices", counting_notices)

    changed = [
        {"role": "user", "content": "新的开头"},
        {"role": "assistant", "content": "早"},
    ]
    run(plugin._process_request(event, make_request(changed)))

    # 真实路径上 history 条件确实参与判断，并且确实重建了一次开头块
    assert any(
        pkg_session_view.STALE_HISTORY_CHANGED in reasons for reasons in seen
    )
    assert rebuilds["count"] == 1
    assert rt.history_head == main.context_stats.history_head(changed)


def test_index_block_rebuilds_only_when_contexts_head_changes(
    tmp_path, monkeypatch
):
    """直接调用 _index_block 时，同一历史逐字复用，历史开头变了才重建。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent("Bot-A", sender_id="123")
    rt = main.RuntimeSession()

    calls = {"count": 0}
    original_notices = pkg_injection_flow.board_notices

    async def counting_notices(owner, now=None):
        calls["count"] += 1
        return await original_notices(owner, now)

    monkeypatch.setattr(pkg_injection_flow, "board_notices", counting_notices)
    contexts = [
        {"role": "user", "content": "早"},
        {"role": "assistant", "content": "早"},
    ]
    first = run(plugin._index_block(rt, event, contexts))
    assert calls["count"] == 1
    assert run(plugin._index_block(rt, event, contexts)) == first
    assert calls["count"] == 1

    changed = [
        {"role": "user", "content": "新的开头"},
        {"role": "assistant", "content": "早"},
    ]
    run(plugin._index_block(rt, event, changed))
    assert calls["count"] == 2
