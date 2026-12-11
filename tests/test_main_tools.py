"""聊天侧工具：三层作用域解析、检索与已遗忘恢复规则。"""

from __future__ import annotations

import json
import os
import time
import types

import pytest

from support import (
    FakeEvent,
    main,
    make_plugin,
    pkg_memstore,
    person_file,
    run,
    thing,
)


def test_memory_tools_and_silence_registered():
    names = {
        getattr(value, "__astrbot_llm_tool__", None)
        for value in vars(main.MemoryPodPlugin).values()
    }
    assert {name for name in names if name} == {
        "memory_read",
        "memory_search",
        "memory_write",
        "memory_edit",
        "memory_delete",
        "memory_now",
        "silence",
    }


def test_memory_edit_old_text_description_marks_section_required():
    """section 模式必须给小节标题，参数说明不能写成可空。"""
    from scripts import prompt_sizes

    schema = prompt_sizes.tool_schema(main.MemoryPodPlugin.memory_edit)
    desc = schema["function"]["parameters"]["properties"]["old_text"]["description"]
    assert "section 的小节标题（必填）" in desc
    assert "section 的小节标题（可空）" not in desc


def test_board_readable_by_every_conversation(tmp_path):
    plugin = make_plugin(tmp_path)
    run(
        plugin._store.board_scope().write(
            "notice.md", thing("notice", body="所有会话都能看到", signature="管理员")
        )
    )
    for event in (
        FakeEvent("Bot-A", "1", "Bot-A:FriendMessage:1"),
        FakeEvent("Bot-B", "2", "Bot-B:GroupMessage:9"),
    ):
        result = run(plugin.memory_read(event, "board", "notice.md"))
        assert "所有会话都能看到" in result


def test_notebook_is_per_bot(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin._store.notebook_scope("Bot-A").write("note.md", thing("note", body="A 的小本本")))
    result = run(plugin.memory_read(FakeEvent("Bot-A", "1"), "notebook", "note.md"))
    assert "A 的小本本" in result
    result = run(plugin.memory_read(FakeEvent("Bot-B", "1"), "notebook", "note.md"))
    assert "A 的小本本" not in result and "不存在" in result


