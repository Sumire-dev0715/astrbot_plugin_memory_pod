"""注入编排：``on_llm_request`` 的请求前处理。

一次对话请求要往上下文里放四块东西，顺序固定：

1. 开头块：留言板告示、小本本索引、私聊人物档案、self.md 与今天的
   日记文件名。按会话缓存快照，对话切换、历史开头变化、跨天、WebUI
   改动后重建（PLAN 3.8.3）。
2. 召回块：本轮相关的少量记忆，附在本轮用户消息的附加内容里。
3. 心情与近况：和召回块同一个位置，改心情不破坏开头块的前缀缓存
   （PLAN 3.13.4）。
4. 写记忆提醒与日记提醒：同样放在附加内容里，不进会话历史
   （PLAN 3.8.5、3.13.5）。

这里的函数按上面的顺序编排，读盘、取运行时快照与拼接都集中在本模块；
渲染与判断仍调用 ``core.injection`` / ``core.recall`` / ``core.now`` /
``core.reminder`` 里已有的纯函数。函数第一个参数是插件实例：作用域存储、
配置、运行时表与平台接口都在插件上。``main.py`` 只保留钩子入口与几个
供测试/管理页按名字调用的薄包装。

附加内容都带 ``_no_save``：它们随本轮用户消息进入请求，回存历史时由
AstrBot 按内容块丢弃；同一个请求被重复处理时按块的起止标记去重。
"""

from __future__ import annotations

import asyncio
import time
from datetime import date, timedelta
from typing import TYPE_CHECKING

from astrbot.api import logger

from . import (
    LOG_PREFIX,
    compression,
    context_stats,
    expiry,
    history,
    identity,
    injection,
    journal,
    memstore,
    now as now_state,
    origin,
    prompts,
    recall,
    reminder,
    runtime,
    self_profile,
    session_view,
    tokens,
    turns,
)
from .session_view import RuntimeSession

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.provider import ProviderRequest

    from ..main import MemoryPodPlugin

# 召回块与写记忆提醒的 _no_save 数据声明；同一条请求被重复处理时据此避免重复追加。
RECALL_MARKER = recall.RECALL_BLOCK_OPEN
REMINDER_MARKER = reminder.REMINDER_BLOCK_OPEN
# 写记忆提醒的默认轮数间隔（配置 memory_reminder_turns）
DEFAULT_REMINDER_TURNS = 10


