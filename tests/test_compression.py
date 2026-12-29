"""AstrBot 4.30 的两个钩子之间只传递本次会话的压缩计划。"""

import asyncio
import copy
import sys
from types import SimpleNamespace as Obj

import pytest

from support import FakeEvent, main, make_plugin, pkg_compression as compression, run, thing

SUMMARY = "Our previous history conversation summary: "


class Model:
    def __init__(self, window=1000):
        self.provider_config = {"modalities": ["text"], "max_context_tokens": window}
        self.calls = []
        self.reply = Obj(role="assistant", completion_text="约好周六去书店。")

    def get_model(self):
        return "chat"

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply


def msg(role, content, *, temp=False, **extra):
    return Obj(role=role, content=content, _no_save=temp, _turn_continuation=False, **extra)


def dump(messages):
    result = []
    for m in messages:
        data = {k: v for k, v in vars(m).items() if not k.startswith("_")}
        if isinstance(m.content, list):
            data["content"] = [p for p in m.content if not p.get("_no_save")]
        result.append(data)
    return result


class Counter:
    """每个字符计一个 token，让边界可精确控制。"""

    def count_tokens(self, messages):
        return sum(len(m.content or "") for m in messages)


class Compressor:
    """模拟原生压缩器的边界。固定折叠最早一轮，保留之后的全部消息。"""

    def __init__(self, provider, keep_recent_ratio):
        self.provider = provider
        self.keep_recent_ratio = keep_recent_ratio

    async def __call__(self, messages):
        old = dump([m for m in messages[:3] if not m._no_save])
        response = await self.provider.text_chat(
            contexts=old + [{"role": "user", "content": "宿主摘要指令"}],
            request_max_retries=1,
        )
        if response.role == "err":
            return messages
        return [
            messages[0],
            msg("user", SUMMARY + response.completion_text),
            msg("assistant", "已收到摘要"),
            *messages[3:],
        ]


@pytest.fixture(autouse=True)
def runtime(monkeypatch):
    def sanitize(messages, modalities):
        assert modalities == ["text"]
        return messages, None

    modules = {
        "agent.context.compressor": Obj(LLMSummaryCompressor=Compressor),
        "agent.context.token_counter": Obj(EstimateTokenCounter=Counter),
        "agent.message": Obj(dump_messages=dump),
        "provider.modalities": Obj(sanitize_contexts_by_modalities=sanitize),
    }
    for path, module in modules.items():
        monkeypatch.setitem(sys.modules, "astrbot.core." + path, module)


def setup(tmp_path, *, window=1000, limit=-1, **config):
    plugin = make_plugin(tmp_path, **{"compression_by_session_model": True, **config})
    model = Model(window)

    async def current(umo):
        return model

    plugin.context.get_using_provider_async = current
    plugin.context.get_config = lambda umo: {
        "agent": {"config": {"compression": {"max_turns": limit, "keep_recent_ratio": 0.2}}}
    }
    return plugin, model


def request(usage=100, cid="chat-1"):
    event = FakeEvent(umo="Bot-A:GroupMessage:900", group_id="900")
    req = Obj(
        conversation=Obj(cid=cid, token_usage=usage),
        prompt="问题",
        contexts=[{"role": "user", "content": "早"}, {"role": "assistant", "content": "早"}],
        model=None, func_tool=None, system_prompt="角色", image_urls=[], extra_user_content_parts=[],
    )
    event.set_extra("provider_request", req)
    return event, req


def context(size=700, cid="chat-1"):
    return Obj(
        context=Obj(agent_session=Obj(session_id=cid)),
        messages=[msg("system", "角色"), msg("user", "旧" * (size - 5)),
                  msg("assistant", "好"), msg("user", "问题")],
    )


def prepare(plugin, event, req, **overrides):
    rt = Obj(stats=Obj(parts={}), self_text="喜欢书店")
    turn = run(compression.prepare_turn(plugin, event, req, rt))
    for key, value in overrides.items():
        setattr(turn, key, value)
    return turn


@pytest.mark.parametrize("config", [
    {"compression_by_session_model": False}, {"enable_memory": False},
])
def test_switches_disable_preparation(tmp_path, config):
    plugin, model = setup(tmp_path, **config)
    event, req = request()
    assert prepare(plugin, event, req) is None
    assert not run(compression.maybe_compress(plugin, event, context()))
    assert not model.calls


