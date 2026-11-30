"""人物档案强制召回与开头块：私聊 / 群聊两种情况下都不能串悄悄话。"""

from __future__ import annotations

from support import FakeEvent, main, make_plugin, pkg_injection, person_file, run, thing


def seed(plugin):
    board = plugin._store.board_scope()
    run(
        board.write(
            "notice.md",
            thing(
                "notice",
                description="新员工",
                body="11 月 11 日新员工 teto 入职",
                signature="管理员",
            ),
        )
    )
    notebook = plugin._store.notebook_scope("Bot-A")
    run(notebook.write("user-123.md", person_file("123", "身份：工程师，喜欢猫")))
    run(
        notebook.write(
            "user-456.md",
            thing("user-456", description="阿杰", body="身份：设计师", mem_type="person"),
        )
    )
    return board, notebook


def test_private_opening_pins_only_exact_sender_notebook_profile(tmp_path):
    plugin = make_plugin(tmp_path)
    seed(plugin)
    event = FakeEvent("Bot-A", sender_id="123")
    whisper = plugin._store.whisper_scope(memstore_key(event))
    run(whisper.write("user-123.md", person_file("123", "私密：最近在考虑换工作")))
    run(whisper.write("secret.md", thing("secret", body="这段对话的悄悄话")))

    rt = main.RuntimeSession()
    opening = run(plugin._index_block(rt, event, record_usage=True))
    assert opening
    # 留言板全文
    assert "11 月 11 日新员工 teto 入职" in opening
    assert "署名：管理员" in opening
    # 只有小本本索引
    assert "# 小本本索引" in opening
    assert "# 这段对话的悄悄话索引" not in opening
    # 只钉当前发送者的小本本主档案
    assert "### notebook/user-123.md" in opening
    assert "### whisper/user-123.md" not in opening
    assert "### notebook/user-456.md" not in opening
    assert "身份：工程师，喜欢猫" in opening
    assert "私密：最近在考虑换工作" not in opening
    assert "secret.md" not in opening
    assert set(rt.index_pinned) == {"notebook/user-123.md"}
    assert all(ref.startswith("notebook/") for ref in rt.index_refs)
    assert not any(ref.startswith("whisper/") for ref in rt.index_seen)
    assert whisper.usage_of("user-123.md").uses == 0


def test_opening_never_accesses_whisper_even_for_unknown_grant(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, whisper_default="none")
    _, notebook = seed(plugin)
    event = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:FriendMessage:other-target")
    whisper = plugin._whisper_scope(event.unified_msg_origin)
    run(whisper.write("journal-2026-11-27.md", thing("old", body="私密日记")))
    run(notebook.write("user-123-topic.md", person_file("123", "人物档案话题正文")))
    run(notebook.write("user-other.md", person_file("other", "别人的主档案正文")))
    reads = []
    read_notebook = notebook.read

    async def spy(name):
        reads.append(name)
        return await read_notebook(name)

    def forbidden(*args):
        raise AssertionError("opening accessed the whisper store")

    monkeypatch.setattr(notebook, "read", spy)
    monkeypatch.setattr(plugin, "_whisper_scope", forbidden)
    rt = main.RuntimeSession()
    opening = run(plugin._index_block(rt, event, record_usage=True))
    assert "状态：无" in opening and "### notebook/user-123.md" in opening
    assert "私密日记" not in opening and "journal-2026-11-27.md" not in opening
    assert reads == ["MEMORY.md", "user-123.md"]
    assert run(plugin._index_block(rt, event, record_usage=True)) == opening
    assert reads == ["MEMORY.md", "user-123.md"]


def test_first_notebook_profile_write_refreshes_matching_sender_snapshot(tmp_path):
    plugin = make_plugin(tmp_path)
    alice = FakeEvent("Bot-A", sender_id="123")
    bob = FakeEvent("Bot-A", sender_id="456")
    other_bot = FakeEvent("Bot-B", sender_id="123")
    targets = [alice, bob, other_bot]
    runtimes = [run(plugin._runtime(event.unified_msg_origin)) for event in targets]
    for runtime, event in zip(runtimes, targets):
        assert "user-123.md" not in run(plugin._index_block(runtime, event))
    receipt = run(plugin.memory_write(alice, "notebook", "user-123.md", "person",
                                      "主档案", "本人合成档案正文"))
    assert "已写入 notebook/user-123.md" in receipt
    assert [runtime.index_loaded for runtime in runtimes] == [False, True, True]
    assert "本人合成档案正文" in run(plugin._index_block(runtimes[0], alice))


