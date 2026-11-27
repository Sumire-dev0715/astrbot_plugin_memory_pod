"""注入块里的记忆正文：去掉 frontmatter、瘦身、标题与档案区渲染。

开头块（留言板全文、小本本索引、悄悄话索引、私聊人物档案）和每轮召回块
共用同一套呈现方式：

- 记忆文件只在磁盘上带 frontmatter；注入给模型的只有正文，标题行写作
  ``### 作用域/文件名（类型｜几天前写入）``，description 作为标题下的第一行。
- 正文超过单文件上限时保留开头约六成与结尾约四成，中间用一行说明省略了
  多少字——新内容通常补在末尾，只取前 N 字会把最新的事实切掉。
- 来源标注只写"群聊/私聊"与显示名，不写群名或群号；来源全部在当前
  对话里的条目不标注（PLAN 3.9.1）。
- 留言板告示带署名；全部告示从新到旧注入全文，合计不超过 2000 字，超出
  的只列标题（PLAN 3.8.3）。

这里只做纯渲染，不读盘、不依赖 AstrBot 事件；main.py 的开头块与
core.recall 的召回块都调用同一套函数，保证两处呈现一致。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from . import memstore, origin, prompts, whisper_state

# 单条记忆注入的字符上限与整块上限：注入是辅助通道，不能挤占对话本身
FILE_CHARS = 3000
TOTAL_CHARS = 9000
DAY_SECONDS = 86400
# 开头块里各段的标题（标题下才是内容）
SELF_HEADING = "# 我自己"
PROFILE_HEADING = "# 私聊人物档案"
BOARD_HEADING = "# 留言板"
NOTEBOOK_HEADING = "# 小本本索引"
WHISPER_HEADING = "# 这段对话的悄悄话索引"
# 今天与昨天的日记文件名（PLAN 3.13.5）：方便跨零点时她去读昨天的
JOURNAL_HEADING = "# 日记文件"
JOURNAL_TODAY_PREFIX = "今天："
JOURNAL_YESTERDAY_PREFIX = "昨天："
JOURNAL_SEP = "、"
# 私聊开头块里写明当前会话的悄悄话状态（PLAN 3.13.3）：让她写之前就知道
WHISPER_STATE_HEADING = "# 这段对话的悄悄话"
WHISPER_STATE_TEXTS = {
    whisper_state.STATE_ON: "状态：开。可以读写这段私聊的悄悄话。",
    whisper_state.STATE_READONLY: (
        "状态：只读。以前写下的悄悄话可以读、会被召回；不能新建、修改或删除。"
    ),
    whisper_state.STATE_NONE: (
        "状态：无。这段私聊没有悄悄话层；私密内容不写进长期记忆，"
        "只留在这段对话里。"
    ),
}
# 留言板全文的总字数上限；超出的告示只列标题
BOARD_LIMIT_CHARS = 2000

_INDEX_LINK_RE = re.compile(r"\]\(([^()\s]+\.md)\)")
_INDEX_PLAIN_RE = re.compile(r"^\s*-\s+([^\s—]+\.md)(?:\s+—|\s*$)")


def age_days(mtime: float, now: float | None = None) -> int:
    now = time.time() if now is None else now
    return max(0, int((now - mtime) // DAY_SECONDS))


def age_label(mtime: float, now: float | None = None) -> str:
    days = age_days(mtime, now)
    if days == 0:
        return "今天"
    if days == 1:
        return "昨天"
    return f"{days} 天前"


def clean_description(text: str) -> str:
    """注入用的 description：折叠空白、限长，避免一条钩子撑大整个块。

    与索引行的钩子一致；方括号改成全角，防止模型把描述里的括号误当结构。
    """
    description = " ".join((text or "").split())
    description = description.replace("[", "［").replace("]", "］")
    if len(description) > memstore.MAX_HOOK_CHARS:
        description = description[: memstore.MAX_HOOK_CHARS] + "…"
    return description


@dataclass(frozen=True)
class MemoryView:
    """一条准备好注入的记忆：已去掉 frontmatter，正文可能已头尾瘦身。"""

    ref: str
    mem_type: str
    description: str
    body: str
    # 正文超过单条上限，body 已按开头六成、结尾四成保留
    truncated: bool
    # 中间省略的字数；未截断为 0
    omitted: int
    written: float
    # 标题与 description 之后的附注（如"人物档案已更新，以这里为准"）
    note: str = ""
    # 来源标注，如"（小明在群聊里说的，3 天前）"（PLAN 3.9.1 第 4 条）
    origin_note: str = ""


def trim_body(body: str, limit: int = FILE_CHARS) -> tuple[str, bool, int]:
    """正文瘦身：超过 limit 时保留开头约六成与结尾约四成。

    返回 (瘦身后的正文, 是否截断, 省略字数)。新内容通常补在末尾，只留
    开头会把最新写入的事实切掉，所以两头都留。
    """
    body = (body or "").strip()
    if limit <= 0 or len(body) <= limit:
        return body, False, 0
    head = int(limit * 0.6)
    tail = limit - head
    omitted = len(body) - limit
    marker = f"\n…（中间省略 {omitted} 字，完整内容用 memory_read 读取）\n"
    return f"{body[:head]}{marker}{body[-tail:]}", True, omitted


def prepare_view(
    ref: str,
    content: str,
    written: float,
    *,
    note: str = "",
    limit: int = FILE_CHARS,
    current_session: str = "",
    now: float | None = None,
) -> MemoryView:
    """把磁盘上的记忆文件变成注入视图：去 frontmatter、瘦身、取钩子与来源。

    current_session 是当前对话的会话键短哈希：来源不是这段对话时，
    视图带上来源标注；来源为空或全部在这段对话里时不标注。
    """
    doc = memstore.parse_memory(content or "")
    # 没有 description 就不写这一行：从正文首行硬猜会和下面的正文重复，
    # 没有 frontmatter 的文件尤其明显。
    description = clean_description(doc.description)
    body, truncated, omitted = trim_body(doc.body, limit)
    filename = ref.rsplit("/", 1)[-1]
    return MemoryView(
        ref=ref,
        mem_type=memstore.effective_type(filename, doc.type),
        description=description,
        body=body,
        truncated=truncated,
        omitted=omitted,
        written=written,
        note=note,
        origin_note=origin.note(ref, doc.origin, current_session, now),
    )


def render_title(view: MemoryView, now: float | None = None) -> str:
    """条目标题：``### 引用（类型｜几天前写入）``。"""
    parts = [view.mem_type or "未标注"]
    parts.append(f"{age_label(view.written, now)}写入")
    return f"### {view.ref}（{'｜'.join(parts)}）"