def test_search_all_covers_board_notebook_and_current_whisper(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent("Bot-A", "1")
    run(plugin._store.board_scope().write("b.md", thing("b", body="公告内容甲")))
    run(plugin._store.notebook_scope("Bot-A").write("n.md", thing("n", body="小本本内容乙")))
    run(
        plugin._store.whisper_scope(pkg_memstore.safe_key(event.unified_msg_origin)).write(
            "w.md", thing("w", body="悄悄话内容丙")
        )
    )
    result = run(plugin.memory_search(event, "内容", "all", "all"))
    assert "b.md" in result and "n.md" in result and "w.md" in result
    result = run(plugin.memory_search(event, "内容", "board", "all"))
    assert "b.md" in result and "n.md" not in result


def test_read_normalizes_before_self_lookup_and_rewrite_guard(tmp_path):
    plugin = make_plugin(tmp_path)
    store = plugin._store.notebook_scope("Bot-A")
    event = FakeEvent()
    store.root.mkdir(parents=True)
    (store.root / "SELF.md").write_text(thing("self", body="自我设定"), "utf-8")
    run(store.write("note.md", thing("note", body="第一版")))

    assert "自我设定" in run(plugin.memory_read(event, "notebook", " /self "))
    assert "第一版" in run(plugin.memory_read(event, "notebook", " /note "))
    rt = run(plugin._runtime(event.unified_msg_origin))
    assert {"notebook/SELF.md", "notebook/note.md"} <= rt.seen.keys()
    assert "已写入 notebook/note.md" in run(
        plugin.memory_write(event, "notebook", "note", "note", "摘要", "第二版")
    )
    assert "第二版" in run(plugin.memory_read(event, "notebook", "note"))
    assert "不存在" in run(plugin.memory_read(event, "notebook", "../note"))


def test_search_exact_file_and_inclusive_local_update_dates_before_limit(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    if not hasattr(time, "tzset"):
        pytest.skip("requires process timezone control")
    original_tz = os.environ.get("TZ")
    try:
        monkeypatch.setenv("TZ", "UTC-8")
        time.tzset()
        plugin = make_plugin(tmp_path, enable_forgetting=True)
        event = FakeEvent()
        store = plugin._store.notebook_scope("Bot-A")
        store.root.mkdir(parents=True)
        latest = datetime(2026, 11, 30, 16, tzinfo=timezone.utc).timestamp()
        for i in range(pkg_memstore.MAX_SEARCH_RESULTS):
            run(store.write(f"new-{i}.md", thing("new", body="alpha"), now=latest))
        # mtime in UTC is still November 29 at the start of the local range.
        for name, stamp in (
            ("target.md", latest - 1),
            ("target-other.md", latest - 86400),
            ("before.md", latest - 86401),
        ):
            path = store.root / name
            path.write_text(thing("memory", body="alpha"), "utf-8")
            os.utime(path, (stamp, stamp))
        assert run(store.forget("target-other.md")).ok
        before_usage = store.usage()

        result = run(plugin.memory_search(event, "alpha", start_date="2026-11-30", end_date="2026-11-30"))
        assert "[notebook] target.md（note，更新 2026-11-30）" in result
        assert "[notebook·已遗忘] target-other.md（note，更新 2026-11-30）" in result
        assert "new-" not in result and "before.md" not in result and "条结果未显示" not in result
        for limits in ({"start_date": "2026-11-30"}, {"end_date": "9999-12-31"}):
            exact = run(plugin.memory_search(event, "alpha", file=" /target ", **limits))
            assert "target.md" in exact and "target-other.md" not in exact
        assert "没有找到" in run(plugin.memory_search(event, "alpha", file="Target"))
        assert store.has_forgotten("target-other.md")
        assert store.usage() == before_usage
    finally:
        if original_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original_tz)
        time.tzset()


@pytest.mark.parametrize(
    ("filters", "error"),
    [
        ({"file": "../target"}, "file"),
        ({"file": "*.md"}, "file"),
        ({"start_date": "2026-1-30"}, "start_date"),
        ({"start_date": "20261130"}, "start_date"),
        ({"end_date": "2026-02-29"}, "end_date"),
        ({"start_date": "2026-11-30", "end_date": "2026-11-29"}, "不能晚于"),
    ],
)
def test_search_rejects_invalid_filters(tmp_path, filters, error):
    plugin = make_plugin(tmp_path)
    result = run(plugin.memory_search(FakeEvent(), "alpha", **filters))
    assert error in result


def test_search_body_context_and_metadata_keep_existing_and_or_semantics(tmp_path):
    plugin = make_plugin(tmp_path, enable_forgetting=True)
    event = FakeEvent()
    store = plugin._store.notebook_scope("Bot-A")
    body = (
        "    前文保留缩进\n另一个原文行\n\n"
        "正文 ALPHA 第一行\n    同段第二行\n\n"
        "中间上下文\n\n"
        "正文 alpha 第二段\n\n"
        "后文\n\n"
        "较远的无关段落"
    )
    store.root.mkdir(parents=True)
    # A manually imported file can have indentation at the start of the body.
    (store.root / "target.md").write_text(
        thing("TitleTerm", description="MetaTerm", body="") + body + "\n", "utf-8"
    )
    run(store.write("body-only.md", thing("other", body="alpha")))
    query = "titleterm metaterm alpha"

    all_hits = run(plugin.memory_search(event, query, mode="all"))
    assert "target.md" in all_hits and "body-only.md" not in all_hits
    assert "（部分词仅匹配标题或元数据）" in all_hits
    assert "    前文保留缩进\n另一个原文行" in all_hits
    assert "正文 ALPHA 第一行\n    同段第二行" in all_hits
    assert "正文 alpha 第二段" in all_hits and "后文" in all_hits
    assert all_hits.count("中间上下文") == 1
    assert "较远的无关段落" not in all_hits
    assert "body-only.md" in run(plugin.memory_search(event, query, mode="any"))
    metadata = run(plugin.memory_search(event, "titleterm metaterm"))
    assert "（仅匹配标题或元数据）" in metadata and "正文 ALPHA" not in metadata

    assert run(store.forget("target.md")).ok
    forgotten = run(plugin.memory_search(event, query, file="target"))
    assert forgotten.startswith(all_hits.replace("[notebook]", "[notebook·已遗忘]"))
    assert store.has_forgotten("target.md") and not store.exists("target.md")
    rt = run(plugin._runtime(event.unified_msg_origin))
    assert not rt.seen


def test_search_marks_paragraph_clipping_and_omitted_hits(tmp_path):
    plugin = make_plugin(tmp_path)
    store = plugin._store.notebook_scope("Bot-A")
    long_hit = "İ" * 400 + "needle" + "尾" * 400
    body = "\n\n".join([long_hit, "邻段", "needle second", "隔开", "隔开二", "needle third"])
    run(store.write("target.md", thing("target", body=body)))
    result = run(plugin.memory_search(FakeEvent(), "needle"))
    assert "needle" in result and "needle second" in result
    assert "段落截断" in result
    assert "另有 1 个命中段落未显示" in result and "needle third" not in result
    assert "İ" * 240 not in result and "尾" * 240 not in result


def test_search_preserves_expiry_provenance_and_shared_result_limit(tmp_path):
    plugin = make_plugin(tmp_path, enable_forgetting=True)
    event = FakeEvent()
    board = plugin._store.board_scope()
    notebook = plugin._store.notebook_scope("Bot-A")
    stamp = time.mktime((2026, 2, 3, 12, 0, 0, 0, 0, -1))
    run(board.write("notice.md", thing("notice", body="needle", expires="2000-01-01"), now=stamp))
    record = main.origin.Origin("group", "synthetic-speaker", "合成人物", stamp, "source-session-hash")
    run(notebook.write("source.md", thing("source", body="needle"), origin_record=record, now=stamp))
    assert run(board.forget("notice.md")).ok

    result = run(plugin.memory_search(event, "needle"))
    assert "[board·已遗忘] notice.md（未分类，更新 2026-02-03，已过期）" in result
    assert result.index("[notebook] source.md") < result.index("[board·已遗忘]")
    assert "合成人物在群聊里说的" in result
    assert "source-session-hash" not in result and "synthetic-speaker" not in result
    assert run(plugin.memory_search(event, "source-session-hash")) == "没有找到匹配的记忆。"

    for index in range(pkg_memstore.MAX_SEARCH_RESULTS - 1):
        run(notebook.write(f"active-{index}.md", thing("active", body="needle"), now=stamp))
    capped = run(plugin.memory_search(event, "needle"))
    assert capped.count("[notebook]") == pkg_memstore.MAX_SEARCH_RESULTS
    assert "[board·已遗忘]" not in capped and "另有 1 条结果未显示" in capped
    assert board.has_forgotten("notice.md")


def test_forgotten_person_profile_not_restored_by_other_user(tmp_path):
    plugin = make_plugin(tmp_path, enable_forgetting=True, forget_after_days=1)
    notebook = plugin._store.notebook_scope("Bot-A")
    notebook.root.mkdir(parents=True, exist_ok=True)
    path = notebook.root / "user-456.md"
    path.write_text(person_file("456", "别人的档案"), "utf-8")
    old = time.time() - 10 * 86400
    os.utime(path, (old, old))
    run(notebook.forget_stale(86400.0))

    stranger = FakeEvent("Bot-A", "123")
    result = run(plugin.memory_read(stranger, "notebook", "user-456.md"))
    assert "别人的档案" in result
    assert notebook.has_forgotten("user-456.md")  # 没有替别人恢复

    owner = FakeEvent("Bot-A", "456")
    result = run(plugin.memory_read(owner, "notebook", "user-456.md"))
    assert "别人的档案" in result
    assert not notebook.has_forgotten("user-456.md")


def test_forgotten_topic_profile_not_restored_by_other_user(tmp_path):
    """主题档案和主档案一样：别人读过不替人恢复，本人读才恢复。"""
    plugin = make_plugin(tmp_path, enable_forgetting=True, forget_after_days=1)
    notebook = plugin._store.notebook_scope("Bot-A")
    notebook.root.mkdir(parents=True, exist_ok=True)
    path = notebook.root / "user-456-games.md"
    path.write_text(
        thing(
            "user-456-games",
            description="游戏",
            body="喜欢英雄联盟",
            mem_type="person",
        ),
        "utf-8",
    )
    old = time.time() - 10 * 86400
    os.utime(path, (old, old))
    run(notebook.forget_stale(86400.0))

    stranger = FakeEvent("Bot-A", "123")
    result = run(plugin.memory_read(stranger, "notebook", "user-456-games.md"))
    assert "喜欢英雄联盟" in result
    assert notebook.has_forgotten("user-456-games.md")

    owner = FakeEvent("Bot-A", "456")
    result = run(plugin.memory_read(owner, "notebook", "user-456-games.md"))
    assert "喜欢英雄联盟" in result
    assert not notebook.has_forgotten("user-456-games.md")


def test_forgotten_board_notice_only_restored_by_admin(tmp_path):
    plugin = make_plugin(tmp_path, enable_forgetting=True)
    board = plugin._store.board_scope()
    board.root.mkdir(parents=True, exist_ok=True)
    path = board.root / "notice.md"
    path.write_text(thing("notice", body="旧告示"), "utf-8")
    old = time.time() - 10 * 86400
    os.utime(path, (old, old))
    run(board.forget_stale(86400.0))

    result = run(plugin.memory_read(FakeEvent("Bot-A", "123"), "board", "notice.md"))
    assert "旧告示" in result
    assert board.has_forgotten("notice.md")

    result = run(
        plugin.memory_read(FakeEvent("Bot-A", "123", admin=True), "board", "notice.md")
    )
    assert "旧告示" in result
    assert not board.has_forgotten("notice.md")


def test_history_cleanup_only_runs_when_memory_enabled(tmp_path):
    event = FakeEvent("Bot-A", "123")

    def request():
        return types.SimpleNamespace(
            prompt="你好",
            contexts=[{"role": "user", "content": "早"}],
            system_prompt="你是测试机器人。",
            conversation=types.SimpleNamespace(cid="conv-1"),
            func_tool=None,
            image_urls=[],
            extra_user_content_parts=[],
        )

    disabled = make_plugin(tmp_path, enable_memory=False)
    calls = []
    disabled._schedule_history_cleanup = lambda: calls.append("cleanup")
    run(disabled._process_request(event, request()))
    assert calls == []

    enabled = make_plugin(tmp_path, enable_memory=True)
    enabled._schedule_history_cleanup = lambda: calls.append("cleanup")
    run(enabled._process_request(event, request()))
    assert calls == ["cleanup"]


def test_tidy_uses_selected_model_by_provider_id(tmp_path):
    """整理改用管理员选定的提供商 ID 调用，不再走默认对话模型（PLAN 3.12.1）。"""
    plugin = make_plugin(tmp_path)
    plugin._tidy.save_model("provider-x", "model-x")
    plugin.tidy_model_options = lambda: [
        {"providerId": "provider-x", "model": "model-x"}
    ]
    calls = []

    async def llm_generate(**kwargs):
        calls.append(kwargs)
        return types.SimpleNamespace(completion_text="[]")

    plugin.context.llm_generate = llm_generate
    text, log = run(plugin.call_tidy_model("整理"))
    assert text == "[]"
    assert calls == [{"chat_provider_id": "provider-x", "prompt": "整理"}]
    assert log and "成功" in log[0] and "provider-x" in log[0]


def test_tidy_model_falls_back_to_get_provider_by_id(tmp_path):
    """旧版 AstrBot 没有 llm_generate 时，按 ID 找到提供商再调用 text_chat。"""
    plugin = make_plugin(tmp_path)
    plugin._tidy.save_model("provider-x", "model-x")
    plugin.tidy_model_options = lambda: [
        {"providerId": "provider-x", "model": "model-x"}
    ]
    calls = []

    class Provider:
        async def text_chat(self, prompt):
            calls.append(prompt)
            return types.SimpleNamespace(completion_text="[]")

    plugin.context.get_provider_by_id = lambda provider_id: Provider()
    text, _log = run(plugin.call_tidy_model("整理"))
    assert text == "[]"
    assert calls == ["整理"]


def test_tidy_without_selected_model_does_not_call_any_model(tmp_path):
    plugin = make_plugin(tmp_path)
    called = []

    async def llm_generate(**kwargs):
        called.append(kwargs)
        return types.SimpleNamespace(completion_text="[]")

    plugin.context.llm_generate = llm_generate
    text, log = run(plugin.call_tidy_model("整理"))
    assert text is None
    assert called == []
    assert log == ["没有选择整理模型"]


def test_tidy_model_options_list_loaded_chat_providers(tmp_path):
    plugin = make_plugin(tmp_path)

    class Inst:
        def __init__(self, provider_id, model):
            self.provider_config = {
                "id": provider_id,
                "model": model,
                "api_key": "sk-TOP-SECRET-KEY",
                "api_base": "https://secret.example/v1",
            }

        def meta(self):
            return types.SimpleNamespace(id=self.provider_config["id"], model=self.provider_config["model"])

    plugin.context.provider_manager = types.SimpleNamespace(
        provider_insts=[Inst("provider-b", "model-b"), Inst("provider-a", "model-a")]
    )
    options = plugin.tidy_model_options()
    assert options == [
        {"providerId": "provider-a", "model": "model-a"},
        {"providerId": "provider-b", "model": "model-b"},
    ]
    # 下拉框只要提供商 ID 和模型名，配置里的密钥字段不能跟着出去
    dumped = json.dumps(options, ensure_ascii=False)
    assert "sk-TOP-SECRET-KEY" not in dumped
    assert "api_key" not in dumped and "api_base" not in dumped


def test_tidy_model_options_fall_back_to_enabled_config(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.context.provider_manager = types.SimpleNamespace(
        provider_insts=[],
        providers_config=[
            {"id": "a", "enable": True, "provider_type": "chat_completion", "model": "m1", "type": "openai", "api_key": "sk-TOP-SECRET-KEY", "api_base": "https://secret.example/v1"},
            {"id": "b", "enable": False, "provider_type": "chat_completion", "model": "m2", "type": "openai", "api_key": "sk-OFF-SECRET"},
            {"id": "c", "enable": True, "provider_type": "speech_to_text", "model": "m3", "type": "openai", "api_key": "sk-STT-SECRET"},
            {"id": "d", "enable": True, "provider_type": "chat_completion", "type": "agent_runner", "api_key": "sk-AGENT-SECRET"},
        ],
    )
    options = plugin.tidy_model_options()
    assert options == [{"providerId": "a", "model": "m1"}]
    dumped = json.dumps(options, ensure_ascii=False)
    assert "SECRET" not in dumped
    assert "api_key" not in dumped and "api_base" not in dumped


def test_board_notices_count_as_used_so_forgetting_does_not_drop_them(tmp_path):
    plugin = make_plugin(tmp_path, enable_forgetting=True)
    board = plugin._store.board_scope()
    old = time.time() - 10 * 86400
    run(
        board.write(
            "notice.md",
            thing("notice", body="旧告示", signature="管理员"),
            now=old,
        )
    )
    event = FakeEvent("Bot-A", "123")
    opening = run(plugin._index_block(main.RuntimeSession(), event, record_usage=True))
    assert "旧告示" in opening
    assert board.usage_of("notice.md").uses >= 1
    forgotten = run(board.forget_stale(86400.0))
    assert forgotten == []
    refreshed = run(plugin._index_block(main.RuntimeSession(), event))
    assert "旧告示" in refreshed