def test_group_opening_never_contains_anyones_whisper(tmp_path):
    plugin = make_plugin(tmp_path)
    seed(plugin)
    private = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:FriendMessage:123")
    private_store = plugin._store.whisper_scope(memstore_key(private))
    run(private_store.write("user-123.md", person_file("123", "私密：健康情况")))
    run(private_store.write("secret.md", thing("secret", body="只属于私聊的秘密")))

    group = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:GroupMessage:900")
    group_store = plugin._store.whisper_scope(memstore_key(group))
    run(group_store.write("group-secret.md", thing("group-secret", body="本群内部安排")))

    rt = main.RuntimeSession()
    opening = run(plugin._index_block(rt, group))
    assert opening
    assert "11 月 11 日新员工 teto 入职" in opening
    # 群聊里没有私聊档案与私聊悄悄话
    assert "私密：健康情况" not in opening
    assert "只属于私聊的秘密" not in opening
    assert "whisper/user-123.md" not in opening
    assert "group-secret.md" not in opening


def test_group_recall_never_pulls_private_whisper(tmp_path):
    plugin = make_plugin(tmp_path)
    seed(plugin)
    private = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:FriendMessage:123")
    private_store = plugin._store.whisper_scope(memstore_key(private))
    run(private_store.write("secret.md", thing("secret", body="只属于私聊的秘密")))

    group = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:GroupMessage:900")
    group_store = plugin._store.whisper_scope(memstore_key(group))
    run(group_store.write("group.md", thing("group", body="群里的事")))
    rt = main.RuntimeSession()
    run(plugin._index_block(rt, group))
    block = run(plugin._recall_message(group, group.unified_msg_origin, "秘密", rt))
    assert block is None or "只属于私聊的秘密" not in block


def test_recall_forces_sender_notebook_profile_in_group(tmp_path):
    plugin = make_plugin(tmp_path)
    seed(plugin)
    # 群聊不钉档案，发送者的小本本档案按身份必选召回
    event = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:GroupMessage:900")
    rt = main.RuntimeSession()
    run(plugin._index_block(rt, event))
    block = run(plugin._recall_message(event, event.unified_msg_origin, "今天做什么", rt))
    assert block is not None
    assert "notebook/user-123.md" in block
    assert "身份：工程师，喜欢猫" in block


def test_private_whisper_profile_is_available_through_recall(tmp_path):
    plugin = make_plugin(tmp_path)
    seed(plugin)
    event = FakeEvent("Bot-A", sender_id="123")
    whisper = plugin._store.whisper_scope(memstore_key(event))
    run(whisper.write("user-123.md", person_file("123", "私密档案内容")))
    rt = main.RuntimeSession()
    opening = run(plugin._index_block(rt, event))
    assert "私密档案内容" not in opening
    block = run(plugin._recall_message(event, event.unified_msg_origin, "私密档案", rt))
    assert block and "私密档案内容" in block


def test_tool_search_and_read_cannot_reach_other_conversations_whisper(tmp_path):
    plugin = make_plugin(tmp_path)
    alice = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:FriendMessage:123")
    bob = FakeEvent("Bot-A", sender_id="456", umo="Bot-A:FriendMessage:456")
    alice_store = plugin._store.whisper_scope(memstore_key(alice))
    run(alice_store.write("secret.md", thing("secret", body="只属于爱丽丝的秘密")))

    # 另一个人在自己的私聊里搜不到
    result = run(plugin.memory_search(bob, "爱丽丝的秘密", "whisper", "all", file="secret"))
    assert "secret.md" not in result and "只属于爱丽丝的秘密" not in result

    # 群聊里也搜不到、读不到
    group = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:GroupMessage:900")
    result = run(plugin.memory_search(group, "爱丽丝的秘密", "all", "any", file="secret"))
    assert "secret.md" not in result
    result = run(plugin.memory_read(group, "whisper", "secret.md"))
    assert "只属于爱丽丝的秘密" not in result

    # 本人私聊里能读
    result = run(plugin.memory_read(alice, "whisper", "secret.md"))
    assert "只属于爱丽丝的秘密" in result


def memstore_key(event):
    from support import pkg_memstore

    return pkg_memstore.safe_key(event.unified_msg_origin)


