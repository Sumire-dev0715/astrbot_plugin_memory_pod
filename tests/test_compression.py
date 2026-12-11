"""用当前会话模型压缩上下文：接近上限才替换，失败交给 AstrBot 兜底。"""

from __future__ import annotations

import copy
import logging
import types

import pytest

from support import FakeEvent, main, make_plugin, pkg_compression, run

SUMMARY_PREFIX = "Our previous history conversation summary: "
# 1200 个汉字约 720 token；窗口 1000 时超过 70%
LONG_TEXT = "旧对话" * 400


def _role(message):
    if isinstance(message, dict):
        return message.get("role")
    return getattr(message, "role", None)


class FakeSessionProvider:
    """当前会话提供商的替身：记录调用，按构造时的回复返回。"""

    def __init__(self, reply="对话摘要：关系、情绪、约定和未完成的话题。"):
        self.reply = reply
        self.provider_config = {"modalities": ["text"], "max_context_tokens": 1000}
        self.calls: list[dict] = []

    def get_model(self):
        return "fake-session-model"

    async def text_chat(self, prompt=None, contexts=None, **kwargs):
        self.calls.append(
            {"prompt": prompt, "contexts": contexts, "kwargs": kwargs}
        )
        return types.SimpleNamespace(completion_text=self.reply)


class FakeCompressor:
    """AstrBot LLMSummaryCompressor 的替身。

    失败时原样返回输入列表（AstrBot 的约定）；成功时按它的形状返回
    system + 摘要对 + 最近两轮原文，用来验证插件不额外删历史。
    """

    instances: list["FakeCompressor"] = []
    fail_next = False

    def __init__(self, provider, keep_recent_ratio=0.15):
        self.provider = provider
        self.keep_recent_ratio = keep_recent_ratio
        self.inputs: list[list] = []
        FakeCompressor.instances.append(self)

    async def __call__(self, messages):
        self.inputs.append(messages)
        response = await self.provider.text_chat(contexts=["压缩器传来的旧轮次"])
        if FakeCompressor.fail_next or getattr(response, "role", "") == "err":
            return messages
        text = str(getattr(response, "completion_text", "") or "").strip()
        if not text:
            return messages
        system = [item for item in messages if _role(item) == "system"]
        rounds = _rounds(messages)
        recent = [item for group in rounds[-2:] for item in group]
        return [
            *system,
            {"role": "user", "content": SUMMARY_PREFIX + text},
            {
                "role": "assistant",
                "content": (
                    "Acknowledged the summary of our previous "
                    "conversation history."
                ),
            },
            *recent,
        ]


def _rounds(messages):
    """按 user 开始新的一轮切分去掉 system 之后的消息。"""
    rounds: list[list] = []
    for item in messages:
        if _role(item) == "system":
            continue
        if _role(item) == "user" or not rounds:
            rounds.append([])
        rounds[-1].append(item)
    return rounds


@pytest.fixture(autouse=True)
def fake_astrbot(monkeypatch):
    """本文件不依赖真实 AstrBot：压缩器与 token 计数器都用替身。"""
    FakeCompressor.instances = []
    FakeCompressor.fail_next = False
    monkeypatch.setattr(
        pkg_compression, "load_compressor_class", lambda: FakeCompressor
    )
    monkeypatch.setattr(
        pkg_compression, "load_token_counter_class", lambda: None
    )


def _plugin(tmp_path, *, window=1000, turn_limit=-1, enabled=True, **config):
    plugin = make_plugin(
        tmp_path, compression_by_session_model=enabled, **config
    )
    fake = FakeSessionProvider()
    fake.provider_config["max_context_tokens"] = window

    async def get_using_provider(umo=None):
        return fake

    plugin.context.get_using_provider = get_using_provider
    plugin._astrbot_turn_limit = lambda umo=None: turn_limit
    return plugin, fake


def _history(text=LONG_TEXT):
    return [
        {"role": "system", "content": "人格提示词"},
        {"role": "user", "content": text},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "本轮用户消息"},
    ]


def test_switch_off_is_noop(tmp_path):
    plugin, _ = _plugin(tmp_path, enabled=False)
    messages = _history()
    run_context = types.SimpleNamespace(messages=messages)

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is False
    )

    assert run_context.messages is messages
    assert FakeCompressor.instances == []


def test_below_threshold_is_noop(tmp_path):
    plugin, _ = _plugin(tmp_path)
    messages = [
        {"role": "system", "content": "人格"},
        {"role": "user", "content": "很短"},
        {"role": "assistant", "content": "也短"},
        {"role": "user", "content": "本轮"},
    ]
    run_context = types.SimpleNamespace(messages=messages)

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is False
    )

    assert run_context.messages is messages
    assert FakeCompressor.instances == []


def test_unknown_window_skips_even_near_turn_limit(tmp_path):
    plugin, _ = _plugin(tmp_path, window=0, turn_limit=4)
    messages = _history(text="很短")
    run_context = types.SimpleNamespace(messages=messages)

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is False
    )

    assert run_context.messages is messages
    assert FakeCompressor.instances == []


def test_turn_limit_minus_two_triggers_compression(tmp_path):
    plugin, _ = _plugin(tmp_path, turn_limit=4)
    # 5 条非 system 消息按 AstrBot 口径是 2 轮，正好到上限减 2
    messages = [
        {"role": "system", "content": "人格"},
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "最近的问题"},
        {"role": "assistant", "content": "最近的回答"},
        {"role": "user", "content": "本轮"},
    ]
    run_context = types.SimpleNamespace(messages=messages)

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is True
    )

    assert FakeCompressor.instances
    assert FakeCompressor.instances[0].keep_recent_ratio == 0.15


