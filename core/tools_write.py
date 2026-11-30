"""聊天侧写入工具：memory_write、memory_edit、memory_delete、memory_now。

main.py 只保留 ``@filter.llm_tool`` 注册入口、参数 docstring（AstrBot 用它
生成工具 schema）和平台适配用的 ``_bot_name``；本模块负责写入类工具的
校验与实现：

- 写前的统一拦截：插件停用、日记只能写小本本、悄悄话授权不足时的
  拒绝回执与拒绝审计；
- 写入层需要的文件清单与类型表（含已遗忘副本）、整篇重写前的「看过」
  校验、留言板告示到期日的沿用；
- 落盘后的回执：悬空链接、过长文件与 self.md 精简提醒，以及按作用域
  作废开头块快照；
- 删除的保护规则与 memory_now 的心情、近况写入。

这里不依赖 AstrBot 装饰器；函数第一个参数是插件实例，用它取作用域
存储、运行时快照、会话身份、审计上下文、心情近况状态与写后快照失效
等插件辅助。工具方法的 docstring 与签名留在 main.py，对外 schema 不变。
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from astrbot.api import logger

from . import (
    LOG_PREFIX,
    expiry,
    history,
    insights,
    journal,
    memstore,
    now as now_state,
    prompts,
    registry,
    self_profile,
    whisper_state,
    writer,
)

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

    from ..main import MemoryPodPlugin
    from .session_view import RuntimeSession


def _tool_disabled(plugin: "MemoryPodPlugin") -> str:
    if not plugin._bool("enable_memory", True):
        return "记忆功能已在插件配置中停用。"
    return ""


def _journal_scope_refusal(scope: str, file: str, mem_type: str = "") -> str:
    """日记写到小本本以外的作用域时的统一回执（PLAN 3.13.5）。

    ``file=journal``、``type=journal``、按日期命名的日记文件都算日记；
    悄悄话、留言板与群聊的悄悄话一律拒绝，回执说明可以记成悄悄话笔记。
    """
    if scope == memstore.SCOPE_NOTEBOOK:
        return ""
    raw = (file or "").strip().lstrip("/")
    if raw.lower() == writer.JOURNAL_TARGET:
        return writer.JOURNAL_SCOPE_RECEIPT
    name = writer.normalize_file(raw) if raw else ""
    # file=journal.md 这类写法也是日记占位名，不能当成普通笔记写进
    # 悄悄话；已有的 type=journal 不带头文件名由写入层的类型检查拦。
    if name.lower() == (
        f"{writer.JOURNAL_TARGET}{memstore.MEMORY_FILE_SUFFIX}"
    ):
        return writer.JOURNAL_SCOPE_RECEIPT
    if (
        (mem_type or "").strip().lower() == journal.JOURNAL_TYPE
        or journal.is_journal_name(name)
    ):
        return writer.JOURNAL_SCOPE_RECEIPT
    return ""


async def _record_denied_journal(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    scope: str,
    file: str,
) -> None:
    """悄悄话里写日记被日记规则拒绝时也留一条审计（PLAN 3.13.3）。

    日记规则的拒绝发生在授权检查之前；授权为「只读/无」时原来的
    拒绝审计不能丢，否则悄悄话写入被拒就没有记录了。
    """
    if scope != memstore.SCOPE_WHISPER:
        return
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    sender_id, _ = plugin._sender_identity(event)
    store = plugin._whisper_scope(umo)
    try:
        await asyncio.to_thread(
            store.record_denied_write,
            file or writer.JOURNAL_TARGET,
            reason=writer.JOURNAL_SCOPE_RECEIPT,
            actor=plugin._event_actor(event),
            source=sender_id,
            audit=await plugin._audit_context(event),
        )
    except Exception:  # noqa: BLE001 - 审计失败不能改变拒绝本身
        logger.warning(LOG_PREFIX + "日记拒绝写入的审计失败", exc_info=True)


async def _whisper_write_refusal(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    scope: str,
    file: str,
) -> str:
    """写悄悄话被授权规则拒绝时返回回执；允许写入返回空串。

    只管 scope=whisper：小本本、留言板和写进小本本的日记不受悄悄话授权
    影响（PLAN 3.13.3 只要求拒绝写悄悄话）。管理员也不例外。拒绝也要进
    审计：只记哪个文件、谁、为什么，不碰正文，也不留历史或回收站。
    日记写到悄悄话在工具入口就按"只写小本本"拒绝（PLAN 3.13.5），
    不会走到这里。
    """
    if scope != memstore.SCOPE_WHISPER:
        return ""
    state = plugin._whisper_grant_state(event)
    if state in ("", whisper_state.STATE_ON):
        return ""
    label = whisper_state.STATE_LABELS.get(
        state, whisper_state.STATE_LABELS[whisper_state.STATE_NONE]
    )
    if state == whisper_state.STATE_READONLY:
        reason = (
            f"这段私聊的悄悄话是「{label}」：写入权限已经关掉，"
            "以前写下的内容还能读、会被召回。"
        )
    else:
        reason = f"这段私聊的悄悄话是「{label}」：还没有开过悄悄话层，不能写。"
    receipt = (
        reason
        + "如果这条内容可以公开，请改记小本本（scope=notebook）；"
        "如果不方便公开，就不要记，只在对话里说。"
    )
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    sender_id, _ = plugin._sender_identity(event)
    store = plugin._whisper_scope(umo)
    try:
        await asyncio.to_thread(
            store.record_denied_write,
            file,
            reason=reason,
            actor=plugin._event_actor(event),
            source=sender_id,
            audit=await plugin._audit_context(event),
        )
    except Exception:  # noqa: BLE001 - 审计失败不能改变拒绝本身
        logger.warning(LOG_PREFIX + "悄悄话拒绝写入的审计失败", exc_info=True)
    return receipt


async def _tool_files(store: memstore.ScopeStore) -> set[str]:
    """作用域里当前在册的文件名；写入层据此判断"新建"还是"已有"。"""
    return set(await asyncio.to_thread(store.list_files))


async def _tool_file_types(store: memstore.ScopeStore) -> dict[str, str]:
    """作用域里现有文件的类型（含已遗忘副本），agreement 规则按它判断对象。

    已遗忘的 agreement 不在在册 headers 里；如果只看在册文件，非管理员
    用一个不同 type 的同名 memory_write 就能把它顶进回收站，等于删了
    管理员的 agreement（PLAN 3.10.1 继承 3.9.1 第 5 条）。
    """
    headers = await asyncio.to_thread(store.headers)
    forgotten = await asyncio.to_thread(store.forgotten_headers)
    types = {header.file: header.type for header in forgotten}
    types.update({header.file: header.type for header in headers})
    return types


def _existing_name(files: set[str], name: str) -> str:
    """在册文件里与 name 同名的那个；大小写不敏感文件系统上防止换个大小写绕过校验。"""
    lowered = name.lower()
    for item in files:
        if item.lower() == lowered:
            return item
    return ""


def _refresh_after_tool_write(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    scope: str,
    files: list[str] | None = None,
    *,
    refresh_all: bool = False,
    created: bool = False,
) -> None:
    """聊天工具改了记忆后，只作废必须作废的开头块快照。

    留言板、小本本的约定、自我设定和日历要及时刷新。新建主档案时，
    只刷新当前有资格钉住该档案的私聊快照。
    """
    if scope == memstore.SCOPE_BOARD:
        plugin.invalidate_scope(scope)
        return
    if scope != memstore.SCOPE_NOTEBOOK:
        return
    names = files or []
    if refresh_all or any(
        self_profile.is_self_name(name) or journal.is_journal_name(name)
        for name in names
    ):
        plugin.invalidate_scope(scope)
        return
    if created:
        platform = plugin._notebook_platform(event)
        changed = set(names)
        for rt in plugin._sessions.values():
            if rt.index_pin_key:
                _, pin_platform, sender_id = rt.index_pin_key
                if pin_platform == platform and f"user-{sender_id}.md" in changed:
                    rt.clear_index()
    plugin._invalidate_pinned(scope, names)


def _seen_digest(rt: "RuntimeSession", scope: str, name: str) -> str:
    """取出这个文件被看过时的内容摘要；大小写不敏感文件系统上也对得上。"""
    ref = f"{scope}/{name}"
    digest = rt.seen.get(ref)
    if digest:
        return digest
    lowered = ref.lower()
    for key, value in rt.seen.items():
        if key.lower() == lowered:
            return value
    return ""


async def _rewrite_problem(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    store: memstore.ScopeStore,
    scope: str,
    name: str,
    files: set[str],
) -> str:
    """整篇重写已有文件前必须读过它的最新版本（PLAN 3.8.4）。

    按内容哈希判断：memory_read、开头块或召回块里真正带过全文都算
    "看过"；文件在看过之后被别处改过就不匹配，同样拒绝。replace 与
    append 是局部修改，不受这条限制。
    """
    existing = _existing_name(files, name)
    if not existing:
        return ""
    content = await store.read(existing)
    if content is None:
        return (
            f"{scope}/{existing} 存在但读不出来，无法确认你读过最新版本；"
            "请先用 memory_read 读取。"
        )
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    rt = await plugin._runtime(umo)
    if _seen_digest(rt, scope, existing) != history.content_sha1(content):
        return (
            f"整篇重写 {scope}/{existing} 前必须先读过它的最新版本："
            f"请先调用 memory_read（scope={scope}，file={existing}）确认当前内容；"
            "如果它在你读过之后被别处改过，也要先重读。"
        )
    return ""


async def _visible_files(
    plugin: "MemoryPodPlugin", event: AstrMessageEvent
) -> set[str]:
    """当前这条消息能看到的记忆文件：留言板、小本本与本对话悄悄话。"""
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    stores = [plugin._board_scope(), plugin._notebook_scope(event)]
    if umo:
        stores.append(plugin._whisper_scope(umo))
    names: set[str] = set()
    for store in stores:
        names.update(await asyncio.to_thread(store.list_files))
        names.update(store.forgotten_files())
    return names


async def _receipt_hints(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    file: str,
    content: str,
    scope: str = "",
) -> list[str]:
    """写入回执的提醒：悬空的 [[链接]]、过长的文件、self.md 的精简线。"""
    hints: list[str] = []
    doc = memstore.parse_memory(content)
    if scope == memstore.SCOPE_NOTEBOOK and self_profile.is_self_name(file):
        # PLAN 3.13.4：超过 2500 字照常写入，但回执要提醒她精简
        hint = self_profile.soft_limit_hint(doc.body)
        if hint:
            hints.append(hint)
    missing = insights.dangling_links(
        memstore.extract_links(doc.body), await _visible_files(plugin, event)
    )
    if missing:
        hints.append(
            "提醒：正文里的 "
            + "、".join(f"[[{name}]]" for name in missing)
            + " 在可见记忆里没有对应文件，需要时补上或改成已有文件名。"
        )
    reasons = insights.long_file_reasons(
        file,
        memstore.effective_type(file, doc.type),
        doc.body,
        len(content.encode("utf-8")),
    )
    if reasons:
        hints.append(
            f"提醒：{file} 已经很长（{'，'.join(reasons)}），"
            "建议按小节拆分或精简。"
        )
    return hints


def _failed_receipt(result: writer.ApplyResult) -> str:
    return "写入失败：" + ("；".join(result.skipped) or "未知原因")


async def memory_write(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    scope: str,
    file: str,
    type: str = "",
    description: str = "",
    content: str = "",
    expires: str = "",
) -> str:
    """新建记忆文件，或整篇重写已有文件。"""
    disabled = _tool_disabled(plugin)
    if disabled:
        return disabled
    store, scope, refused = plugin._tool_store(event, scope)
    if store is None:
        return refused
    raw_file = (file or "").strip()
    refused_journal = _journal_scope_refusal(scope, raw_file, type)
    if refused_journal:
        await _record_denied_journal(plugin, event, scope, raw_file)
        return refused_journal
    denied = await _whisper_write_refusal(plugin, event, scope, raw_file)
    if denied:
        return denied
    if raw_file.lower() == writer.JOURNAL_TARGET:
        return (
            "写日记请用 memory_edit（scope=notebook，"
            "file=journal，mode=append），具体写到哪一篇由插件决定。"
        )
    provided_type = (type or "").strip()
    name = writer.normalize_file(raw_file)
    files = await _tool_files(store)
    file_types = await _tool_file_types(store)
    existing = _existing_name(files, name)
    old_type = file_types.get(existing, "")
    problem = await _rewrite_problem(plugin, event, store, scope, name, files)
    if problem:
        return problem
    if scope == memstore.SCOPE_BOARD and not (expires or "").strip():
        # 整篇重写留言板告示没给 expires 时沿用原日期：一次普通重写
        # 不该把告示变成长期有效。要清掉到期日，在管理页把日期清空。
        if existing:
            previous = await store.read(existing)
            if previous is not None:
                kept, error = expiry.normalize(
                    memstore.parse_memory(previous).expires
                )
                # 旧文件里的坏日期不原样带回去（writer 会拒绝）：
                # 按没有到期日处理，这次重写顺带把它修掉
                expires = "" if error else kept
    sender_id, sender_name = plugin._sender_identity(event)
    op = {
        "op": writer.OP_WRITE,
        "scope": scope,
        "file": name,
        "type": type,
        "description": description,
        "content": content,
        # 只对留言板生效；writer 校验留言板的格式，其他作用域整条忽略
        "expires": expires,
    }
    if scope == memstore.SCOPE_BOARD:
        # 留言板告示必须带署名：机器人代发时由插件生成（PLAN 3.8.3）
        op["signature"] = writer.delegated_signature(
            sender_name, plugin._bot_name(event)
        )
    ops, skipped = writer.validate_operations(
        [op],
        files_by_scope={scope: files},
        sender=sender_id,
        admin=plugin._is_admin_event(event),
        file_types_by_scope={scope: file_types},
    )
    if not ops:
        return skipped[0] if skipped else "写入未通过校验。"
    result = await writer.apply_operations(
        {scope: store},
        ops,
        actor=plugin._event_actor(event),
        source=sender_id,
        origin_record=plugin._origin_for(event),
        audit=await plugin._audit_context(event),
    )
    if not result.ok:
        return _failed_receipt(result)
    actual = result.changes[0][1]
    written = result.written.get(f"{scope}/{actual}", "")
    new_type = memstore.effective_type(
        actual, memstore.parse_memory(written).type
    )
    new_file = not existing
    _refresh_after_tool_write(
        plugin,
        event,
        scope,
        [actual],
        refresh_all=(
            new_type == memstore.AGREEMENT_TYPE
            or old_type == memstore.AGREEMENT_TYPE
        ),
        created=new_file,
    )
    head = f"已写入 {scope}/{actual}（{'新建' if new_file else '整篇重写'}）"
    detail = result.messages[0] if result.messages else result.message
    lines = [head + "。" + detail]
    if scope == memstore.SCOPE_BOARD and provided_type:
        lines.append("留言板告示不用填 type，已忽略。")
    lines.extend(
        await _receipt_hints(
            plugin,
            event,
            actual,
            result.written.get(f"{scope}/{actual}", ""),
            scope,
        )
    )
    return "\n".join(lines)


async def memory_edit(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    scope: str,
    file: str,
    mode: str = "append",
    old_text: str = "",
    new_text: str = "",
    description: str = "",
) -> str:
    """局部修改已有记忆，replace 与 append/section 的校验在写入层。"""
    disabled = _tool_disabled(plugin)
    if disabled:
        return disabled
    store, scope, refused = plugin._tool_store(event, scope)
    if store is None:
        return refused
    raw_file = (file or "").strip()
    refused_journal = _journal_scope_refusal(scope, raw_file)
    if refused_journal:
        await _record_denied_journal(plugin, event, scope, raw_file)
        return refused_journal
    denied = await _whisper_write_refusal(plugin, event, scope, raw_file)
    if denied:
        return denied
    is_journal = raw_file.lower() == writer.JOURNAL_TARGET
    name = writer.JOURNAL_TARGET if is_journal else writer.normalize_file(raw_file)
    files = await _tool_files(store)
    file_types = await _tool_file_types(store)
    op = {
        "op": writer.OP_EDIT,
        "scope": scope,
        "file": name,
        "mode": mode,
        "old": old_text,
        "new": new_text,
        "description": description,
    }
    if is_journal:
        # 写入层按 content 收日记正文；模型给的参数是 new_text
        op["content"] = new_text
    sender_id, _ = plugin._sender_identity(event)
    ops, skipped = writer.validate_operations(
        [op],
        files_by_scope={scope: files},
        sender=sender_id,
        admin=plugin._is_admin_event(event),
        file_types_by_scope={scope: file_types},
    )
    if not ops:
        return skipped[0] if skipped else "修改未通过校验。"
    result = await writer.apply_operations(
        {scope: store},
        ops,
        actor=plugin._event_actor(event),
        source=sender_id,
        tz=plugin.expiry_timezone(),
        day_start_hour=plugin.journal_day_start_hour(),
        origin_record=plugin._origin_for(event),
        audit=await plugin._audit_context(event),
    )
    if not result.ok:
        return _failed_receipt(result)
    actual = result.changes[0][1]
    written = result.written.get(f"{scope}/{actual}", "")
    # 留言板改动马上刷新所有会话；小本本的 agreement 也要马上生效
    old_type = file_types.get(_existing_name(files, name), "")
    new_type = memstore.effective_type(
        actual, memstore.parse_memory(written).type
    )
    _refresh_after_tool_write(
        plugin,
        event,
        scope,
        [actual],
        refresh_all=(
            new_type == memstore.AGREEMENT_TYPE
            or old_type == memstore.AGREEMENT_TYPE
        ),
    )
    head = f"已写日记 {scope}/{actual}" if is_journal else f"已修改 {scope}/{actual}"
    detail = result.messages[0] if result.messages else result.message
    lines = [head + "。" + detail]
    lines.extend(
        await _receipt_hints(
            plugin,
            event,
            actual,
            result.written.get(f"{scope}/{actual}", ""),
            scope,
        )
    )
    return "\n".join(lines)


async def memory_delete(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    scope: str,
    file: str,
    reason: str = "",
) -> str:
    """删除记忆文件：移入回收站，原因记进审计。"""
    disabled = _tool_disabled(plugin)
    if disabled:
        return disabled
    store, scope, refused = plugin._tool_store(event, scope)
    if store is None:
        return refused
    raw_file = (file or "").strip()
    denied = await _whisper_write_refusal(plugin, event, scope, raw_file)
    if denied:
        return denied
    name = writer.normalize_file(raw_file)
    if scope == memstore.SCOPE_NOTEBOOK and self_profile.is_self_name(name):
        return (
            f"{self_profile.SELF_FILENAME} 是常驻开头块的固定文件，不能删除；"
            "要清空或改写请用 memory_write / memory_edit。"
        )
    files = await _tool_files(store)
    file_types = await _tool_file_types(store)
    sender_id, _ = plugin._sender_identity(event)
    ops, skipped = writer.validate_operations(
        [
            {
                "op": writer.OP_DELETE,
                "scope": scope,
                "file": name,
                "reason": reason,
            }
        ],
        files_by_scope={scope: files},
        sender=sender_id,
        admin=plugin._is_admin_event(event),
        file_types_by_scope={scope: file_types},
    )
    if not ops:
        return skipped[0] if skipped else "删除未通过校验。"
    result = await writer.apply_operations(
        {scope: store},
        ops,
        actor=plugin._event_actor(event),
        source=sender_id,
        audit=await plugin._audit_context(event),
    )
    if not result.ok:
        return _failed_receipt(result)
    actual = result.changes[0][1]
    # 删除没有最新全文可附：钉在开头块里的档案要作废，不能继续注入；
    # 删掉一条 agreement 同样要让所有会话马上不再看到它
    existing = _existing_name(files, actual)
    old_type = file_types.get(existing, "").lower()
    _refresh_after_tool_write(
        plugin,
        event,
        scope,
        [actual],
        refresh_all=old_type
        in (memstore.AGREEMENT_TYPE, journal.JOURNAL_TYPE),
    )
    lines = [
        f"已删除 {scope}/{actual}，已移入回收站，可恢复；"
        "对应索引行已同步移除。"
    ]
    reason = " ".join((reason or "").split())
    if reason:
        lines.append(f"原因：{reason}")
    return "\n".join(lines)


async def memory_now(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    mood: str = "",
    status: str = "",
    expires: str = "",
    remove: int = 0,
) -> str:
    """更新心情与近况，所有私聊共用，只在私聊生效。"""
    disabled = _tool_disabled(plugin)
    if disabled:
        return disabled
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    platform, kind, _target = registry.parse_umo(umo)
    if kind != registry.KIND_PRIVATE:
        return "心情和近况只在私聊里记录；群聊里不显示，也不能写。"
    platform = plugin._event_actor(event) or platform or plugin._platform_of(umo)
    if not platform:
        return "拿不到当前机器人的平台 ID，这次没有记录。"
    try:
        index = int(remove or 0)
    except (TypeError, ValueError):
        return "remove 必须是近况的序号（整数）；0 表示不删。"
    mood_text = prompts.neutralize_forgery(" ".join((mood or "").split()))
    status_text = prompts.neutralize_forgery(
        " ".join((status or "").split())
    )
    problem = now_state.text_problem(mood_text) if mood_text else ""
    if problem:
        return f"心情没有写入：{problem}"
    problem = now_state.text_problem(status_text) if status_text else ""
    if problem:
        return f"近况没有写入：{problem}"
    moment = time.time()
    expires_at = 0.0
    if status_text and (expires or "").strip():
        expires_at, error = now_state.parse_expires(
            expires, moment, plugin.expiry_timezone()
        )
        if error:
            return f"近况没有写入：{error}"
    name = ""
    try:
        name = str(event.get_sender_name() or "").strip()
    except Exception:  # noqa: BLE001 - 昵称只是显示用，取不到也能记
        name = ""
    where = now_state.where_label(name)
    changes: list[str] = []
    if index:
        rt = await plugin._runtime(umo)
        removed, message = plugin._now.remove_status(
            platform, index, moment, rt.now_statuses
        )
        if not removed:
            return message
        changes.append(message)
    if mood_text:
        plugin._now.set_mood(platform, mood_text, moment, where)
        changes.append("心情已更新。")
    if status_text:
        dropped = plugin._now.add_status(
            platform, status_text, moment, where, expires_at
        )
        changes.append("近况已记下。")
        if dropped is not None:
            changes.append(
                f"近况已满 {now_state.MAX_STATUSES} 条，挤掉了最旧的一条。"
            )
    if not changes:
        return "没有要更新的内容。"
    return "".join(changes)