def test_request_injects_guidance_opening_and_recall_as_temp_parts(tmp_path):
    import types

    plugin = make_plugin(tmp_path)
    seed(plugin)
    event = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:GroupMessage:900")
    notebook = plugin._store.notebook_scope("Bot-A")
    run(notebook.write("weekend.md", thing("weekend", description="开黑", body="每周六晚上八点")))
    run(
        notebook.write(
            "self.md",
            thing("self", description="设定", body="群聊请求里的自我设定。"),
        )
    )

    req = types.SimpleNamespace(
        prompt="周六开黑吗",
        contexts=[{"role": "user", "content": "早"}, {"role": "assistant", "content": "早"}],
        system_prompt="你是测试机器人。",
        conversation=types.SimpleNamespace(cid="conv-1"),
        func_tool=None,
        image_urls=[],
        extra_user_content_parts=[],
    )
    run(plugin._process_request(event, req))
    assert req.system_prompt == "你是测试机器人。" + plugin._guidance(event.unified_msg_origin)
    texts = [part["text"] for part in req.extra_user_content_parts]
    opening = next(text for text in texts if text.startswith("<memory_pod_index>"))
    assert "11 月 11 日新员工 teto 入职" in opening
    assert "notebook/user-123.md" not in opening  # 群聊不钉档案
    assert "weekend.md" in opening  # 小本本索引
    assert "# 我自己" in opening and "群聊请求里的自我设定。" in opening
    assert any(part.get("_no_save") is True for part in req.extra_user_content_parts)
    assert any(text.startswith("<memory_pod_recall>") for text in texts)

    # 记忆不变时第二次请求的开头块逐字不变
    first = opening
    req2 = types.SimpleNamespace(
        prompt="周六开黑吗",
        contexts=req.contexts,
        system_prompt="你是测试机器人。",
        conversation=types.SimpleNamespace(cid="conv-1"),
        func_tool=None,
        image_urls=[],
        extra_user_content_parts=[],
    )
    run(plugin._process_request(event, req2))
    second = next(
        part["text"]
        for part in req2.extra_user_content_parts
        if part["text"].startswith("<memory_pod_index>")
    )
    assert second == first


def test_handoff_review_uses_target_memory_without_chat_side_effects(tmp_path, monkeypatch):
    from types import SimpleNamespace

    plugin = make_plugin(tmp_path)
    seed(plugin)
    event = FakeEvent("Bot-A", sender_id="123")
    umo = event.unified_msg_origin
    whisper = plugin._whisper_scope(umo)
    run(whisper.write("target.md", thing("target", body="交接关键词的目标记忆")))
    other = plugin._whisper_scope("Bot-A:FriendMessage:456")
    run(other.write("source.md", thing("source", body="交接关键词的来源记忆")))
    target_rt = run(plugin._runtime(umo))
    target_rt.cid = "ordinary"
    target_rt.turn_count = 7
    target_rt.reminder_sent = True
    target_rt.seen = {"notebook/read.md": "previous"}
    extras = {"whale_wake_handoff_review": True}
    event.get_extra = extras.get
    event.set_extra = extras.__setitem__

    def forbidden(*args, **kwargs):
        raise AssertionError("handoff touched regular chat state")

    for name in ("_touch_registry", "_maybe_remind", "_schedule_history_cleanup",
                 "_maybe_forget", "_save_stats", "_restore_identities"):
        monkeypatch.setattr(plugin, name, forbidden)
    contexts = [{"role": "assistant", "content": "目标会话历史"}]
    req = SimpleNamespace(prompt="交接关键词", contexts=contexts, system_prompt="原系统内容",
                          conversation=SimpleNamespace(cid="review"), extra_user_content_parts=[])
    run(plugin.inject_memory(event, req))
    assert extras["whale_wake_handoff_memory_ready"] is True
    assert req.prompt == "交接关键词" and req.contexts is contexts
    assert req.system_prompt.startswith("原系统内容")
    opening = next(p["text"] for p in req.extra_user_content_parts
                   if p["text"].startswith("<memory_pod_index>"))
    recall = next(p["text"] for p in req.extra_user_content_parts
                  if p["text"].startswith("<memory_pod_recall>"))
    assert "身份：工程师，喜欢猫" in opening and "target.md" not in opening
    assert "交接关键词的目标记忆" in recall and "来源记忆" not in recall
    assert target_rt.cid == "ordinary" and not target_rt.index_loaded
    assert target_rt.turn_count == 7 and target_rt.reminder_sent
    assert target_rt.seen == {"notebook/read.md": "previous"}
    assert whisper.usage_of("target.md").uses == 0
    run(plugin.record_usage(event, SimpleNamespace(raw_completion={"usage": {"prompt_tokens": 123}})))
    assert target_rt.stats.actual == 0


