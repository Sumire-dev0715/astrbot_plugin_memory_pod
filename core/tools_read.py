"""聊天侧读取工具：memory_read、memory_search 的校验与实现。

main.py 只保留 ``@filter.llm_tool`` 注册入口与参数 docstring（AstrBot 用它
生成工具 schema）；本模块负责读取与搜索的全部逻辑：

- 作用域解析之后：文件名归一化、self.md 的实际文件名、已遗忘副本的
  恢复或只读返回、读取时记「看过」的版本摘要；
- 搜索结果的作用域遍历、参数校验、在册与遗忘的排序、过期标注、来源
  标注与段落格式化。

这里不依赖 AstrBot 装饰器；函数第一个参数是插件实例，用它取作用域
存储、运行时快照与会话身份。工具方法的 docstring 与签名留在 main.py，
对外 schema 不变。
"""

from __future__ import annotations

import asyncio
import time
from datetime import date
from typing import TYPE_CHECKING

from astrbot.api import logger

from . import (
    LOG_PREFIX,
    expiry,
    history,
    insights,
    memstore,
    origin,
    recall,
    self_profile,
    whisper_state,
    writer,
)

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

    from ..main import MemoryPodPlugin


async def memory_read(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    scope: str,
    file: str = "MEMORY.md",
) -> str:
    """读取记忆文件的完整内容，已遗忘的按权限恢复或只读返回。"""
    if not plugin._bool("enable_memory", True):
        return "记忆功能已在插件配置中停用。"
    store, scope, refused = plugin._tool_store(event, scope)
    if store is None:
        return refused
    file = writer.normalize_file(file)
    if scope == memstore.SCOPE_NOTEBOOK and self_profile.is_self_name(file):
        # 导入/恢复可能留下 SELF.md；按固定文件名来读时也要找到它
        actual = plugin._self_file_name(store)
        if actual:
            file = actual
    content = await store.read(file)
    restored = False
    forgotten_read = False
    if content is None and plugin._forgetting_on() and store.has_forgotten(file):
        if _can_restore(plugin, event, scope, file):
            # 模型主动读一条已遗忘的记忆：读取即恢复在册
            report = await store.restore(
                file,
                actor=plugin._event_actor(event),
                audit=await plugin._audit_context(event),
            )
            if report.ok:
                content = await store.read(file)
                restored = True
                if scope == memstore.SCOPE_BOARD:
                    # 留言板恢复也是留言板改动：所有会话的开头块下一轮
                    # 就要把这条告示送出去（PLAN 3.9.2 第 5 条）
                    plugin.invalidate_scope(memstore.SCOPE_BOARD)
                logger.info(
                    LOG_PREFIX + f"{scope} 记忆 {file} 已从遗忘中恢复（模型读取）"
                )
        else:
            # 别人的档案或留言板：只读遗忘副本，不替管理员恢复在册
            content = await store.read_forgotten(file)
            forgotten_read = content is not None
    if content is None:
        existing = store.list_files()
        listing = "、".join(existing) if existing else "（该作用域还没有记忆文件）"
        return f"文件 {file} 不存在。该作用域现有文件：{listing}"
    if not restored:
        # 恢复时已经记过一次使用
        await asyncio.to_thread(store.note_used, [file])
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    # "看过"记的是磁盘上的原文摘要，不能把来源标注算进去
    raw_digest = history.content_sha1(content)
    # 来源原始字段不交给模型（PLAN 3.9.1 第 4 条）；小本本里的条目
    # 出现在别的对话里时，换成"（小明在群聊里说的，3 天前）"这样的标注。
    doc = memstore.parse_memory(content)
    origin_note = ""
    if scope == memstore.SCOPE_NOTEBOOK:
        origin_note = origin.note(
            f"{scope}/{file}", doc.origin, origin.session_hash(umo)
        )
    content = origin.annotate(
        origin.strip_from_frontmatter(content), origin_note
    )
    # 用归一化后的实际文件名记录已读版本，供整篇重写校验。
    rt = await plugin._runtime(umo)
    rt.seen[f"{scope}/{file}"] = raw_digest
    # 时效按 frontmatter 的 updated 戳算；老文件没有戳才退回 mtime
    written = memstore.parse_stamp(doc.updated) or store.mtime(file)
    notes = []
    if forgotten_read:
        notes.append(
            "（这条记忆当前处于已遗忘状态；只有本人、管理员或留言板管理员"
            "能让它恢复在册，现在只返回内容）"
        )
    if restored:
        notes.append("（这条记忆此前因长期未用已被遗忘，刚刚已恢复在册）")
    if scope == memstore.SCOPE_BOARD and plugin.notice_expired(doc.expires):
        # 过期的告示仍可读：文件保留，管理页可续期或删除（PLAN 3.9.2）
        notes.append(
            "（这条告示已过期，不再放进开头块；可以在管理页改到期日续期，"
            "或删除）"
        )
    note = recall.freshness_note(written) if written else ""
    if note:
        notes.append(note)
    if notes:
        return "\n".join(notes) + f"\n\n{content}"
    return content


def _can_restore(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    scope: str,
    file: str,
) -> bool:
    """读取已遗忘文件时能否顺手恢复在册。

    留言板是管理员的内容；人物档案只有本人或管理员能动；其他记忆
    读取即恢复。规则与写入层一致（PLAN 3.8.3 第 2、3 条）。悄悄话
    恢复会改动这段悄悄话的内容，状态不是「开」时只读遗忘副本、不恢复
    （3.13.3：只读不能新建、修改、删除；群聊悄悄话不受限制）。
    """
    if scope == memstore.SCOPE_WHISPER and plugin._whisper_grant_state(
        event
    ) not in ("", whisper_state.STATE_ON):
        return False
    admin = plugin._is_admin_event(event)
    if scope == memstore.SCOPE_BOARD:
        return admin
    subject = writer.person_id(file)
    if subject:
        sender_id, _ = plugin._sender_identity(event)
        return admin or (bool(sender_id) and sender_id == subject)
    return True