def render_view(view: MemoryView, now: float | None = None) -> str:
    """渲染一条注入记忆：标题、来源、description、附注、瘦身后的正文。"""
    parts = [render_title(view, now)]
    if view.origin_note:
        parts.append(view.origin_note)
    if view.description:
        parts.append(view.description)
    if view.note:
        parts.append(view.note)
    if view.body:
        parts.append(view.body)
    return "\n".join(parts)


def render_profiles(views: list[MemoryView], now: float | None = None) -> str:
    """开头块里的人物档案区；没有档案返回空串。"""
    if not views:
        return ""
    return "\n\n".join([PROFILE_HEADING, *[render_view(view, now) for view in views]])


@dataclass(frozen=True)
class BoardNotice:
    """留言板的一条告示；全文注入时带署名。

    digest 是这条告示在磁盘上的完整内容摘要（含 frontmatter）。开头块把
    全文发给模型后，main.py 用它记"模型看过这一版"；整篇重写前据此判断
    文件是否在看过之后被别处改过（PLAN 3.8.4）。
    """

    file: str
    title: str
    body: str
    signature: str = ""
    written: float = 0.0
    digest: str = ""


def _split_board_notices(
    notices: list[BoardNotice],
    limit: int,
) -> tuple[list[tuple[BoardNotice, str]], list[BoardNotice]]:
    """把告示分成（能全文注入的, 只列标题的）；顺序从新到旧。

    全文段一旦放不下，它和更旧的告示全部只列标题，不再让后面的短告示
    插队——否则注入顺序会和新旧顺序不一致。
    """
    ordered = sorted(
        notices, key=lambda item: (item.written, item.file), reverse=True
    )
    full: list[tuple[BoardNotice, str]] = []
    overflow: list[BoardNotice] = []
    # 标题行与块之间的空行也算进上限
    used = len(BOARD_HEADING) + 2
    overflow_started = False
    for notice in ordered:
        if overflow_started:
            overflow.append(notice)
            continue
        title = notice.title or notice.file[: -len(memstore.MEMORY_FILE_SUFFIX)]
        title_line = f"标题：{title}"
        signature_line = f"署名：{notice.signature}" if notice.signature else ""
        body = (notice.body or "").strip()
        rendered = "\n".join(
            part
            for part in (f"### {notice.file}", title_line, signature_line, body)
            if part
        )
        separator = 2 if full else 0
        if used + separator + len(rendered) > limit:
            overflow_started = True
            overflow.append(notice)
            continue
        used += separator + len(rendered)
        full.append((notice, rendered))
    return full, overflow