async def process_request(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent", req: "ProviderRequest"
) -> None:
    """一次对话请求的注入主流程；只读平台历史，不改写 ``req.contexts``。"""
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if not umo:
        return
    # 其他插件自行发起的模型调用（event.request_llm，不带对话也没有历史）
    # 同样经过这个钩子：它不是本会话的对话请求，不注入也不碰快照
    handoff = is_handoff_review(event)
    if not handoff and getattr(req, "conversation", None) is None and not (req.contexts or []):
        return
    # 交接审阅使用目标会话的记忆，运行状态独立于目标的真实聊天。
    rt = RuntimeSession() if handoff else await runtime.get_runtime(plugin, umo)
    now = time.time()
    if not handoff and runtime.touch_registry(plugin, event, umo):
        await runtime.flush_registry(plugin)
    # 只读地看一眼 AstrBot 交给我们的历史：插件不改写 req.contexts
    contexts = [m for m in (req.contexts or []) if isinstance(m, dict)]

    # ---- 对话切换 / 重置：快照、"看过"记录与提醒轮次都从零开始 ----
    cid = "" if handoff else await conversation_id(plugin, event, req)
    if not handoff and (cid != rt.cid or not contexts):
        rt.cid = cid
        rt.clear_index()
        # 新对话的模型没有上一段对话的记忆，整篇重写前要重新读
        rt.seen.clear()
        # "每隔 N 轮"按对话计数；旧对话的上下文提醒也不该压住新对话
        rt.turn_count = 0
        rt.reminder_sent = False

    # ---- AstrBot 截断或压缩改动了历史开头：通知提醒逻辑复位 ----
    # 快照是否重建由 index_block 的 snapshot_stale 统一判断；这里只
    # 取 truncated 标志给写记忆提醒用，不在这里清快照，避免同一条件
    # 两处决定重建。
    head = context_stats.history_head(contexts)
    truncated = False
    if rt.index_loaded:
        if rt.history_head is None:
            # 建快照时还没有历史；第一段历史出现时补记锚点，不重建
            if head:
                rt.history_head = head
        elif session_view.history_head_changed(rt, head):
            truncated = True
            logger.info(
                LOG_PREFIX
                + f"会话 {umo} 的历史开头被 AstrBot 截断或压缩改动，"
                "开头块快照重建"
            )

    # 召回打分用用户原话：取在加发送者标注之前
    query = str(req.prompt or "")

    # ---- 发送者标注：注入数字 ID，让记人不依赖可变可冒用的昵称 ----
    if handoff:
        req.prompt = prompts.neutralize_forgery(query)
    else:
        label_sender(event, req)

    memory_on = plugin._bool("enable_memory", True)

    if memory_on and not handoff:
        # 关闭记忆后不再动磁盘：历史与回收站的保留期清理也不跑
        plugin._schedule_history_cleanup()
        # 被遗忘的身份必选档案先恢复，开头块和本轮召回才能拿到全文；
        # 也要赶在遗忘扫描之前，恢复会记为刚用过，不能再被扫出去
        await restore_identities(plugin, event, umo, query)
        # ---- 遗忘扫描：长期没用到的记忆退出索引与召回（后台，按目录节流） ----
        runtime.maybe_forget(plugin, event, now)

    # ---- 开头块（对话内快照；新对话、历史开头变化、WebUI 改动后重读） ----
    opening = ""
    if memory_on:
        opening = await index_block(
            plugin, rt, event, contexts, record_usage=not handoff
        ) or ""
    guidance = plugin._guidance(umo) if memory_on else ""

    # ---- 相关记忆召回：附在本轮用户消息的附加内容里，不入会话历史 ----
    recall_block = None
    if memory_on:
        recall_block = await recall_message(
            plugin, event, umo, query, rt, record_usage=not handoff
        )

    # ---- 心情与近况：和召回块放在同一个位置（_no_save 附加内容），
    # 不进开头块——改心情不会让前缀缓存失效（PLAN 3.13.4） ----
    now_block = build_now_block(plugin, event, now, rt) if memory_on else None

    # ---- 记忆规范留在系统提示词；开头块与召回块都作为本轮用户消息的
    # 附加内容。AstrBot 的摘要压缩会把开头 system 消息当成最旧的一轮
    # 一起喂给摘要模型（round_utils.split_into_rounds），只有最新一轮的
    # 附加内容既不会被截断，也不会被压缩进摘要。 ----
    system_prompt = str(req.system_prompt or "")
    if guidance and guidance not in system_prompt:
        system_prompt += guidance
    req.system_prompt = system_prompt

    # ---- 开头块与召回块：_no_save 附加内容，不进会话历史 ----
    if opening:
        attach_temp_part(req, opening, prompts.INDEX_BLOCK_OPEN)
    if recall_block:
        attach_temp_part(req, recall_block, RECALL_MARKER)
    if now_block:
        attach_temp_part(req, now_block, now_state.NOW_BLOCK_OPEN)
    if handoff:
        event.set_extra("whale_wake_handoff_memory_ready", True)
        return

    # ---- 按插件看到的样子估算本轮上下文构成（AstrBot 截断之前） ----
    estimator = tokens.TokenEstimator()
    plugin_cost = estimator.text(opening)
    parts = {
        "system": estimator.text(system_prompt),
        "plugin": plugin_cost,
        "tools": context_stats.tool_schema_cost(
            getattr(req, "func_tool", None), estimator
        ),
        "history": estimator.messages(contexts),
        "prompt": estimator.text(str(req.prompt or ""))
        + estimator.scale(
            len(getattr(req, "image_urls", None) or []) * tokens.IMAGE_TOKENS
        ),
        # 心情与近况和召回块放在同一个位置，一起计入召回分项
        "recall": estimator.text((recall_block or "") + (now_block or "")),
    }
    rt.stats = context_stats.ContextStats(
        parts=parts,
        # 开头块是本轮用户消息的 _no_save 附加内容，并不在 system_prompt
        # 里；AstrBot 计数时会算上它，这里也必须计入总量，否则上下文快到
        # 截断/压缩时估算偏低（PLAN 3.8.5）。
        estimate=sum(parts.values()),
        actual=rt.stats.actual,
        cache_hit=rt.stats.cache_hit,
        request_at=now,
    )
    # 统计随状态落盘，重启/重载插件后 /mb_status 与面板仍能看到上一次的构成
    await runtime.save_stats(plugin, umo)

    # ---- 写记忆提醒：每 N 轮一次，以及 AstrBot 截断/压缩之前一次 ----
    if memory_on:
        await maybe_remind(
            plugin,
            req,
            rt,
            umo,
            event=event,
            truncated=truncated,
            estimate=rt.stats.estimate,
        )