def test_board_notice_from_one_bot_visible_to_another_with_signature(tmp_path):
    plugin = make_plugin(tmp_path)
    run(
        plugin._store.board_scope().write(
            "notice.md",
            thing(
                "notice",
                description="新员工",
                body="11 月 11 日新员工 teto 入职",
                signature="管理员",
            ),
        )
    )
    for platform in ("Bot-A", "Bot-B"):
        event = FakeEvent(platform, "1", f"{platform}:GroupMessage:1")
        opening = run(plugin._index_block(main.RuntimeSession(), event))
        assert "11 月 11 日新员工 teto 入职" in opening
        assert "署名：管理员" in opening


def test_opening_with_origin_note_stays_byte_stable(tmp_path):
    """开头块的来源标注在快照生成时算好，记忆不变时逐轮逐字不变。"""
    plugin = make_plugin(tmp_path)
    group = FakeEvent(
        "Bot-A",
        "123",
        umo="Bot-A:GroupMessage:900",
        name="小明",
        group_id="900",
        group_name="合成群名-甲子园",
    )
    run(
        plugin.memory_write(
            group, "notebook", "user-123.md", "person", "小明档案", "身份：工程师"
        )
    )
    private = FakeEvent("Bot-A", "123", umo="Bot-A:FriendMessage:123", name="小明")
    rt = main.RuntimeSession()
    first = run(plugin._index_block(rt, private))
    second = run(plugin._index_block(rt, private))
    assert first == second
    assert "（本人说的）" in first
    assert "合成群名-甲子园" not in first


def test_opening_index_marks_origin_from_other_conversations(tmp_path):
    """开头块的小本本索引行也要注明来源，且不写群名、群号（PLAN 3.9.1 第 4 条）。"""
    plugin = make_plugin(tmp_path)
    group = FakeEvent(
        "Bot-A",
        "123",
        umo="Bot-A:GroupMessage:900",
        name="小明",
        group_id="900",
        group_name="合成群名-甲子园",
    )
    run(
        plugin.memory_write(
            group, "notebook", "plan.md", "note", "周末开黑安排", "周六晚上开黑"
        )
    )
    other = FakeEvent("Bot-A", "456", umo="Bot-A:FriendMessage:456", name="小红")
    opening = run(plugin._index_block(main.RuntimeSession(), other))
    assert "plan.md" in opening
    assert "小明在群聊里说的" in opening
    assert "合成群名-甲子园" not in opening and "900" not in opening
    # 同一段对话里写的条目：来源全部是当前对话，不标注
    same = run(plugin._index_block(main.RuntimeSession(), group))
    assert "plan.md" in same
    assert "在群聊里说的" not in same


# ------------------------------------------------------- 3.10.2 主题档案