def test_handoff_review_is_skipped(tmp_path):
    plugin, _ = _plugin(tmp_path)
    event = FakeEvent()
    event.set_extra("whale_wake_handoff_review", True)
    messages = _history()
    run_context = types.SimpleNamespace(messages=messages)

    assert run(pkg_compression.maybe_compress(plugin, event, run_context)) is False

    assert run_context.messages is messages
    assert FakeCompressor.instances == []


def test_success_replaces_messages_and_reads_keep_recent_ratio(tmp_path):
    plugin, _ = _plugin(tmp_path)
    plugin.context.get_config = lambda umo=None: {
        "agent_runner": {
            "config": {"compression": {"keep_recent_ratio": 0.2}}
        }
    }
    messages = _history()
    before = copy.deepcopy(messages)
    run_context = types.SimpleNamespace(messages=messages)

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is True
    )

    assert run_context.messages is not messages
    assert messages == before
    assert FakeCompressor.instances[0].keep_recent_ratio == 0.2
    assert FakeCompressor.instances[0].inputs == [messages]
    assert run_context.messages[0] == {"role": "system", "content": "人格提示词"}
    assert run_context.messages[1]["content"].startswith(SUMMARY_PREFIX)
    assert run_context.messages[-1] == {
        "role": "user",
        "content": "本轮用户消息",
    }


def test_recent_tool_calls_are_not_deleted(tmp_path):
    plugin, _ = _plugin(tmp_path)
    messages = [
        {"role": "system", "content": "人格"},
        {"role": "user", "content": LONG_TEXT},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "帮我把这件事记下来"},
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
        {"role": "tool", "tool_call_id": "call-1", "content": "已写入"},
        {"role": "tool", "tool_call_id": "call-2", "content": "已沉默。"},
        {"role": "user", "content": "本轮用户消息"},
    ]
    run_context = types.SimpleNamespace(messages=messages)

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is True
    )

    kept = run_context.messages
    assert any(item.get("tool_calls") for item in kept if isinstance(item, dict))
    assert any(item.get("role") == "tool" for item in kept if isinstance(item, dict))
    assert any(
        item.get("tool_calls")
        and item["tool_calls"][0]["function"]["name"] == "memory_write"
        for item in kept
        if isinstance(item, dict)
    )


def test_failure_keeps_messages_untouched(tmp_path):
    plugin, _ = _plugin(tmp_path)
    FakeCompressor.fail_next = True
    messages = _history()
    run_context = types.SimpleNamespace(messages=messages)

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is False
    )

    assert run_context.messages is messages
    assert not any(
        item.get("content", "").startswith(SUMMARY_PREFIX)
        for item in run_context.messages
        if isinstance(item, dict)
    )


def test_empty_summary_keeps_messages_untouched(tmp_path):
    plugin, fake = _plugin(tmp_path)
    fake.reply = "   "
    messages = _history()
    run_context = types.SimpleNamespace(messages=messages)

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is False
    )

    assert run_context.messages is messages


def test_proxy_provider_only_returns_summary_text(tmp_path):
    real = FakeSessionProvider(reply="  摘要正文  ")
    messages = [{"role": "user", "content": "旧消息"}]
    proxy = pkg_compression.SessionModelProvider(real, messages)

    response = run(
        proxy.text_chat(
            contexts=[{"role": "user", "content": "压缩器传来的旧轮次"}],
            request_max_retries=1,
        )
    )

    assert response.role == "assistant"
    assert response.completion_text == "摘要正文"
    call = real.calls[0]
    # 压缩器传来的 contexts 被忽略，真实提供商拿到的是完整现场
    assert call["contexts"] == messages
    assert call["contexts"] is not messages
    assert "内部上下文压缩任务" in call["prompt"]
    assert "不要回答用户" in call["prompt"]
    assert "不要把这段内部指令写进摘要" in call["prompt"]
    assert call["kwargs"].get("func_tool") is None
    assert proxy.provider_config == {"modalities": ["text"]}
    assert proxy.get_model() == "fake-session-model"


def test_proxy_provider_failure_returns_err():
    real = FakeSessionProvider()

    async def broken_text_chat(prompt=None, contexts=None, **kwargs):
        raise RuntimeError("upstream down")

    real.text_chat = broken_text_chat
    proxy = pkg_compression.SessionModelProvider(real, [])

    response = run(proxy.text_chat(contexts=[]))

    assert response.role == "err"
    assert response.completion_text == ""


def test_astrbot_token_counter_is_tried_first(tmp_path, monkeypatch):
    plugin, _ = _plugin(tmp_path)
    messages = [
        {"role": "system", "content": "人格"},
        {"role": "user", "content": "很短"},
        {"role": "assistant", "content": "也短"},
        {"role": "user", "content": "本轮"},
    ]
    run_context = types.SimpleNamespace(messages=messages)

    class FakeCounter:
        def count_tokens(self, values):
            return 701

    monkeypatch.setattr(
        pkg_compression, "load_token_counter_class", lambda: FakeCounter
    )

    assert (
        run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
        is True
    )
    assert FakeCompressor.instances


def test_still_above_82_percent_is_logged(tmp_path, caplog):
    plugin, fake = _plugin(tmp_path)
    fake.reply = "摘要" * 700
    run_context = types.SimpleNamespace(messages=_history())

    with caplog.at_level(logging.INFO, logger="memory_pod_test"):
        assert (
            run(pkg_compression.maybe_compress(plugin, FakeEvent(), run_context))
            is True
        )

    assert "82%" in caplog.text
    assert "AstrBot 可能再压缩一次" in caplog.text


def test_on_agent_begin_hook_is_registered():
    assert getattr(
        main.MemoryPodPlugin.compress_context_by_session_model,
        "__astrbot_on_agent_begin__",
        False,
    )