def is_handoff_review(event: "AstrMessageEvent") -> bool:
    get_extra = getattr(event, "get_extra", None)
    return bool(callable(get_extra) and get_extra("whale_wake_handoff_review"))


async def maybe_remind(
    plugin: "MemoryPodPlugin",
    req: "ProviderRequest",
    rt: RuntimeSession,
    umo: str,
    *,
    event: "AstrMessageEvent",
    truncated: bool,
    estimate: int,
) -> None:
    """按 PLAN 3.8.5 与 3.13.5 决定本轮要不要加提醒。

    写记忆提醒与日记提醒放在同一个位置（_no_save 附加内容），不进
    会话历史；有日记提醒时并进同一个块。上下文触发的提醒发过一次后
    不再每轮重复；AstrBot 真的截断或压缩了历史、或上下文回到安全
    水位后复位，下一次逼近时再提醒。
    """
    rt.turn_count += 1
    if truncated:
        rt.reminder_sent = False
    every = max(
        0, plugin._int("memory_reminder_turns", DEFAULT_REMINDER_TURNS)
    )
    turn = await compression.prepare_turn(plugin, event, req, rt)
    if turn:
        window = turn.window
    else:
        window, _ = await plugin._resolve_window_for(umo)
    plan = reminder.plan_reminder(
        turn_count=rt.turn_count,
        every=every,
        estimate=estimate,
        window=window,
        # req.contexts 还不含本轮输入，4.30 的轮数检查包含本轮。
        turns=turns.conversation_turns(req.contexts) + 1,
        turn_limit=turn.turn_limit if turn else plugin._astrbot_turn_limit(umo),
        compression_percent=turn.percent if turn else None,
    )
    at_risk = bool(plan.context_reasons)
    if at_risk and rt.reminder_sent:
        # 这次截断/压缩之前已经提醒过：只保留每 N 轮的提醒，并且
        # 不能因为抑制掉上下文原因就把"已提醒"标志清掉，否则下一轮
        # 仍在水位之上时会再次提醒。
        plan = reminder.ReminderPlan(periodic=plan.periodic)
    elif not at_risk:
        rt.reminder_sent = False
    journal_lines: tuple[str, ...] = ()
    if plugin._is_private_event(event):
        journal_lines, _day = await journal_reminder_lines(
            plugin, event, time.time()
        )
    if not plan.wanted and not journal_lines:
        return
    block = reminder.build_block(plan, every, extra=journal_lines)
    if block:
        attach_temp_part(req, block, REMINDER_MARKER)
    if at_risk:
        if turn:
            turn.first_warning = not rt.reminder_sent
        rt.reminder_sent = True


async def journal_reminder_lines(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent", now: float
) -> tuple[tuple[str, ...], date | None]:
    """今天该不该提醒写日记；返回 (提醒正文, 日记日)。

    只管私聊；到了 ``journal_reminder_hour`` 以后、这一天还没写过小本本
    日记、也没有提醒过，才提醒。是否写过按小本本里日期为这一天的日记
    文件判断（PLAN 3.13.5）。
    """
    tz = plugin.expiry_timezone()
    start_hour = plugin.journal_day_start_hour()
    day = journal.journal_day(now, start_hour, tz)
    if not journal.reminder_due(
        now, start_hour, plugin.journal_reminder_hour(), tz
    ):
        return (), None
    platform = notebook_platform(event)
    if not platform:
        return (), None
    if await journal_written(plugin, platform, day):
        return (), None
    # 占用与检查在同一把锁里完成：两个私聊同时处理时只有一个收到
    # 同一天的提醒（PLAN 3.13.5「每个机器人每天一次」）。
    try:
        claimed = plugin._journal_reminder_state().claim(platform, day)
    except OSError as exc:
        logger.warning(LOG_PREFIX + f"记录日记提醒失败：{exc}")
        return (), None
    if not claimed:
        return (), None
    return journal.reminder_lines(), day


def notebook_platform(event: "AstrMessageEvent") -> str:
    """日记与提醒按机器人（平台 ID）分开；与 _notebook_scope 同一个键。"""
    return identity.platform_key(event)


async def journal_written(
    plugin: "MemoryPodPlugin", platform: str, day: date
) -> bool:
    """这一天的日记文件是否已经写在小本本里。

    按文件名日期认；type=journal 但不带日期的文件（管理页或旧数据）
    按它的 updated 落在哪个日记日来认，不能让这种日记写了还提醒。
    """
    store = plugin._store.notebook_scope(platform)
    headers = await asyncio.to_thread(store.headers)
    key = day.isoformat()
    tz = plugin.expiry_timezone()
    start_hour = plugin.journal_day_start_hour()
    for header in headers:
        if not journal.is_journal(header.file, header.type):
            continue
        file_date = journal.journal_date(header.file)
        if file_date == key:
            return True
        if (
            not file_date
            and header.updated > 0
            and journal.journal_day(header.updated, start_hour, tz) == day
        ):
            return True
    return False