def test_topic_profile_not_pinned_and_not_forced(tmp_path):
    """只有主档案进私聊开头块、按身份强制召回；主题档案只按关键词召回。"""
    plugin = make_plugin(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    run(notebook.write("user-123.md", person_file("123", "身份：工程师")))
    run(
        notebook.write(
            "user-123-games.md",
            thing(
                "user-123-games",
                description="游戏偏好",
                body="周末喜欢玩英雄联盟。",
                mem_type="person",
            ),
        )
    )

    # 私聊开头块只钉主档案，主题档案的正文不出现
    private = FakeEvent("Bot-A", sender_id="123")
    opening = run(plugin._index_block(main.RuntimeSession(), private))
    assert "### notebook/user-123.md" in opening
    assert "身份：工程师" in opening
    assert "英雄联盟" not in opening
    assert "### notebook/user-123-games.md" not in opening

    # 群聊：发送者身份只强制召回主档案
    group = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:GroupMessage:900")
    block = run(
        plugin._recall_message(group, group.unified_msg_origin, "今天好累", None)
    )
    assert block is not None
    assert "notebook/user-123.md" in block
    assert "英雄联盟" not in block

    # 聊到主题相关内容时，主题档案按关键词召回
    block = run(
        plugin._recall_message(
            group, group.unified_msg_origin, "周末一起玩英雄联盟吗", None
        )
    )
    assert block is not None
    assert "notebook/user-123-games.md" in block
    assert "英雄联盟" in block


def test_legacy_types_are_rendered_as_note_and_person_by_filename(tmp_path):
    """旧类型不报错：普通文件按 note 注入，user- 文件名按人物档案钉住。"""
    plugin = make_plugin(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    run(
        notebook.write(
            "legacy.md",
            thing("legacy", description="旧类型的笔记", body="旧类型的内容", mem_type="legacy"),
        )
    )
    run(
        notebook.write(
            "user-123.md",
            thing("user-123", description="阿杰", body="旧档案的正文", mem_type="user"),
        )
    )
    event = FakeEvent("Bot-A", sender_id="123")
    opening = run(plugin._index_block(main.RuntimeSession(), event))
    assert "legacy.md" in opening
    # 私聊时 user-123.md 按文件名是人物档案，正文进开头块
    assert "### notebook/user-123.md（person｜" in opening
    assert "旧档案的正文" in opening

    # 群聊里不钉档案，但旧类型的笔记照常按 note 召回并标注类型
    group = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:GroupMessage:900")
    block = run(
        plugin._recall_message(group, group.unified_msg_origin, "旧类型的内容", None)
    )
    assert block is not None
    assert "notebook/legacy.md（note｜" in block
    assert "旧类型的内容" in block


def test_opening_lists_today_and_yesterday_journal_files(tmp_path, monkeypatch):
    """开头块列出今天与昨天的日记文件名，方便跨日界读昨天那篇（3.13.5）。"""
    import time

    fixed = time.mktime((2026, 11, 27, 10, 0, 0, 0, 0, -1))
    monkeypatch.setattr(main.time, "time", lambda: fixed)
    plugin = make_plugin(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    for name in (
        "journal-2026-11-27.md",
        "journal-2026-11-26.md",
    ):
        run(
            notebook.write(
                name,
                thing(name[:-3], description=f"{name[:-3]} 的日记", mem_type="journal"),
            )
        )
    event = FakeEvent("Bot-A", sender_id="123")
    opening = run(plugin._index_block(main.RuntimeSession(), event))
    assert opening
    assert "# 日记文件" in opening
    assert "今天：小本本/journal-2026-11-27.md" in opening
    assert "昨天：小本本/journal-2026-11-26.md" in opening


def test_opening_refreshes_journal_files_after_journal_write(tmp_path, monkeypatch):
    """写完日记要马上重建开头块，已有会话的“今天”那行不能一直是旧的。"""
    import time

    fixed = time.mktime((2026, 11, 27, 10, 0, 0, 0, 0, -1))
    monkeypatch.setattr(main.time, "time", lambda: fixed)
    plugin = make_plugin(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    run(notebook.write("note.md", thing("note", body="普通记忆")))
    event = FakeEvent("Bot-A", sender_id="123")
    rt = run(plugin._runtime(event.unified_msg_origin))
    before = run(plugin._index_block(rt, event))
    assert before and "# 日记文件" not in before

    receipt = run(
        plugin.memory_edit(event, "notebook", "journal", "append", "", "今天的日记")
    )
    assert "已写日记" in receipt, receipt
    after = run(plugin._index_block(rt, event))
    assert after and "# 日记文件" in after
    assert "今天：小本本/journal-2026-11-27.md" in after


def test_group_opening_does_not_list_journal_files(tmp_path, monkeypatch):
    """3.13.1 只改私聊：群聊开头块不新增日记文件段。"""
    import time

    fixed = time.mktime((2026, 11, 27, 10, 0, 0, 0, 0, -1))
    monkeypatch.setattr(main.time, "time", lambda: fixed)
    plugin = make_plugin(tmp_path)
    notebook = plugin._store.notebook_scope("Bot-A")
    run(
        notebook.write(
            "journal-2026-11-27.md",
            thing("journal-2026-11-27", description="日常", mem_type="journal"),
        )
    )
    run(notebook.write("note.md", thing("note", body="普通记忆")))
    event = FakeEvent("Bot-A", sender_id="123", umo="Bot-A:GroupMessage:900")
    rt = run(plugin._runtime(event.unified_msg_origin))
    opening = run(plugin._index_block(rt, event))
    assert opening
    assert "# 日记文件" not in opening
    assert "今天：" not in opening