def board_full_notices(
    notices: list[BoardNotice], limit: int = BOARD_LIMIT_CHARS
) -> list[BoardNotice]:
    """开头块里真正带全文的告示（PLAN 3.8.4 的"看过的全文"）。"""
    full, _ = _split_board_notices(notices, limit)
    return [notice for notice, _ in full]


def render_board_notices(
    notices: list[BoardNotice],
    now: float | None = None,
    limit: int = BOARD_LIMIT_CHARS,
) -> str:
    """渲染留言板：从新到旧全文注入，合计不超过 limit 字，超出的只列标题。

    "全文"包含标题、署名与正文；一旦下一条会超出上限，它和更旧的告示都
    只列标题，并提示用 memory_read 读全文。
    """
    if not notices:
        return ""
    full, overflow = _split_board_notices(notices, limit)
    lines = [BOARD_HEADING]
    if full:
        lines.append("\n\n".join(rendered for _, rendered in full))
    if overflow:
        if full:
            lines.append("其余告示只列标题，需要时用 memory_read 读取：")
        else:
            lines.append("告示只列标题，需要时用 memory_read 读取：")
        for notice in overflow:
            title = notice.title or notice.file[: -len(memstore.MEMORY_FILE_SUFFIX)]
            lines.append(f"- {notice.file} — {title}")
    return "\n\n".join(lines)


def whisper_status_text(state: str) -> str:
    """私聊开头块里的悄悄话状态段；群聊或不认识的状态返回空串。

    状态是「开 / 只读 / 无」之一，模型据此决定能不能把内容写进悄悄话。
    """
    text = WHISPER_STATE_TEXTS.get(str(state or "").strip().lower(), "")
    if not text:
        return ""
    return f"{WHISPER_STATE_HEADING}\n{text}"


def self_profile_text(content: str | None, limit: int = FILE_CHARS) -> str:
    """self.md 在开头块里的正文：去掉 frontmatter，超过单条上限时头尾瘦身。

    上限按 3000 字由写入层强制；这里只是渲染，旧文件超长时仍然头尾保留，
    不会把开头块撑爆。文件不存在或正文为空返回空串。正文可以由模型自己
    改写，注入前要和别的记忆正文一样把伪造的插件块标签改成全角，免得
    ``</memory_pod_index>`` 提前闭合数据块、把后面的文字放到块外。
    """
    if not content:
        return ""
    doc = memstore.parse_memory(content)
    body, _truncated, _omitted = trim_body(doc.body, limit)
    return prompts.neutralize_plugin_tags(body)


