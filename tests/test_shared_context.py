"""共享私聊只接管文字，原事件留在外层，原生会话和工具使用内部地址。"""

import asyncio
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from support import FakeEvent, main, make_plugin, pkg_whisper_state, run, thing

shared = main.shared_context
PID = "Bot-A"
ADDRESS = shared.address(PID)


class DM(FakeEvent):
    event_kind = "message"
    stopped = False

    def __init__(self, uid="10001", text="你好", **kw):
        super().__init__(sender_id=uid, name="名字" + uid, **kw)
        self.message_str = text
        self.message_obj.message = [NS(type="Plain")]
        self.send = AsyncMock()

    def get_platform_name(self):
        return "aiocqhttp"

    def is_private_chat(self):
        return not self.message_obj.group_id

    def stop_event(self):
        self.stopped = True

    def is_stopped(self):
        return self.stopped


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "astrbot.api.agents", NS(PlainInput=NS))
    pod = make_plugin(tmp_path, whisper_default=pkg_whisper_state.STATE_NONE)
    pod.context.agent = NS(run_turn=AsyncMock())
    pod.shared.configure(PID, True)
    return pod


def test_bypass_and_wake_prefix(plugin):
    plugin.context.get_config = lambda umo: {
        "wake_prefix": ["/"],
        "provider_settings": {"wake_prefix": "/chat "},
    }
    for event in (
        DM(text="无唤醒词"),
        DM(text="chat /new"),
        DM(text="chat   "),
        DM(text="chat hi", group_id="555"),
        DM(text="chat hi", platform_id="Bot-B"),
    ):
        run(plugin.share_text_message(event))
        assert not event.stopped

    for key in ("provider_request", "handlers_parsed_params", "action_type"):
        event = DM(text="chat hi")
        event.set_extra(key, {"a": 1})
        run(plugin.share_text_message(event))
        assert not event.stopped

    media = DM(text="chat hi")
    media.message_obj.message.append(NS(type="Image"))
    wake = DM(text="chat hi")
    wake.event_kind = "agent_wakeup"
    other = DM(text="chat hi")
    other.get_platform_name = lambda: "webchat"
    for event in (media, wake, other):
        run(plugin.share_text_message(event))
        assert not event.stopped
    plugin.context.agent.run_turn.assert_not_called()
    assert shared.input_text(DM(text="chat hi"), plugin.context.get_config(PID)) == "hi"


def test_concurrent_routing_and_tools(plugin):
    order = []
    callers = [DM("10001", "甲", admin=True), DM("10002", "乙")]
    both = asyncio.Event()

    async def submit(*, umo, input_message, send_to_user, metadata):
        assert umo == ADDRESS and send_to_user is False
        text = input_message[0].text
        await asyncio.sleep(0)
        order.append(text)
        if len(order) == 2:
            both.set()
        inner = FakeEvent(sender_id=shared.TARGET, umo=umo)
        inner.event_kind = "agent_wakeup"
        inner.set_extra("agent_metadata", metadata)

        async def result():
            await asyncio.wait_for(both.wait(), timeout=2)
            outer = callers[0 if text == "甲" else 1]
            view = shared.memory_event(plugin, inner)
            assert view.get_sender_id() == outer.get_sender_id()
            assert not view.is_admin()
            assert (
                await plugin._audit_context(view)
            ).session == outer.unified_msg_origin
            assert plugin._origin_for(view).speaker == outer.get_sender_id()
            return NS(
                status=NS(value="completed"),
                content=[
                    NS(type="plain", text="答"),
                    NS(type="image"),
                    NS(type="plain", text=text),
                ],
            )

        return NS(result=result)

    plugin.context.agent.run_turn = submit

    async def check():
        await asyncio.gather(*(plugin.share_text_message(e) for e in callers))

    run(check())
    assert order == ["甲", "乙"] and not plugin.shared.pending
    for e in callers:
        assert e.stopped and e.unified_msg_origin.endswith(e.get_sender_id())
        e.send.assert_awaited_once_with("答" + e.message_str)


def test_shared_whisper_identity_and_profile_switch(plugin):
    for uid in ("10001", "10002"):
        run(
            plugin._store.notebook_scope(PID).write(
                f"user-{uid}.md",
                thing("用户", body=f"profile-{uid}", mem_type="person"),
            )
        )
    for uid in ("10001", "10002"):
        outer = DM(uid)
        inner = FakeEvent(umo=ADDRESS, sender_id=shared.TARGET)
        inner.event_kind = "agent_wakeup"
        inner.set_extra("agent_metadata", {shared.TOKEN: uid})
        plugin.shared.pending[uid] = outer
        tools = NS(tools=[NS(name="memory_read"), NS(name="send_message_to_user")])
        tools.remove_tool = lambda name, tools=tools: tools.tools.remove(
            next(t for t in tools.tools if t.name == name)
        )
        req = NS(
            prompt="早",
            system_prompt="",
            contexts=[],
            conversation=NS(cid="shared"),
            extra_user_content_parts=[],
            image_urls=[],
            func_tool=tools,
        )
        run(plugin.inject_memory(inner, req))
        assert uid in req.prompt and shared.TARGET not in req.prompt
        assert "多个好友" in req.system_prompt and [t.name for t in tools.tools] == [
            "memory_read"
        ]
        assert "profile-" + uid in str(req.extra_user_content_parts)
        if uid == "10001":
            assert "已写入" in run(
                plugin.memory_write(inner, "whisper", "x.md", "note", "线索", "纸飞机")
            )
        else:
            assert "纸飞机" in run(plugin.memory_read(inner, "whisper", "x.md"))
        assert "纸飞机" not in run(plugin.memory_read(outer, "whisper", "x.md"))
        plugin.shared.pending.clear()
        assert shared.memory_event(plugin, inner) is inner


@pytest.mark.parametrize("outcome", ["error", "failed", "empty", "send_error"])
def test_no_fallback_or_retry(plugin, outcome):
    event = DM()
    reply = NS(
        status=NS(value="failed" if outcome == "failed" else "completed"),
        content=[NS(type="plain", text="" if outcome == "empty" else "hi")],
    )
    submit = plugin.context.agent.run_turn
    submit.return_value = NS(result=AsyncMock(return_value=reply))
    if outcome == "error":
        submit.side_effect = TimeoutError()
    if outcome == "send_error":
        event.send.side_effect = OSError()
    run(plugin.share_text_message(event))
    assert event.stopped and not plugin.shared.pending
    assert event.send.await_count == int(outcome == "send_error")
    submit.assert_awaited_once()


def test_reload_cancels_only_owned_runs(plugin):
    async def check():
        ready = asyncio.Event()

        async def wait():
            ready.set()
            await asyncio.Event().wait()

        handle = NS(result=wait, cancel=AsyncMock())
        plugin.context.agent.run_turn.return_value = handle
        event = DM()
        task = asyncio.create_task(plugin.share_text_message(event))
        await asyncio.wait_for(ready.wait(), timeout=2)
        with pytest.raises(ValueError):
            plugin.shared.configure(PID, False)
        await plugin.shared.close()
        await task
        handle.cancel.assert_awaited_once()
        event.send.assert_not_called()
        assert not plugin.shared.pending

    run(check())