def attach_temp_part(req: "ProviderRequest", block: str, marker: str) -> None:
    """把注入块作为本轮用户消息的附加内容放进去。

    AstrBot 的 ProviderRequest 文档明确这个字段用于"不能持久化的每轮
    上下文"（star/context.py 第 254 行）；内容块带 _no_save，回存历史时
    由 dump_messages_with_checkpoints 丢弃，提供商发送前也会忽略。
    同一个请求被重复处理时按 marker 去重，不重复追加。
    """
    parts = list(getattr(req, "extra_user_content_parts", None) or [])
    for part in parts:
        # 只认我们自己追加的、以 marker 开头的 _no_save 块。不能用
        # "text 里包含 marker"来判断：开头块索引里的记忆描述、别的
        # 插件/平台追加的提醒文本都可能在中间带上同样的字符串，
        # 那样会把召回块或提醒块静默吞掉。
        if isinstance(part, dict):
            text = part.get("text")
            no_save = bool(part.get("_no_save"))
        else:
            text = getattr(part, "text", "")
            no_save = bool(getattr(part, "_no_save", False))
        if no_save and isinstance(text, str) and text.lstrip().startswith(marker):
            return
    parts.append({"type": "text", "text": block, "_no_save": True})
    req.extra_user_content_parts = parts


async def conversation_id(
    plugin: "MemoryPodPlugin",
    event: "AstrMessageEvent",
    req: "ProviderRequest",
) -> str:
    conversation = getattr(req, "conversation", None)
    cid = str(getattr(conversation, "cid", "") or "")
    if cid:
        return cid
    try:
        mgr = plugin.context.conversation_manager
        cid = await mgr.get_curr_conversation_id(event.unified_msg_origin)
        return str(cid or "")
    except Exception:  # noqa: BLE001
        return ""


def label_sender(
    event: "AstrMessageEvent",
    req: "ProviderRequest",
) -> None:
    """在用户消息开头注入 [发送者：…] 标注。

    QQ 群聊 → 群名片｜QQ名｜QQ号，QQ 私聊 → QQ名｜QQ号，
    其他平台 → 名称｜ID。标注随消息进入会话历史，群聊里跨轮次
    也能分清谁说了什么；LLM 记人时以数字 ID 为锚（名称可变、可被冒用）。
    正文里伪造的标注前缀和记忆块标签会先被改写为全角版本，半角版本
    因此只可能来自插件。
    """
    prompt = str(req.prompt or "")
    if not prompt:
        return
    info = identity.parse_event_identity(event)
    if not info.sender_id:
        # 没有可信身份也要清洗正文，伪造的块标签不能冒充插件提醒
        req.prompt = prompts.neutralize_forgery(prompt)
        return
    qq_name, group_card, is_group = identity.sender_raw_fields(event)
    tag = prompts.build_sender_tag(
        info.sender_id,
        display_name=info.sender_name,
        qq_name=qq_name,
        group_card=group_card,
        is_group=is_group,
    )
    if not tag:
        return
    first_line, sep, rest = prompt.partition("\n")
    if first_line == tag:
        # 同一请求被重复处理时不叠加标注；正文其余部分仍要把伪造的
        # 半角标注与块标签改写掉，否则用户只要把首行写成自己的真实
        # 标注，后面伪造的标签就能原样进入会话历史
        body = prompts.neutralize_forgery(rest) if sep else ""
        req.prompt = f"{tag}\n{body}" if sep else tag
        return
    req.prompt = f"{tag}\n{prompts.neutralize_forgery(prompt)}"


def journal_refs(
    headers: list[memstore.MemoryHeader], day: date
) -> list[str]:
    """开头块用的日记引用：某作用域里文件名日期是这一天的日记。

    只认按日期命名的日记文件；type=journal 但没有日期文件名的旧文件
    无法归到具体哪一天，不进今天/昨天的清单。一天一个文件后按文件名
    排序就是日期顺序。
    """
    key = day.isoformat()
    return [
        f"{memstore.SCOPE_LABELS[memstore.SCOPE_NOTEBOOK]}/{header.file}"
        for header in sorted(headers, key=lambda item: item.file)
        if journal.is_journal(header.file, header.type)
        and journal.journal_date(header.file) == key
    ]