@pytest.mark.parametrize(("value", "threshold"), [(60, 60), (0, 20), (99, 75), ("bad", 70)])
def test_threshold_is_inclusive_and_bounded(tmp_path, value, threshold):
    plugin, model = setup(tmp_path, compression_threshold_percent=value)
    for offset in (-1, 0):
        event, req = request()
        turn = prepare(plugin, event, req)
        assert turn.percent == threshold
        ctx = context(threshold * 10 + offset)
        assert run(compression.maybe_compress(plugin, event, ctx)) == (offset == 0)
    assert len(model.calls) == 1


def test_success_uses_one_clean_request_preserves_live_messages_and_recounts(tmp_path):
    plugin, model = setup(tmp_path, enable_silence=False)
    event, req = request(usage=900)
    req.model = "per-request"
    prepare(plugin, event, req)
    ctx = context(730)
    ctx.messages[-1].content = [
        {"type": "text", "text": "问题"},
        {"type": "text", "text": "临时召回", "_no_save": True},
    ]
    ctx.messages.insert(-1, msg("assistant", "临时消息", temp=True))
    previous, before = ctx.messages, copy.deepcopy(ctx.messages)
    assert run(compression.maybe_compress(plugin, event, ctx))
    assert not run(compression.maybe_compress(plugin, event, ctx))
    assert req.conversation.token_usage == 0
    assert previous == before and ctx.messages is not previous
    assert ctx.messages[0] is previous[0] and ctx.messages[-1] is previous[-1]
    assert ctx.messages[1].content == SUMMARY + model.reply.completion_text
    assert len(model.calls) == 1
    call = model.calls[0]
    assert call["model"] == "per-request" and call["request_max_retries"] == 1
    assert "func_tool" not in call
    assert "内部上下文压缩任务" in call["prompt"] and "喜欢书店" in call["prompt"]
    assert call["contexts"][0] == {"role": "system", "content": "角色"}
    assert "问题" in str(call) and "宿主摘要指令" not in str(call)
    assert "临时" not in str(call)
    assert "内部上下文压缩任务" not in str(ctx.messages)


def test_explicit_provider_and_window_take_precedence(tmp_path):
    plugin, default = setup(tmp_path, window=10000)
    explicit = Model()
    plugin.context.get_provider_by_id = lambda name: {"chosen": explicit}.get(name)
    event, req = request()
    event.set_extra("selected_provider", "chosen")
    turn = prepare(plugin, event, req)
    assert turn.window == 1000
    assert run(compression.maybe_compress(plugin, event, context()))
    assert len(explicit.calls) == 1 and not default.calls
    event, req = request()
    event.set_extra("selected_provider", "missing")
    assert prepare(plugin, event, req) is None


@pytest.mark.parametrize("case", ["handoff", "other_session", "other_request", "unbound", "unknown_window"])
def test_skip_if_not_bound_to_this_session(tmp_path, case):
    plugin, model = setup(tmp_path, window=0 if case == "unknown_window" else 1000)
    event, req = request()
    if case == "unbound":
        req.conversation = None
    prepare(plugin, event, req)
    ctx = context()
    if case == "handoff":
        event.set_extra("whale_wake_handoff_review", True)
    if case == "other_session":
        ctx.context.agent_session.session_id = "other"
    if case == "other_request":
        event.set_extra("provider_request", request()[1])
    assert not run(compression.maybe_compress(plugin, event, ctx))
    assert not model.calls
    if req.conversation:
        assert req.conversation.token_usage == 100


@pytest.mark.parametrize("reply", [
    Obj(role="assistant", completion_text="   "),
    Obj(role="assistant", completion_text="长" * 700),
    Obj(role="err", completion_text="错误"),
    RuntimeError("failed"), asyncio.TimeoutError(),
])
def test_failed_or_larger_summary_keeps_original(tmp_path, reply):
    plugin, model = setup(tmp_path)
    model.reply = reply
    event, req = request()
    prepare(plugin, event, req)
    ctx = context()
    previous = ctx.messages
    assert not run(compression.maybe_compress(plugin, event, ctx))
    assert ctx.messages is previous and req.conversation.token_usage == 100
    assert len(model.calls) == 1


