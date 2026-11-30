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