async def index_block(
    plugin: "MemoryPodPlugin",
    rt: RuntimeSession,
    event: "AstrMessageEvent",
    contexts: list[dict] | None = None,
    *,
    record_usage: bool = False,
) -> str | None:
    """开头块读取留言板和小本本。私聊可显示发送者档案、日记文件名与授权登记。

    快照在对话切换、历史开头变化、相关记忆改动、身份变化或跨天时刷新。
    contexts 用来记下历史开头指纹，record_usage 只在实际发给模型时置真。
    """
    pin_key = pin_profile_key(event)
    now = time.time()
    tz = plugin.expiry_timezone()
    private = plugin._is_private_event(event)
    grant = (
        plugin._whisper_grant_state(event, migrate_legacy=False) if private else ""
    )
    # 跨天或跨过日界后第一轮重建快照：留言板告示按日历日期判断到期，
    # 日记的今天/昨天与日记提醒按日界算（PLAN 3.13.5）。历史开头指纹
    # 只在调用方给了 contexts 时参与判断。
    today = expiry.local_date(now, tz)
    start_hour = plugin.journal_day_start_hour()
    journal_today = journal.journal_day(now, start_hour, tz)
    history_fingerprint = (
        context_stats.history_head(contexts) if contexts is not None else None
    )
    if not session_view.snapshot_stale(
        rt,
        now,
        history_fingerprint,
        tz=tz,
        day_start_hour=start_hour,
        pin_key=pin_key,
        whisper_grant=grant,
    ):
        if record_usage:
            # 钉在开头块的档案与留言板每轮都真的发给了模型，使用统计也要记；
            # 模型也确实看过这些全文，整篇重写前不必再读一遍（PLAN 3.8.4）
            await note_pinned_usage(plugin, rt, event)
            await note_board_usage(plugin)
            await note_self_usage(plugin, event)
            rt.seen.update(rt.index_seen)
        return rt.index_block
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    notices = await board_notices(plugin, now)
    board_text = injection.render_board_notices(notices)
    notebook_scope = plugin._notebook_scope(event)
    notebook_snap = await notebook_scope.load_index()
    self_content: str | None = None
    self_name = ""
    self_text = ""
    # self.md 常驻开头块，私聊和群聊都放（PLAN 3.13.4）：精简后的
    # 人格对所有会话生效；群聊里不放的话，她就只剩通用的语言风格。
    # 私密设定算彩蛋，讲不讲由她自己判断。OtherMessage 等来源不明的
    # 会话不注入；召回仍然跳过它。
    if plugin._is_chat_event(event):
        self_name = plugin._self_file_name(notebook_scope)
        if self_name:
            self_content = await notebook_scope.read(self_name)
        self_text = injection.self_profile_text(self_content)
    # 索引行也要注明来源：小本本在别的对话里写下的条目，在这个会话的
    # 开头块里不能看起来像本地记录（PLAN 3.9.1 第 4 条）
    current_session = origin.session_hash(umo)
    notebook_headers = await asyncio.to_thread(notebook_scope.headers)
    notebook_index = injection.annotate_index(
        notebook_snap.text,
        memstore.SCOPE_NOTEBOOK,
        notebook_headers,
        current_session,
        now,
    )
    # 私聊只列小本本的今天和昨天日记，不探测悄悄话文件。
    journal_files = ""
    if private:
        yesterday = journal_today - timedelta(days=1)
        journal_files = injection.journal_files_text(
            journal_refs(notebook_headers, journal_today),
            journal_refs(notebook_headers, yesterday),
        )
    profiles: list[injection.MemoryView] = []
    pinned: dict[str, str] = {}
    if pin_key:
        profiles, pinned = await pinned_profiles(plugin, event)
    rt.index_block = injection.build_opening_block(
        board_text,
        notebook_index,
        profiles,
        now,
        whisper_status=injection.whisper_status_text(grant),
        self_profile=self_text,
        journal_files=journal_files,
    )
    rt.self_text = self_text
    rt.index_loaded = True
    rt.index_day = today
    rt.index_journal_day = journal_today
    rt.index_pin_key = pin_key
    rt.index_whisper_grant = grant
    rt.index_pinned = pinned
    if contexts is not None:
        head = context_stats.history_head(contexts)
        rt.history_head = head or None
    rt.index_refs = {
        f"{memstore.SCOPE_NOTEBOOK}/{name}"
        for name in injection.indexed_names(notebook_snap.text)
    }
    # 开头块里真正带全文的条目：模型看过这一版，整篇重写前不必再读。
    # 只列标题、或正文被单条上限瘦身的条目不算。
    seen: dict[str, str] = {}
    if self_content and self_text and self_name and (
        len(memstore.parse_memory(self_content).body) <= injection.FILE_CHARS
    ):
        # self.md 全文真在开头块里，整篇重写前不必再读一遍（PLAN 3.8.4）
        seen[f"{memstore.SCOPE_NOTEBOOK}/{self_name}"] = history.content_sha1(
            self_content
        )
    for notice in injection.board_full_notices(notices):
        if notice.digest:
            seen[f"{memstore.SCOPE_BOARD}/{notice.file}"] = notice.digest
    for view in profiles:
        digest = pinned.get(view.ref, "")
        if digest and not view.truncated:
            seen[view.ref] = digest
    rt.index_seen = seen
    if record_usage:
        await note_pinned_usage(plugin, rt, event)
        await note_board_usage(plugin)
        await note_self_usage(plugin, event)
        rt.seen.update(seen)
    return rt.index_block