async def memory_search(
    plugin: "MemoryPodPlugin",
    event: AstrMessageEvent,
    query: str,
    scope: str = "all",
    mode: str = "all",
    file: str = "",
    start_date: str = "",
    end_date: str = "",
) -> str:
    """搜索记忆的标题、元数据或正文，返回命中段落及相邻段落。"""
    if not plugin._bool("enable_memory", True):
        return "记忆功能已在插件配置中停用。"
    query = (query or "").strip()
    if not query:
        return "query 不能为空。"
    mode = (mode or insights.SEARCH_ALL).strip().lower()
    if mode not in insights.SEARCH_MODES:
        return "mode 只能是 all 或 any。"
    scope = (scope or "all").strip().lower()
    if scope != "all" and scope not in memstore.SCOPES:
        return "scope 参数必须是 board、notebook、whisper 或 all。"
    if (file or "").strip():
        file = writer.normalize_file(file)
        if not memstore.ScopeStore.is_valid_name(file):
            return "file 必须是精确文件名。" + memstore.ScopeStore.path_rules() + "。"
    else:
        file = ""
    dates: dict[str, date] = {}
    for param, value in (("start_date", start_date), ("end_date", end_date)):
        value = (value or "").strip()
        if not value:
            continue
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                dates[param] = parsed
                continue
        except ValueError:
            pass
        return f"{param} 必须是有效的 YYYY-MM-DD 日期。"
    start, end = dates.get("start_date"), dates.get("end_date")
    if start is not None and end is not None and start > end:
        return "start_date 不能晚于 end_date。"

    hits: list[tuple[bool, str, insights.SearchHit]] = []
    include_forgotten = plugin._forgetting_on()
    for target in memstore.SCOPES if scope == "all" else (scope,):
        store, label, refused = plugin._tool_store(event, target)
        if store is None:
            if scope != "all":
                return refused
            continue
        active = await store.search_hits(
            query, mode, file=file, start_date=start, end_date=end,
            include_paragraphs=True,
        )
        hits.extend((False, label, hit) for hit in active)
        if include_forgotten:
            forgotten = await store.search_forgotten_hits(
                query, mode, file=file, start_date=start, end_date=end,
                include_paragraphs=True,
            )
            hits.extend((True, label, hit) for hit in forgotten)
    if not hits:
        # 不回显 query：它可能包含群名或群号，结果文本不能再把它们带回来
        return "没有找到匹配的记忆。"
    # 在册先于遗忘，各组按同一规则排序，并共用一个上限。
    hits.sort(key=lambda item: (item[0], insights.search_key(item[2])))
    shown = hits[:memstore.MAX_SEARCH_RESULTS]
    now = time.time()
    tz = plugin.expiry_timezone()
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    current_session = origin.session_hash(umo)

    def expired(label: str, hit: insights.SearchHit) -> bool:
        # 只有留言板有到期日；过期的告示仍能搜到，结果里标注（PLAN 3.9.2）
        return label == memstore.SCOPE_BOARD and expiry.is_expired(
            hit.expires, now, tz
        )

    lines = [
        _format_search_hit(
            label, hit, expired(label, hit), current_session, now,
            forgotten=is_forgotten,
        )
        for is_forgotten, label, hit in shown
    ]
    hidden = len(hits) - len(shown)
    text = "搜索结果（用 memory_read 读取完整内容）：\n" + "\n\n".join(lines)
    if hidden:
        text += (
            f"\n（另有 {hidden} 条结果未显示；"
            "可缩小作用域或日期范围、指定文件名或调整搜索词）"
        )
    if shown[-1][0]:
        text += "\n搜索不会恢复已遗忘的记忆；有恢复权限时用 memory_read 读取可恢复。"
    return text


def _hit_origin_note(
    label: str,
    hit: insights.SearchHit,
    current_session: str,
    now: float | None = None,
) -> str:
    """搜索结果的来源标注；只有小本本可能来自别的对话（PLAN 3.9.1）。"""
    if label != memstore.SCOPE_NOTEBOOK or not hit.origin:
        return ""
    return origin.note(f"{label}/{hit.file}", hit.origin, current_session, now)


def _format_search_hit(
    label: str,
    hit: insights.SearchHit,
    expired: bool = False,
    current_session: str = "",
    now: float | None = None,
    *,
    forgotten: bool = False,
) -> str:
    """在册与已遗忘的结果共用原文段落与详情格式。"""
    updated = hit.updated_date
    updated_label = updated.isoformat() if updated is not None else "未知"
    mark = "，已过期" if expired else ""
    scope_label = f"{label}·已遗忘" if forgotten else label
    head = (
        f"[{scope_label}] {hit.file}"
        f"（{hit.mem_type or '未分类'}，更新 {updated_label}{mark}）"
    )
    note = _hit_origin_note(label, hit, current_session, now)
    if note:
        head += f"  {note}"
    parts = [head]
    if hit.non_body_matches:
        parts.append(
            "（部分词仅匹配标题或元数据）" if hit.paragraphs else "（仅匹配标题或元数据）"
        )
    if hit.paragraphs:
        parts.append("正文命中及相邻段落（原文）：\n" + "\n\n".join(hit.paragraphs))
    if hit.omitted_paragraphs:
        parts.append(f"（另有 {hit.omitted_paragraphs} 个命中段落未显示）")
    return "\n".join(parts)