def test_overflow_and_failure_invalidate_stale_low_usage(tmp_path):
    plugin, model = setup(tmp_path)
    model.reply = RuntimeError()
    event, req = request()
    prepare(plugin, event, req, first_warning=True)
    ctx = context(850)
    previous = ctx.messages
    assert not run(compression.maybe_compress(plugin, event, ctx))
    assert len(model.calls) == 1 and ctx.messages is previous
    assert req.conversation.token_usage == 0


@pytest.mark.parametrize("case", ["only_current", "only_summary", "huge_current"])
def test_no_useful_history_to_shorten(tmp_path, case):
    plugin, model = setup(tmp_path)
    event, req = request()
    prepare(plugin, event, req)
    ctx = context()
    if case == "only_current":
        ctx.messages = [msg("user", "新" * 730)]
    elif case == "only_summary":
        ctx.messages[1].content = SUMMARY + "旧" * 700
    else:
        ctx.messages[-1].content = "新" * 850
    assert not run(compression.maybe_compress(plugin, event, ctx))
    assert not model.calls


def test_turn_limit_counts_tool_round_once_and_retains_silence(tmp_path):
    plugin, model = setup(tmp_path, limit=5)
    event, req = request()
    turn = prepare(plugin, event, req)
    assert not turn.due(200, 2)
    assert turn.due(200, 3)
    ctx = context(200)
    tools = [
        msg("user", "记住"),
        msg("assistant", None, tool_calls=[{"id": "a", "function": {"name": "memory_write"}},
                                            {"id": "b", "function": {"name": "silence"}}]),
        msg("tool", "已记住", tool_call_id="a"),
        msg("tool", "已沉默", tool_call_id="b"),
    ]
    ctx.messages[-1:-1] = tools
    assert run(compression.maybe_compress(plugin, event, ctx))
    assert ctx.messages[-5:-1] == tools
    assert "memory_write" in str(model.calls)
    before = copy.deepcopy(ctx.messages)
    response = Obj(completion_text="草稿", result_chain=object(), reasoning_content="草稿")
    run(plugin.silence(event))
    run(plugin.suppress_silence_reply(event, ctx, response))
    assert response.completion_text == "" and response.result_chain is None
    assert response.reasoning_content is None and ctx.messages == before


def test_both_hooks_allow_one_turn_to_write_memory_before_compressing(tmp_path):
    plugin, model = setup(tmp_path, window=10000, compression_threshold_percent=60)
    store = plugin._store.notebook_scope("Bot-A")
    run(store.write("self.md", thing("self", body="喜欢海边")))
    for index in range(2):
        event, req = request()
        req.contexts[0]["content"] = "旧" * 9500
        run(plugin.inject_memory(event, req))
        reminders = [p for p in req.extra_user_content_parts if "memory_pod_reminder" in p["text"]]
        assert bool(reminders) == (index == 0)
        ctx = context(6100)
        run(plugin.compress_context_by_session_model(event, ctx))
        assert len(model.calls) == index
    assert "喜欢海边" in model.calls[0]["prompt"]
    assert "memory_pod_index" not in str(model.calls)


def test_on_agent_begin_hook_is_registered():
    assert main.MemoryPodPlugin.compress_context_by_session_model.__astrbot_on_agent_begin__


def test_native_high_usage_takes_priority_over_grace_turn(tmp_path):
    plugin, model = setup(tmp_path)
    event, req = request(usage=850)
    prepare(plugin, event, req, first_warning=True)
    assert run(compression.maybe_compress(plugin, event, context(710)))
    assert len(model.calls) == 1
    assert req.conversation.token_usage == 0


def test_status_matches_active_threshold_and_disables_with_memory(tmp_path):
    plugin, _ = setup(tmp_path, compression_threshold_percent=60)
    status = run(plugin.context_status("room"))
    assert (status["warningPercent"], status["compressionPercent"]) == (50, 60)
    plugin.config["enable_memory"] = False
    status = run(plugin.context_status("room"))
    assert (status["warningPercent"], status["compressionPercent"]) == (70, None)