async def note_board_usage(plugin: "MemoryPodPlugin") -> None:
    """留言板每轮都整块发给模型（全文或标题），算作被用到。

    不记的话，开启遗忘后告示会按 updated 被移出开头块，整理时也会被
    当成"从未被用到"。已过期的告示不在开头块里，不能记成用过。
    """
    store = plugin._board_scope()
    now = time.time()
    tz = plugin.expiry_timezone()
    headers = await asyncio.to_thread(store.headers)
    names = [
        header.file
        for header in headers
        if not expiry.is_expired(header.expires, now, tz)
    ]
    if names:
        await asyncio.to_thread(store.note_used, names)


async def note_self_usage(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent"
) -> None:
    """self.md 每轮都整篇进私聊和群聊的开头块，算作被用到（PLAN 3.13.4）。

    不记的话，长期稳定的自我设定会被遗忘扫描当成"从没用过"；它本身
    也豁免遗忘，但使用统计要如实反映它每轮都在上下文里。OtherMessage
    等不注入 self.md 的会话也不记使用。
    """
    if not plugin._is_chat_event(event):
        return
    store = plugin._notebook_scope(event)
    name = plugin._self_file_name(store)
    if name:
        await asyncio.to_thread(store.note_used, [name])


async def board_notices(
    plugin: "MemoryPodPlugin", now: float | None = None
) -> list[injection.BoardNotice]:
    """读全部留言板告示，带磁盘内容摘要供"看过"记录使用。

    已过期的告示不再放进开头块（文件保留，仍可用 memory_read 读到）；
    到期日当天仍有效，按 AstrBot 配置的时区算（PLAN 3.9.2）。
    """
    store = plugin._board_scope()
    now = time.time() if now is None else now
    headers = await asyncio.to_thread(store.headers)
    notices: list[injection.BoardNotice] = []
    for header in headers:
        content = await store.read(header.file)
        if content is None:
            continue
        doc = memstore.parse_memory(content)
        if notice_expired(plugin, doc.expires, now):
            continue
        notices.append(
            injection.BoardNotice(
                file=header.file,
                title=doc.description or header.description,
                body=doc.body,
                signature=doc.signature,
                written=header.updated,
                digest=history.content_sha1(content),
            )
        )
    return notices


def notice_expired(
    plugin: "MemoryPodPlugin", expires: str, now: float | None = None
) -> bool:
    """留言板告示是否已过期（到期日当天仍有效）。

    时区取 AstrBot 的全局配置，没有配置时用本机时区；没写 expires
    或写坏了都当作长期有效，避免旧文件被误判。
    """
    return expiry.is_expired(
        expires, time.time() if now is None else now, plugin.expiry_timezone()
    )


def pin_profile_key(event: "AstrMessageEvent") -> tuple:
    """私聊人物档案的快照签名；不是私聊时为空元组（不钉档案）。

    私聊里发送者的档案固定进开头块，不再每轮召回；群聊里不钉任何
    人的档案。
    """
    info = identity.parse_event_identity(event)
    if not info.is_private:
        return ()
    if not info.sender_id or not memstore.is_primary_person_file(
        f"user-{info.sender_id}.md"
    ):
        return ()
    platform = identity.platform_key(event)
    return ("pin", platform, info.sender_id)


