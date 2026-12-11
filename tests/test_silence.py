"""沉默工具：结束本回合、不产生回复正文，也不改动会话历史。"""

from __future__ import annotations

import copy
import types

import pytest

from support import FakeEvent, main, make_plugin, pkg_silence, run


def _reply(text="用户会看到的草稿", reasoning="思考过程"):
    return types.SimpleNamespace(
        completion_text=text,
        result_chain=object(),
        reasoning_content=reasoning,
    )


@pytest.mark.parametrize(
    ("umo", "group_id"),
    [
        ("Bot-A:FriendMessage:10001", ""),
        ("Bot-A:GroupMessage:900", "900"),
    ],
)
def test_silence_tool_works_in_private_and_group_chats(tmp_path, umo, group_id):
    plugin = make_plugin(tmp_path)
    event = FakeEvent("Bot-A", "10001", umo=umo, group_id=group_id)

    assert run(plugin.silence(event)) == pkg_silence.RECEIPT
    assert event.get_extra(pkg_silence.SILENCE_FLAG) is True
    assert event.get_extra(pkg_silence.STOP_FLAG) is True


def test_disabled_silence_refuses_without_setting_any_flag(tmp_path):
    plugin = make_plugin(tmp_path, enable_silence=False)
    event = FakeEvent()

    assert run(plugin.silence(event)) == pkg_silence.DISABLED_RECEIPT
    assert event.get_extra(pkg_silence.SILENCE_FLAG) is None
    assert event.get_extra(pkg_silence.STOP_FLAG) is None
    assert event.get_extra(pkg_silence.SUPPRESSED_FLAG) is None


def test_memory_switch_off_also_disables_silence(tmp_path):
    """沉默跟随「启用长期记忆」总开关，与压缩开关互不影响。"""
    plugin = make_plugin(tmp_path, enable_memory=False)
    event = FakeEvent()

    assert run(plugin.silence(event)) == pkg_silence.DISABLED_RECEIPT
    assert event.get_extra(pkg_silence.SILENCE_FLAG) is None
    assert event.get_extra(pkg_silence.STOP_FLAG) is None


def test_on_agent_done_clears_reply_but_keeps_tool_history(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    messages = [
        {"role": "user", "content": "不用回我"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "memory_write",
                        "arguments": '{"scope": "notebook"}',
                    },
                },
                {
                    "id": "call-2",
                    "type": "function",
                    "function": {"name": "silence", "arguments": "{}"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "已写入 notebook/a.md"},
        {"role": "tool", "tool_call_id": "call-2", "content": pkg_silence.RECEIPT},
    ]
    before = copy.deepcopy(messages)
    run_context = types.SimpleNamespace(messages=messages)
    response = _reply()

    run(plugin.silence(event))
    run(plugin.suppress_silence_reply(event, run_context, response))

    assert response.completion_text == ""
    assert response.result_chain is None
    assert response.reasoning_content is None
    assert event.get_extra(pkg_silence.REASONING_EXTRA) is None
    assert event.get_extra(pkg_silence.SUPPRESSED_FLAG) is True
    assert event.get_extra(pkg_silence.SILENCE_FLAG) is None
    assert run_context.messages is messages
    assert run_context.messages == before


def test_on_agent_done_without_silence_keeps_the_reply(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    messages = [{"role": "user", "content": "你好"}]
    run_context = types.SimpleNamespace(messages=messages)
    response = _reply(text="正常回复", reasoning="正常推理")

    run(plugin.suppress_silence_reply(event, run_context, response))

    assert response.completion_text == "正常回复"
    assert response.result_chain is not None
    assert response.reasoning_content == "正常推理"
    assert event.get_extra(pkg_silence.SUPPRESSED_FLAG) is None
    assert run_context.messages is messages


def test_on_agent_done_hook_is_registered():
    assert getattr(
        main.MemoryPodPlugin.suppress_silence_reply,
        "__astrbot_on_agent_done__",
        False,
    )