def journal_files_text(today: list[str], yesterday: list[str]) -> str:
    """开头块里的日记文件清单：今天、昨天各一行，只列文件名不读正文。

    调用方传进来的条目带作用域前缀（如 ``小本本/journal-<日期>.md``），
    同一天有多篇（按时段分篇）时按顺序用顿号排开。两天都没有日记时返回
    空串，开头块不出现空的日记段。
    """
    lines: list[str] = []
    if today:
        lines.append(JOURNAL_TODAY_PREFIX + JOURNAL_SEP.join(today))
    if yesterday:
        lines.append(JOURNAL_YESTERDAY_PREFIX + JOURNAL_SEP.join(yesterday))
    return "\n".join(lines)


def build_opening_block(
    board: str,
    notebook_index: str,
    whisper_index: str,
    profiles: list[MemoryView] | None = None,
    now: float | None = None,
    whisper_status: str = "",
    self_profile: str = "",
    journal_files: str = "",
) -> str | None:
    """拼开头块：自我设定、悄悄话状态、日记文件、留言板、索引、人物档案。

    所有部分都是空时返回 None（不注入空块）。self_profile 是 self.md 的
    正文，常驻私聊会话的开头块（PLAN 3.13.4）；群聊保持现状，不注入。
    whisper_status 与 journal_files 都只由私聊传入，群聊留空；journal_files
    是今天与昨天的日记文件清单（PLAN 3.13.5，这一轮范围只有私聊）。
    留言板由 render_board_notices 渲染好传进来，本函数只负责分段与包裹
    数据标记。
    """
    sections: list[str] = []
    if self_profile.strip():
        sections.append(f"{SELF_HEADING}\n{self_profile.strip()}")
    if whisper_status.strip():
        sections.append(whisper_status.strip())
    if journal_files.strip():
        sections.append(f"{JOURNAL_HEADING}\n{journal_files.strip()}")
    if board.strip():
        sections.append(board.strip())
    if notebook_index.strip():
        sections.append(f"{NOTEBOOK_HEADING}\n{notebook_index.strip()}")
    if whisper_index.strip():
        sections.append(f"{WHISPER_HEADING}\n{whisper_index.strip()}")
    profile_text = render_profiles(profiles or [], now)
    if profile_text:
        sections.append(profile_text)
    if not sections:
        return None
    body = "\n\n".join(sections)
    return (
        f"{prompts.INDEX_BLOCK_OPEN}\n"
        f"{prompts.DATA_NOTICE}\n\n"
        f"{body}\n"
        f"{prompts.INDEX_BLOCK_CLOSE}"
    )


def annotate_index(
    index_text: str,
    scope: str,
    headers: list[memstore.MemoryHeader],
    current_session: str = "",
    now: float | None = None,
) -> str:
    """给开头块里的索引行补来源标注（PLAN 3.9.1 第 4 条）。

    索引是"小本本里的条目"在开头块出现的形式；来自别的对话的条目要注明
    来源，格式与召回块、memory_read 一致，只写"群聊/私聊"，不写群名。
    相对时间按快照生成时算，快照逐轮复用，所以文本不会逐轮变化。
    日记是流水账，不标注。
    """
    if not index_text:
        return index_text
    by_file = {header.file: header for header in headers}
    lines = []
    for line in index_text.splitlines():
        match = _INDEX_LINK_RE.search(line)
        if match is None:
            match = _INDEX_PLAIN_RE.match(line)
        if match is not None:
            name = match.group(1)
            header = by_file.get(name)
            if header is not None and header.origin and header.type != "journal":
                note = origin.note(
                    f"{scope}/{name}", header.origin, current_session, now
                )
                if note:
                    line = f"{line}  {note}"
        lines.append(line)
    return "\n".join(lines)


def indexed_names(*index_texts: str) -> set[str]:
    """从已注入的索引文本里收集文件名（不区分作用域）。

    兼容现有 ``- [名称](文件.md) — 钩子`` 与 3.6 第 4 条之后的
    ``- 文件.md — 钩子`` 两种行格式；找不到行的文件就算"不在注入索引里"。
    """
    names: set[str] = set()
    for text in index_texts:
        for line in (text or "").splitlines():
            match = _INDEX_LINK_RE.search(line)
            if match is None:
                match = _INDEX_PLAIN_RE.match(line)
            if match is not None:
                names.add(match.group(1))
    return names