async def pinned_profiles(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent"
) -> tuple[list[injection.MemoryView], dict[str, str]]:
    """按当前发送者的精确文件名读取小本本主档案。"""
    pin_key = pin_profile_key(event)
    if not pin_key:
        return [], {}
    _, _, sender_id = pin_key
    name = f"user-{sender_id}.md"
    store = plugin._notebook_scope(event)
    content = await store.read(name)
    if content is None:
        return [], {}
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    view = injection.prepare_view(
        f"{memstore.SCOPE_NOTEBOOK}/{name}",
        content,
        memstore.parse_stamp(memstore.parse_memory(content).updated)
        or store.mtime(name)
        or 0.0,
        current_session=origin.session_hash(umo),
        now=time.time(),
    )
    return [view], {view.ref: history.content_sha1(content)}


async def note_pinned_usage(
    plugin: "MemoryPodPlugin", rt: RuntimeSession, event: "AstrMessageEvent"
) -> None:
    """只记录开头块实际发出的小本本人物档案。"""
    names = [
        ref.split("/", 1)[1]
        for ref in rt.index_pinned
        if ref.startswith(f"{memstore.SCOPE_NOTEBOOK}/")
    ]
    if names:
        store = plugin._notebook_scope(event)
        await asyncio.to_thread(store.note_used, names)


def build_now_block(
    plugin: "MemoryPodPlugin",
    event: "AstrMessageEvent",
    moment: float | None = None,
    rt: RuntimeSession | None = None,
) -> str:
    """私聊里显示这个机器人的心情与近况；群聊返回空串。

    状态按机器人（平台 ID）存，同一台机器人的所有私聊共用一份；
    到期的近况与 24 小时没更新的心情由 core.now 过滤。rt 用来记下
    这次显示的近况顺序，memory_now 按序号删时以它为锚。
    """
    if not plugin._is_private_event(event):
        if rt is not None:
            rt.now_statuses = ()
        return ""
    platform = identity.platform_key(event)
    if not platform:
        if rt is not None:
            rt.now_statuses = ()
        return ""
    mood, statuses = plugin._now.snapshot(platform, moment)
    if rt is not None:
        rt.now_statuses = tuple(statuses)
    return (
        now_state.render_block(
            mood,
            statuses,
            prompts.DATA_NOTICE,
            tz=plugin.expiry_timezone(),
        )
        or ""
    )


async def recall_message(
    plugin: "MemoryPodPlugin",
    event: "AstrMessageEvent",
    umo: str,
    query: str,
    rt: RuntimeSession | None = None,
    *,
    record_usage: bool = True,
) -> str | None:
    """挑出本轮相关的记忆，拼成召回块；失败只记日志。

    召回只按关键词匹配，`recall_max_files` 填 0 即关闭。rt 带上开头块
    的快照信息：快照里已钉住的人物档案不再进入召回候选，快照之后被
    改过的档案则附上最新全文并注明"以这里为准"。
    """
    limit = plugin._int("recall_max_files", recall.DEFAULT_MAX_FILES)
    if limit <= 0:
        # 关闭召回就什么都不做：不恢复已遗忘的身份文件，也不额外注入块
        return None
    try:
        # 只召回小本本与当前这段对话的悄悄话；别的对话的悄悄话不在候选里
        scopes: list[tuple[str, memstore.ScopeStore]] = [
            (memstore.SCOPE_NOTEBOOK, plugin._notebook_scope(event)),
            (memstore.SCOPE_WHISPER, plugin._whisper_scope(umo)),
        ]
        stores: dict[str, memstore.ScopeStore] = dict(scopes)
        query = prompts.strip_sender_tag(query)
        sender_id, _ = plugin._sender_identity(event)
        forced = recall.identity_files(
            sender_id, plugin._mentioned_ids(event), query
        )
        pinned = dict(rt.index_pinned) if rt is not None else {}
        updates = await pinned_updates(stores, pinned)
        candidates: list[recall.Candidate] = []
        for label, store in scopes:
            for header in await asyncio.to_thread(store.headers):
                # self.md 常驻开头块，不参与召回（PLAN 3.13.4），
                # 否则同一份 3000 字正文会在每轮重复占召回预算
                if (
                    label == memstore.SCOPE_NOTEBOOK
                    and self_profile.is_self_name(header.file)
                ):
                    continue
                cand = recall.Candidate(label, header)
                # 已经钉在开头块的档案不再每轮重复召回
                if cand.ref in pinned:
                    continue
                candidates.append(cand)
        if not candidates and not updates:
            return None
        # 挑选、读文件、分档、截断与渲染统一在 core.recall 里
        plan = await recall.assemble_recall(
            stores,
            candidates,
            query=query,
            forced_files=forced,
            limit=limit,
            data_notice=prompts.DATA_NOTICE,
            full_files=max(
                0, plugin._int("recall_full_files", recall.DEFAULT_FULL_FILES)
            ),
            extra_items=updates,
            indexed_refs=rt.index_refs if rt is not None else None,
            current_session=origin.session_hash(umo),
        )
        # 被召回就算用到：使用统计是遗忘与整理的依据；快照后更新、本轮
        # 实际附上的档案同样算用到
        if record_usage:
            for label, names in plan.used.items():
                await asyncio.to_thread(stores[label].note_used, names)
            for item in updates:
                scope, _, file = item.ref.partition("/")
                store = stores.get(scope)
                if store is not None:
                    await asyncio.to_thread(store.note_used, [file])
        if record_usage and rt is not None:
            # 本轮真正带全文的召回条目也算"模型看过这一版"；被单条上限
            # 瘦身的条目只给了一部分，不能据此整篇重写（PLAN 3.8.4）
            for section in plan.sections:
                if not section.truncated:
                    rt.seen[section.item.ref] = history.content_sha1(
                        section.item.content
                    )
        return plan.block
    except Exception:  # noqa: BLE001 - 召回是锦上添花，失败不影响本轮
        logger.warning(LOG_PREFIX + f"会话 {umo} 相关记忆召回失败", exc_info=True)
        return None


async def pinned_updates(
    stores: dict[str, memstore.ScopeStore],
    pinned: dict[str, str],
) -> list[recall.Recalled]:
    """快照之后被改过的人物档案：读最新内容，本轮以召回块里的全文为准。

    内容摘要与快照一致时不附；被删除时没有最新全文可附。返回值按
    开头块里的档案顺序排列，assemble_recall 会把它们放在块首且不占
    召回全文名额。
    """
    updates: list[recall.Recalled] = []
    for ref, digest in pinned.items():
        scope, _, file = ref.partition("/")
        store = stores.get(scope)
        if store is None:
            continue
        content = await store.read(file)
        if content is None or history.content_sha1(content) == digest:
            continue
        updates.append(
            recall.Recalled(
                ref,
                content,
                memstore.parse_stamp(memstore.parse_memory(content).updated)
                or store.mtime(file)
                or 0.0,
                note=recall.PROFILE_UPDATED_NOTE,
            )
        )
    return updates


async def restore_identities(
    plugin: "MemoryPodPlugin",
    event: "AstrMessageEvent",
    umo: str,
    query: str,
) -> None:
    """身份必选的人物档案被遗忘后，这个人又出现时先恢复再建开头块。

    小本本档案可用于开头块和召回。当前私聊的悄悄话档案仅用于独立召回。
    """
    if not plugin._forgetting_on():
        return
    sender_id, _ = plugin._sender_identity(event)
    forced = recall.identity_files(
        sender_id, plugin._mentioned_ids(event), query
    )
    if not forced:
        return
    private = bool(pin_profile_key(event))
    scopes = [
        (memstore.SCOPE_NOTEBOOK, plugin._notebook_scope(event)),
        (memstore.SCOPE_WHISPER, plugin._whisper_scope(umo)),
    ]
    restored = await remember_identity(
        scopes,
        forced,
        plugin._event_actor(event),
        whisper_name=f"user-{sender_id}.md" if private and sender_id else "",
        audit=await plugin._audit_context(event),
    )
    if any(label == memstore.SCOPE_NOTEBOOK for label, _ in restored):
        plugin.invalidate_scope(memstore.SCOPE_NOTEBOOK)


async def remember_identity(
    scopes: list[tuple[str, memstore.ScopeStore]],
    forced: list[str],
    actor: str = "",
    whisper_name: str = "",
    audit: history.AuditContext | None = None,
) -> list[tuple[str, str]]:
    """把已遗忘的身份必选档案恢复回在册，返回恢复的 (作用域, 文件名)。

    小本本用 forced（发送者、被 @ 的人、正文里的数字 ID）；悄悄话只在
    私聊里恢复发送者本人的档案，避免群聊把别人的悄悄话档案翻出来。
    """
    restored: list[tuple[str, str]] = []
    for label, store in scopes:
        if label in recall.FORCED_SCOPES:
            names = forced
        elif label == memstore.SCOPE_WHISPER and whisper_name:
            names = [whisper_name]
        else:
            continue
        for name in names:
            if store.exists(name) or not store.has_forgotten(name):
                continue
            report = await store.restore(name, actor=actor, audit=audit)
            if report.ok:
                restored.append((label, name))
                logger.info(
                    LOG_PREFIX + f"{label} 记忆 {name} 已从遗忘中恢复（此人再次出现）"
                )
            else:
                logger.debug(LOG_PREFIX + f"恢复 {label}/{name} 失败：{report.message}")
    return restored
