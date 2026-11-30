"""文件式记忆库。

一个文件一条事实（Markdown + frontmatter），每个作用域一个 MEMORY.md
索引，索引一条记忆占一行、只放指针永不放正文。

三层作用域（PLAN 3.8.3）：
    board/              —— 留言板：所有机器人的所有会话都能读，管理员写
    notebook/<平台ID>/  —— 小本本：这台机器人的所有群聊和私聊
    whisper/<会话>/     —— 悄悄话：只有这段对话（私聊的这个人 / 这个群）

索引自动注入通道有 200 行 / 25KB 上限。超过时不再从底部截断：先整块丢
日记，再按最近一次用到的时间从旧到新丢非日记条目（没有使用统计的按
updated 算），agreement 类最后丢；剩下的行保持原顺序，末尾注明还有多少条
未加载、可用搜索工具找到——否则模型根本不知道自己有记忆没看到。注入时
行格式渲染成 ``- 文件.md — 描述``，MEMORY.md 本身仍是
``- [名称](文件.md) — 描述``（见 core/index_view.py）。

索引由插件自动维护，不开放直接写入：每次写入记忆文件时，从 frontmatter
的 description 提取钩子、同步增改对应索引行；删除文件时同步移除索引行。
模型改索引行的唯一途径是改文件本身——单一事实来源，杜绝往索引里写正文、
漏登记、格式跑偏这一整类错误。索引接近注入上限时在写入回执里提醒合并
记忆文件。工具读文件读到的始终是完整文件（截断只发生在注入通道）。

日记（journal）是她这一天的经历和感受，不是稳定事实，不占单独的索引
行：非日记行保持原顺序，日记在索引末尾折叠成"最近两篇 + 一行汇总"的块，
判定、日界与折叠规则见 core/journal.py。

留言板每条告示带署名（写在 frontmatter 的 metadata.signature），开头块
按从新到旧注入全文；告示还可以带可选的到期日（metadata.expires，
YYYY-MM-DD），到期后不再进开头块（PLAN 3.9.2）。

使用统计与遗忘：每个作用域目录下有一份 .usage.json，记每个文件最近一次
被召回或读取的时间与次数。开启遗忘后，长期没用到的文件移进 forgotten/
子目录——不进索引、不参与召回、工具看不见，但文件还在；那个人再出现、
或模型主动读它时自动恢复，管理页也能恢复或彻底删除。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, tzinfo
from pathlib import Path
from stat import S_ISREG
from typing import TextIO

from . import expiry, history, index_view, insights, journal, self_profile
from . import origin as origin_mod

INDEX_FILENAME = "MEMORY.md"
INDEX_MAX_LINES = 200
INDEX_MAX_BYTES = 25 * 1024
INDEX_WARN_RATIO = 0.8

MEMORY_FILE_SUFFIX = ".md"
MAX_FILE_BYTES = 64 * 1024
MAX_SEARCH_RESULTS = 8
MAX_HOOK_CHARS = 100

# 召回打分只看文件开头这么多字符，避免个别大文件拖慢每轮的扫描
HEADER_TEXT_CHARS = 8 * 1024
# 记忆类型（PLAN 3.10.1）：只有插件需要区别对待的内容才单独成一类。
# 文件里出现不认识的类型（旧版本写的类型名、手改错的类型）按 note 处理。
PERSON_TYPE = "person"
AGREEMENT_TYPE = "agreement"
NOTE_TYPE = "note"
MEMORY_TYPES = (PERSON_TYPE, AGREEMENT_TYPE, NOTE_TYPE, journal.JOURNAL_TYPE)

# 三层作用域（工具参数、目录名、管理页都用这套键）
SCOPE_BOARD = "board"
SCOPE_NOTEBOOK = "notebook"
SCOPE_WHISPER = "whisper"
SCOPES = (SCOPE_BOARD, SCOPE_NOTEBOOK, SCOPE_WHISPER)
SCOPE_LABELS = {
    SCOPE_BOARD: "留言板",
    SCOPE_NOTEBOOK: "小本本",
    SCOPE_WHISPER: "悄悄话",
}
# 留言板告示的署名长度上限（"<请求人>（由 <机器人> 代发）"也够用）
MAX_SIGNATURE_CHARS = 100
# 被拒绝的写入在审计里的动作名（PLAN 3.13.3：悄悄话授权不足的拒绝也要留档）
AUDIT_DENIED = "deny"


# 插件自动维护的三个戳（写在 frontmatter 的 metadata 下）：
#   created  首次写入时间；改写、整理都不会把老记忆变"新"
#   updated  最近一次修改时间；时效提醒按它算，不再依赖会被整理刷新的 mtime
#   source   说出这条信息的人的数字 ID；与文件所记的人不同即为旁人转述
STAMP_KEYS = ("created", "updated", "source")
STAMP_FORMAT = "%Y-%m-%d %H:%M"
# source 最多保留最近几个 ID，避免被反复改写的文件越积越长
MAX_SOURCES = 5

# 使用统计旁存文件（不是记忆，不进索引）与已遗忘文件的子目录
USAGE_FILENAME = ".usage.json"
# 改名谱系：新名字 -> 旧名字列表。只给「彻底删除（含历史）」找
# .trash-scopes 归档里的旧名副本用；不是记忆文件，不进索引与召回。
RENAMES_FILENAME = ".renames.json"
FORGOTTEN_DIRNAME = "forgotten"
# 约定类是行为约束，长期不被提起不代表失效，不参与遗忘
FORGET_EXEMPT_TYPES = (AGREEMENT_TYPE,)

_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
# 已经是 safe_key 输出形态的目录名（WebUI 按目录名定位会话时校验用）
_SCOPE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.S)
_HOOK_WS_RE = re.compile(r"\s+")
_LINK_RE = re.compile(r"\[\[([^\[\]\n]{1,120})\]\]")
_INDEX_TARGET_RE = re.compile(r"\]\(([^()\s]+\.md)\)")
_BLOCK_SCALAR_RE = re.compile(r"^[>|][+-]?$")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _frontmatter_lines(block: str) -> list[str]:
    """把 frontmatter 展开成逻辑行：`key: >-` / `key: |` 的多行值折成一行。"""
    lines = block.splitlines()
    result: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        key, sep, value = line.partition(":")
        if not (sep and _BLOCK_SCALAR_RE.match(value.strip())):
            result.append(line)
            i += 1
            continue
        indent = _indent(line)
        parts: list[str] = []
        i += 1
        while i < len(lines) and (not lines[i].strip() or _indent(lines[i]) > indent):
            if lines[i].strip():
                parts.append(lines[i].strip())
            i += 1
        result.append(f"{key}: {' '.join(parts)}")
    return result


def format_stamp(ts: float) -> str:
    """本地时间，如 2026-10-11 18:30。"""
    return time.strftime(STAMP_FORMAT, time.localtime(ts))


def parse_stamp(text: str) -> float | None:
    """解析 created / updated 戳；只认日期或日期加时分，其他写法当没有。"""
    text = (text or "").strip()
    for fmt in (STAMP_FORMAT, "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(text, fmt))
        except ValueError:
            continue
    return None


_SOURCE_SEP_RE = re.compile(r"[,\s，、;；]+")


def split_sources(text: str) -> list[str]:
    """source 字段拆成 ID 列表（去重保序）。"""
    items: list[str] = []
    for raw in _SOURCE_SEP_RE.split(text or ""):
        item = raw.strip()
        if item and item not in items:
            items.append(item)
    return items


def merge_sources(existing: str, added: str) -> str:
    """并入新的来源 ID，只留最近 MAX_SOURCES 个。"""
    items = split_sources(existing)
    for item in split_sources(added):
        if item not in items:
            items.append(item)
    return ", ".join(items[-MAX_SOURCES:])


def parse_description(content: str) -> tuple[str, bool]:
    """从记忆文件内容提取索引钩子：(钩子文本, 是否来自 frontmatter)。

    优先取 frontmatter 的 description；文件没写 frontmatter 时退回正文
    首个非空行——保证索引行永远有钩子，但回执会提醒补全 frontmatter。
    """
    match = _FRONTMATTER_RE.match(content)
    if match:
        for line in _frontmatter_lines(match.group(1)):
            stripped = line.strip()
            if stripped.startswith("description:"):
                desc = stripped.split(":", 1)[1].strip().strip("'\"")
                if desc:
                    return desc, True
    body = content[match.end():] if match else content
    for line in body.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned, False
    return "", False


@dataclass
class MemoryDoc:
    """一个记忆文件拆开后的各部分；字段缺失时为空串。"""

    name: str
    description: str
    type: str
    body: str
    has_frontmatter: bool
    # metadata 下由插件维护的戳，原样字符串；缺失为空串
    created: str = ""
    updated: str = ""
    source: str = ""
    # 留言板告示的署名，由插件写进 metadata.signature
    signature: str = ""
    # 留言板告示的到期日（YYYY-MM-DD），写在 metadata.expires；空串为长期有效
    expires: str = ""
    # 来源记录（PLAN 3.9.1）：会话类型、说话人、时间与会话键短哈希
    origin: str = ""


def parse_memory(content: str) -> MemoryDoc:
    """拆解记忆文件：frontmatter 的 name / description / type、三个戳、署名、
    到期日与正文。

    type 按规范写在 metadata 下一级（metadata:\\n  type: person），也兼容
    直接写在顶层的 type:，两处都有时以 metadata 下的为准。expires 同样
    兼容 metadata.expires 与顶层 expires，以 metadata 下的为准。
    """
    match = _FRONTMATTER_RE.match(content or "")
    fields: dict[str, str] = {}
    nested: dict[str, str] = {}
    if match:
        in_metadata = False
        for line in _frontmatter_lines(match.group(1)):
            if not line.strip():
                continue
            key, sep, value = line.strip().partition(":")
            if not sep:
                continue
            key = key.strip().lower()
            value = value.strip().strip("'\"")
            if line[:1] in (" ", "\t"):
                if in_metadata and (
                    key == "type"
                    or key in STAMP_KEYS
                    or key in ("signature", "origin", "expires")
                ):
                    nested.setdefault(key, value)
                continue
            in_metadata = key == "metadata" and not value
            if key in ("name", "description", "type", "expires"):
                fields.setdefault(key, value)
    body = content[match.end():] if match else (content or "")
    mem_type = (nested.get("type") or fields.get("type", "")).lower()
    return MemoryDoc(
        name=fields.get("name", ""),
        description=fields.get("description", ""),
        type=mem_type,
        body=body.strip("\n"),
        has_frontmatter=match is not None,
        created=nested.get("created", ""),
        updated=nested.get("updated", ""),
        source=nested.get("source", ""),
        signature=nested.get("signature", ""),
        expires=nested.get("expires") or fields.get("expires", ""),
        origin=nested.get("origin", ""),
    )


def compose_memory(
    name: str,
    description: str,
    mem_type: str,
    body: str,
    created: str = "",
    updated: str = "",
    source: str = "",
    signature: str = "",
    expires: str = "",
    origin: str = "",
) -> str:
    """按标准格式拼出记忆文件：frontmatter（name / description / metadata.type）+ 正文。

    三个戳平时不用传——写入时由 stamp_memory 自动补；传了就原样写进 metadata。
    signature 与 expires 只用于留言板告示，同样写进 metadata。origin 只在
    整理合并时显式传入，让合并结果保留被并进来那些文件的来源记录；普通
    写入由 stamp_memory 自动继承。
    """
    description = _HOOK_WS_RE.sub(" ", description or "").strip()
    # 留言板没有类型（PLAN 3.10.1）：mem_type 为空时不写 type 行
    meta = [f"  type: {mem_type.strip()}"] if (mem_type or "").strip() else []
    values = (("created", created), ("updated", updated), ("source", source))
    for key, value in values:
        value = " ".join(str(value or "").split())
        if value:
            meta.append(f"  {key}: {value}")
    origin = " ".join(str(origin or "").split())
    if origin:
        meta.append(f"  origin: {origin}")
    signature = " ".join(str(signature or "").split())[:MAX_SIGNATURE_CHARS]
    if signature:
        meta.append(f"  signature: {signature}")
    expires = " ".join(str(expires or "").split())
    if expires:
        meta.append(f"  expires: {expires}")
    metadata = "metadata:\n" + "\n".join(meta) + "\n" if meta else ""
    return (
        "---\n"
        f"name: {name.strip()}\n"
        f"description: {description}\n"
        + metadata
        + "---\n\n"
        f"{(body or '').strip()}\n"
    )


def _rewrite_metadata(inner: str, fields: dict[str, str]) -> str:
    """把 fields 写进 frontmatter 的 metadata 块：同名旧行替换，其余行原样；
    没有 metadata 块就在末尾补一个。只认 metadata 的直接子键，更深的
    缩进（块标量的续行）不碰。frontmatter 用 CRLF 时保持 CRLF。"""
    newline = "\r\n" if "\r\n" in inner else "\n"
    lines = inner.splitlines()
    out: list[str] = []
    placed = False
    i = 0
    while i < len(lines):
        line = lines[i]
        key, sep, value = line.partition(":")
        is_meta = (
            not placed
            and bool(sep)
            and line[:1] not in (" ", "\t")
            and key.strip().lower() == "metadata"
            and not value.strip()
        )
        out.append(line)
        i += 1
        if not is_meta:
            continue
        indent = ""
        while i < len(lines) and (lines[i][:1] in (" ", "\t") or not lines[i].strip()):
            nested_line = lines[i]
            i += 1
            if nested_line.strip():
                depth = nested_line[: _indent(nested_line)]
                indent = indent or depth
                nested_key = nested_line.strip().partition(":")[0].strip().lower()
                if depth == indent and nested_key in fields:
                    continue
            out.append(nested_line)
        # 块尾的空行留在戳之后，顶层键之间的留白不变
        tail: list[str] = []
        while out and not out[-1].strip():
            tail.append(out.pop())
        indent = indent or "  "
        out.extend(f"{indent}{k}: {v}" for k, v in fields.items())
        out.extend(reversed(tail))
        placed = True
    if not placed:
        while out and not out[-1].strip():
            out.pop()
        out.append("metadata:")
        out.extend(f"  {k}: {v}" for k, v in fields.items())
    result = newline.join(out)
    # 正则捕获到的 frontmatter 内层在 CRLF 文件里以 \r 结尾（\n 属于
    # 闭合行的匹配）；splitlines() 会把它丢掉，这里补回去，避免在
    # 闭合的 --- 前混进一个孤立的 LF
    if inner.endswith("\r"):
        result += "\r"
    return result


def rewrite_description(content: str, description: str) -> str:
    """替换 frontmatter 顶层的 description，其余内容一个字不动。

    没有 frontmatter 时原样返回：description 是标准格式的一部分，插件不会
    为了改摘要替模型补一个 frontmatter。
    """
    match = _FRONTMATTER_RE.match(content or "")
    if match is None:
        return content
    value = _HOOK_WS_RE.sub(" ", description or "").strip()
    if not value:
        return content
    inner = match.group(1)
    newline = "\r\n" if "\r\n" in inner else "\n"
    lines = inner.splitlines()
    replaced = False
    for index, line in enumerate(lines):
        if line[:1] in (" ", "\t"):
            continue
        key, sep, _ = line.partition(":")
        if sep and key.strip().lower() == "description":
            lines[index] = f"description: {value}"
            replaced = True
            break
    if not replaced:
        insert_at = 1
        for index, line in enumerate(lines):
            key, sep, _ = line.partition(":")
            if sep and not line[:1].isspace() and key.strip().lower() == "name":
                insert_at = index + 1
                break
        lines.insert(insert_at, f"description: {value}")
    result = newline.join(lines)
    if inner.endswith("\r"):
        result += "\r"
    return content[: match.start(1)] + result + content[match.end(1):]


def _legacy_frontmatter(
    content: str,
    now: float,
    source: str,
    origin_record: origin_mod.Origin | None,
    name: str,
) -> str:
    """给没有 frontmatter 的旧文件补标准头；类型按文件名推断。"""
    body = (content or "").strip("\n")
    description = ""
    for line in body.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            description = cleaned
            break
    mem_type = NOTE_TYPE
    if journal.is_journal_name(name):
        mem_type = journal.JOURNAL_TYPE
    elif is_person_file(name):
        mem_type = PERSON_TYPE
    meta = [
        f"  type: {mem_type}",
        f"  created: {format_stamp(now)}",
        f"  updated: {format_stamp(now)}",
    ]
    sources = merge_sources("", source)
    if sources:
        meta.append(f"  source: {sources}")
    origin_text = origin_mod.merge("", origin_record)
    if origin_text:
        meta.append(f"  origin: {origin_text}")
    stem = name[: -len(MEMORY_FILE_SUFFIX)] if name.endswith(MEMORY_FILE_SUFFIX) else name
    return (
        "---\n"
        f"name: {stem or 'memory'}\n"
        f"description: {description or '（无描述）'}\n"
        "metadata:\n" + "\n".join(meta) + "\n"
        "---\n\n"
        f"{body}\n"
    )


def stamp_memory(
    content: str,
    now: float,
    source: str = "",
    previous: str | None = None,
    origin_record: origin_mod.Origin | None = None,
    name: str = "",
) -> str:
    """补齐 metadata 下的 created / updated / source / origin，其余内容一字不动。

    created 先取已有文件的（改写、整理都不会把老记忆变"新"），没有才取
    内容里写的，再没有才取现在；updated 一律取现在；source 取内容里写的
    （没写则继承已有文件的），再并入本次的来源 ID。origin 同样继承已有
    记录，并在这次是工具写入时并入新的一条（PLAN 3.9.1）。

    没有 frontmatter 的文件在工具写入时按标准格式补一个（类型按文件名
    推断），这样来源记录不会因为旧文件格式而丢失；其他写入路径保持原样。
    """
    match = _FRONTMATTER_RE.match(content or "")
    if not match:
        if origin_record is None and not source:
            return content
        return _legacy_frontmatter(content, now, source, origin_record, name)
    doc = parse_memory(content)
    prev = parse_memory(previous) if previous else None
    created = ""
    for candidate in ((prev.created if prev else ""), doc.created):
        if candidate and parse_stamp(candidate) is not None:
            created = candidate.strip()
            break
    fields = {
        "created": created or format_stamp(now),
        "updated": format_stamp(now),
    }
    sources = merge_sources(doc.source or (prev.source if prev else ""), source)
    if sources:
        fields["source"] = sources
    origin_text = doc.origin or (prev.origin if prev else "")
    if origin_record is not None:
        origin_text = origin_mod.merge(origin_text, origin_record)
    if origin_text:
        fields["origin"] = origin_text
    head = _rewrite_metadata(match.group(1), fields)
    return content[: match.start(1)] + head + content[match.end(1):]


def extract_links(text: str) -> list[str]:
    """正文里的 [[name]] 链接目标（去重保序）。悬空链接也照样返回。"""
    seen: list[str] = []
    for match in _LINK_RE.finditer(text or ""):
        target = match.group(1).strip()
        if target and target not in seen:
            seen.append(target)
    return seen


def _clean_hook(description: str) -> str:
    """钩子清洗：折叠空白、方括号转全角（防止破坏索引行结构）、限长。"""
    hook = _HOOK_WS_RE.sub(" ", description or "").strip()
    hook = hook.replace("[", "［").replace("]", "］")
    if len(hook) > MAX_HOOK_CHARS:
        hook = hook[:MAX_HOOK_CHARS] + "…"
    return hook


def format_index_line(filename: str, description: str) -> str:
    """标准索引行：`- [名称](文件名) — 钩子`。名称即文件名去掉 .md。"""
    stem = filename[: -len(MEMORY_FILE_SUFFIX)]
    hook = _clean_hook(description) or "（无描述）"
    return f"- [{stem}]({filename}) — {hook}"


def safe_key(raw: str) -> str:
    """把用户键 / 会话键转成安全目录名；不可逆字符用短哈希保证唯一。"""
    cleaned = _SAFE_KEY_RE.sub("_", raw)[:80].strip("._") or "unknown"
    if cleaned == raw:
        return cleaned
    digest = hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned}-{digest}"


@dataclass
class IndexSnapshot:
    """经截断处理、可直接注入的索引文本。"""

    text: str
    total_lines: int
    loaded_lines: int

    @property
    def truncated(self) -> bool:
        return self.loaded_lines < self.total_lines


@dataclass
class WriteReport:
    ok: bool
    message: str
    # 写入成功时是落盘后的完整内容（含 _commit 补好的时间戳），供调用方
    # 记录"看过"的版本；失败时为空串。不要再从磁盘重读：写锁释放后别人
    # 可能已经写入，重读会把对方的版本记成本机器人看过。
    content: str = ""
    # 实际写入（或删除）的文件名；日记由插件决定写到哪一篇时给调用方看
    file: str = ""
    # 这次写入是否新建了文件（日记：新开一篇为 true，续写为 false）
    new: bool = False


@dataclass
class MemoryHeader:
    """记忆文件的头信息：召回打分、WebUI 列表、整理时的清单都用它。"""

    file: str
    name: str
    description: str
    type: str
    mtime: float
    size: int
    # 小写化的正文开头（不含 frontmatter），供关键词召回打分
    text: str = ""
    links: list[str] = field(default_factory=list)
    # 由 frontmatter 的戳解析；updated 缺省时退回 mtime，created 缺省为 0
    updated: float = 0.0
    created: float = 0.0
    source: str = ""
    # 留言板告示的署名
    signature: str = ""
    # 留言板告示的到期日（YYYY-MM-DD）；空串为长期有效
    expires: str = ""
    # 来源记录（PLAN 3.9.1）：召回、开头块与搜索列表按它标注来源
    origin: str = ""
    # 使用统计（来自 .usage.json）：最近一次被召回或读取的时间、累计次数
    last_used: float = 0.0
    uses: int = 0
    # 已遗忘文件的遗忘时间；在册文件为 0
    forgotten_at: float = 0.0

    def __post_init__(self) -> None:
        if not self.updated:
            self.updated = self.mtime

    def idle_since(self) -> float:
        """遗忘判定的起点：用过按最近使用，没用过按最近修改。"""
        return self.last_used or self.updated


@dataclass
class Usage:
    """一个文件的使用统计。"""

    last_used: float = 0.0
    uses: int = 0
    forgotten_at: float = 0.0

    @classmethod
    def from_raw(cls, raw: object) -> "Usage":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            last_used=_as_float(raw.get("last_used")),
            uses=int(_as_float(raw.get("uses"))),
            forgotten_at=_as_float(raw.get("forgotten_at")),
        )

    def to_raw(self) -> dict:
        raw: dict = {}
        if self.last_used:
            raw["last_used"] = round(self.last_used, 3)
        if self.uses:
            raw["uses"] = self.uses
        if self.forgotten_at:
            raw["forgotten_at"] = round(self.forgotten_at, 3)
        return raw


def _as_float(value: object) -> float:
    try:
        return float(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


# 原样导入时同名冲突的处理：留较新的 / 留现有的 / 用导入的覆盖
CONFLICT_NEWER = "newer"
CONFLICT_SKIP = "skip"
CONFLICT_OVERWRITE = "overwrite"
CONFLICT_POLICIES = (CONFLICT_NEWER, CONFLICT_SKIP, CONFLICT_OVERWRITE)
# 每个导入文件的去向
IMPORT_ADDED = "added"
IMPORT_REPLACED = "replaced"
IMPORT_SAME = "same"
IMPORT_KEPT = "kept"
IMPORT_INVALID = "invalid"


@dataclass
class ImportEntry:
    """一个要原样落盘的记忆文件：迁移、备份恢复、撤销整理共用。"""

    name: str
    content: str
    forgotten: bool = False
    usage: Usage = field(default_factory=Usage)
    # 原文件的写入时间；落盘后照设，没有 updated 戳的老文件时间也不变
    mtime: float = 0.0


@dataclass
class ImportResult:
    name: str
    outcome: str
    reason: str = ""

    @property
    def landed(self) -> bool:
        """目标里现在有这份内容（新增、覆盖或本来就一样）。"""
        return self.outcome in (IMPORT_ADDED, IMPORT_REPLACED, IMPORT_SAME)


def _content_updated(content: str, fallback: float) -> float:
    """冲突比较用的"最近修改"：updated 戳优先，没有就用文件写入时间。"""
    return parse_stamp(parse_memory(content).updated) or fallback


def _mtime_of(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


@dataclass
class IndexReport:
    """MEMORY.md 的健康状况：注入体积、是否丢行、与实际文件是否对得上。"""

    exists: bool
    lines: int
    # 注入视图的字节数（紧凑渲染、去掉首尾空行后），不是磁盘文件大小
    size: int
    truncated: bool
    # 有文件但索引里没有对应行
    missing: list[str]
    # 索引行指向的文件已不存在
    dangling: list[str]


def _truncate_index(
    raw: str,
    journal_files: set[str] | None = None,
    headers: list[MemoryHeader] | None = None,
    usage: dict[str, Usage] | None = None,
) -> IndexSnapshot:
    """渲染注入文本：紧凑行，超限按 3.6 第 4 条丢行。

    使用统计由调用方在生成快照时传入，这里不读盘；没有统计的文件按
    updated 排序（MemoryHeader.idle_since 的规则）。
    """
    known = headers or []
    file_types = {header.file: header.type for header in known}
    idle_times: dict[str, float] = {}
    for header in known:
        used = (usage or {}).get(header.file)
        last_used = used.last_used if used is not None else 0.0
        idle_times[header.file] = last_used or header.updated
    # 索引里还挂着、磁盘上已经没有的文件：有统计就按统计，否则当最旧
    for name, used in (usage or {}).items():
        if name not in idle_times and used.last_used:
            idle_times[name] = used.last_used
    view = index_view.render_for_injection(
        raw,
        journal_files=journal_files,
        file_types=file_types,
        idle_times=idle_times,
        max_lines=INDEX_MAX_LINES,
        max_bytes=INDEX_MAX_BYTES,
    )
    return IndexSnapshot(
        text=view.text,
        total_lines=view.total_lines,
        loaded_lines=view.loaded_lines,
    )


def append_text(content: str, old: str, new: str) -> tuple[str, str]:
    """追加重载：old 为空追加到文件末尾；否则 old 是小节标题行，追加到该节末尾。"""
    text = (new or "").replace("\r\n", "\n").strip("\n").strip()
    if not text:
        return "", "new_text 不能为空：追加模式要提供要补进去的文字。"
    heading = (old or "").replace("\r\n", "\n").strip()
    if heading:
        return insights.append_section(content, heading, new)
    base = (content or "").rstrip()
    if not base:
        return text + "\n", ""
    return f"{base}\n\n{text}\n", ""


class ScopeStore:
    """单个作用域目录内的读 / 写删 / 搜索，带路径约束与文件锁。

    所有会覆盖或移除记忆文件的路径都先经过 core/history：旧内容进
    .history/<文件名>/，被删除的文件进 .trash/，每次变更记一行审计。
    """

    def __init__(
        self,
        root: Path,
        *,
        scope_label: str = "",
        scopes_trash_dir: Path | None = None,
        layer: str = "",
    ):
        self.root = root
        # 所属层（board / notebook / whisper）；只用于提示词与整理标签
        self.layer = layer
        self._lock = asyncio.Lock()
        # 日记的"选当天文件 -> 定名 -> 新建/追加"是一个整体：两个会话
        # 同时写同一个机器人的日记时，后一个要看到前一个刚建好的文件，
        # 不能各自新建 journal-<日期>.md 再互相覆盖。
        self._journal_lock = asyncio.Lock()
        # 文件名 -> ((mtime_ns, size), 头信息)；按修改时间失效
        self._headers: dict[str, tuple[tuple[int, int], MemoryHeader]] = {}
        # headers() 在工作线程里跑，召回与 WebUI 可能并发调用
        self._headers_lock = threading.Lock()
        # .usage.json 的读改写互斥（召回记用与管理页可能并发）
        self._usage_lock = threading.Lock()
        # 历史 / 回收站 / 审计
        self._history = history.HistoryLog(root)
        self._scope_label = scope_label or root.name
        self._scopes_trash_dir = (
            Path(scopes_trash_dir)
            if scopes_trash_dir is not None
            else root.parent / history.SCOPE_TRASH_DIRNAME
        )
        self._history_keep_days = history.DEFAULT_KEEP_DAYS
        self._trash_keep_days = history.DEFAULT_KEEP_DAYS
        self._last_history_cleanup = 0.0

    def set_retention(self, history_keep_days: int, trash_keep_days: int) -> None:
        """设置保留期（天）；0 表示永久保留。"""
        try:
            self._history_keep_days = max(0, int(history_keep_days))
            self._trash_keep_days = max(0, int(trash_keep_days))
        except (TypeError, ValueError):
            pass

    def cleanup_history(
        self, now: float | None = None, force: bool = False
    ) -> dict[str, int]:
        """按保留期清理；每个作用域至多每 6 小时跑一次（force 忽略间隔）。"""
        now = time.time() if now is None else now
        if not force and now - self._last_history_cleanup < history.CLEANUP_INTERVAL:
            return {}
        self._last_history_cleanup = now
        return self._history.cleanup(
            self._history_keep_days, self._trash_keep_days, now
        )

    # ------------------------------------------------------------ 路径约束

    def _resolve(self, name: str) -> Path | None:
        """把记忆文件名解析为作用域内的绝对路径；非法则返回 None。"""
        name = (name or "").strip().lstrip("/")
        if not self.is_valid_name(name):
            return None
        try:
            path = (self.root / name).resolve()
            path.relative_to(self.root.resolve())
        except (OSError, RuntimeError, ValueError):
            return None
        return path

    @staticmethod
    def is_valid_name(name: str) -> bool:
        """文件名本身是否合规（不涉及磁盘）。"""
        return (
            bool(name)
            and name.endswith(MEMORY_FILE_SUFFIX)
            and bool(_SAFE_NAME_RE.match(name))
        )

    @staticmethod
    def path_rules() -> str:
        return (
            "文件名只能包含字母、数字、点、下划线、连字符，"
            f"必须以 {MEMORY_FILE_SUFFIX} 结尾，不允许目录分隔符"
        )

    # ------------------------------------------------------------ 读

    async def read(self, name: str) -> str | None:
        path = self._resolve(name)
        if path is None or not path.is_file():
            return None
        try:
            return await asyncio.to_thread(path.read_text, "utf-8")
        except (OSError, UnicodeDecodeError):
            # 非 UTF-8 文件不能当记忆正文展示；管理页仍会按文件名列出，
            # 可以删除，统计类路径用 errors="replace" 单独读
            return None

    def list_files(self) -> list[str]:
        """作用域内的记忆文件（不含自动维护的 MEMORY.md 索引）。"""
        if not self.root.is_dir():
            return []
        return sorted(
            p.name for p in self.root.iterdir()
            if p.is_file()
            and p.suffix == MEMORY_FILE_SUFFIX
            and p.name != INDEX_FILENAME
        )

    def exists(self, name: str) -> bool:
        path = self._resolve(name)
        return path is not None and path.is_file()

    def mtime(self, name: str) -> float | None:
        """文件最近写入时间；不存在或名称非法返回 None。"""
        path = self._resolve(name)
        try:
            return path.stat().st_mtime if path is not None else None
        except OSError:
            return None

    def headers(self) -> list[MemoryHeader]:
        """全部记忆文件的头信息（同步方法，调用方放进线程执行）。

        按 (mtime_ns, size) 缓存：每轮召回都要扫一遍，没改过的文件不重读。
        """
        with self._headers_lock:
            return self._scan_headers()

    def _scan_headers(self) -> list[MemoryHeader]:
        if not self.root.is_dir():
            self._headers.clear()
            return []
        result: list[MemoryHeader] = []
        alive: set[str] = set()
        usage = self._load_usage()
        with os.scandir(self.root) as entries:
            for entry in entries:
                name = entry.name
                if (
                    not name.endswith(MEMORY_FILE_SUFFIX)
                    or name == INDEX_FILENAME
                    or not entry.is_file()
                ):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                alive.add(name)
                stamp = (st.st_mtime_ns, st.st_size)
                cached = self._headers.get(name)
                if cached is not None and cached[0] == stamp:
                    result.append(cached[1])
                    continue
                header = self._read_header(entry.path, name, st)
                if header is None:
                    continue
                used = usage.get(name, Usage())
                header.last_used = used.last_used
                header.uses = used.uses
                self._headers[name] = (stamp, header)
                result.append(header)
        for gone in set(self._headers) - alive:
            del self._headers[gone]
        result.sort(key=lambda h: h.file)
        return result

    @staticmethod
    def _display_type(layer: str, name: str, mem_type: str) -> str:
        """展示类路径用的类型：留言板没有类型（PLAN 3.10.1）。"""
        if layer == SCOPE_BOARD:
            return ""
        return effective_type(name, mem_type)

    def _read_header(
        self, path: str | Path, name: str, st: os.stat_result
    ) -> MemoryHeader | None:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                content = fh.read(MAX_FILE_BYTES)
        except OSError:
            return None
        doc = parse_memory(content)
        description = doc.description or parse_description(content)[0]
        return MemoryHeader(
            file=name,
            name=doc.name or name[: -len(MEMORY_FILE_SUFFIX)],
            description=description,
            type=self._display_type(self.layer, name, doc.type),
            mtime=st.st_mtime,
            size=st.st_size,
            # 召回打分只看正文：frontmatter 里的 origin 显示名、source 等
            # 不该成为召回关键词（PLAN 3.9.1 第 4 条）
            text=doc.body[:HEADER_TEXT_CHARS].lower(),
            links=extract_links(doc.body),
            updated=parse_stamp(doc.updated) or st.st_mtime,
            created=parse_stamp(doc.created) or 0.0,
            source=doc.source,
            signature=doc.signature,
            expires=doc.expires,
            origin=doc.origin,
        )

    # ------------------------------------------------------------ 写 / 删

    async def write(
        self,
        name: str,
        content: str,
        source: str = "",
        actor: str = "",
        now: float | None = None,
        origin_record: origin_mod.Origin | None = None,
        audit: history.AuditContext | None = None,
        previous: str | None = None,
        enforce_limits: bool = True,
        expected_current: str | None = None,
    ) -> WriteReport:
        """写入记忆文件并自动同步索引行（钩子取自 frontmatter description）。

        expected_current 指定仅当在册原文仍与校验时一致才可写入，在锁内检查。

        source 是本次写入的来源 ID（通常是当前发送者），并入文件的 source 戳；
        actor 是这次变更的执行者（聊天工具记平台 ID），写进审计；origin_record
        是工具写入的来源记录，并进 metadata.origin。audit 只进审计日志。
        previous 用来在改名这类"新名字下还没有文件"的写入里继承旧文件的
        created / source / origin；不传时读取同名文件（或它的遗忘副本）。
        enforce_limits=False 供一次性迁移脚本使用：日记字数上限只管聊天
        工具与管理页，旧数据拆分不受 3000 字限制（PLAN 3.13.5）。
        """
        # 与 _resolve 同样的归一化：索引守门与索引行都要用整理后的名字，
        # 否则 " MEMORY.md" / "/MEMORY.md" 能绕过守门，索引行也会写错
        name = (name or "").strip().lstrip("/")
        path = self._resolve(name)
        if path is None:
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        if name.lower() == INDEX_FILENAME.lower():
            return WriteReport(
                False,
                "MEMORY.md 索引由插件自动维护，不可直接写入。"
                "要修改某条索引行，改对应记忆文件的 frontmatter description；"
                "要删除索引行，删除对应文件（delete=true）即可，索引会自动同步。",
            )
        async with self._lock:
            # 同名文件若已被遗忘，把它当作上一版：created 戳得以延续，
            # 新内容落盘后那份遗忘副本随之作废
            try:
                active = await asyncio.to_thread(self._read_for_update, path)
                inherited = previous if previous is not None else active
                if inherited is None:
                    inherited = await asyncio.to_thread(
                        self._read_for_update, self._forgotten_path(name)
                    )
                previous = inherited
            except (OSError, UnicodeDecodeError) as exc:
                return WriteReport(
                    False, f"读取 {name} 的现有内容失败，未写入：{exc}"
                )
            if expected_current is not None and active != expected_current:
                return WriteReport(False, "这个文件在你编辑期间被修改或删除，请刷新后再改")
            return await self._commit(
                name,
                path,
                content,
                f"已写入 {name}",
                source,
                previous,
                action=history.ACTION_WRITE,
                actor=actor,
                active_before=active,
                now=now,
                origin_record=origin_record,
                audit=audit,
                enforce_limits=enforce_limits,
            )

    # ------------------------------------------------------------ 日记

    async def write_journal(
        self,
        text: str,
        *,
        now: float,
        actor: str = "",
        source: str = "",
        tz: tzinfo | None = None,
        day_start_hour: int = journal.DEFAULT_DAY_START_HOUR,
        origin_record: origin_mod.Origin | None = None,
        audit: history.AuditContext | None = None,
    ) -> WriteReport:
        """把一段日记正文写进这一天的那一篇（PLAN 3.13.5）。

        一天一个文件 ``journal-<日期>.md``：当天还没有就新开一篇，已有就
        追加到末尾；不再按时段加后缀、也不再加序号。日期按日界算
        （``day_start_hour``，默认 5 点），时区由调用方传入 AstrBot 配置
        的时区（3.9.2 第 1 条），没传就用本机时区。

        正文全由她自己写，插件不再自动加"时间 + 来源"行；frontmatter 与
        日期小标题照旧。超过 3000 字的写入由写入层拒绝，超过 2500 字时
        回执提醒她写短一点。
        """
        async with self._journal_lock:
            return await self._write_journal_locked(
                text,
                now=now,
                actor=actor,
                source=source,
                tz=tz,
                day_start_hour=day_start_hour,
                origin_record=origin_record,
                audit=audit,
            )

    async def _write_journal_locked(
        self,
        text: str,
        *,
        now: float,
        actor: str = "",
        source: str = "",
        tz: tzinfo | None = None,
        day_start_hour: int = journal.DEFAULT_DAY_START_HOUR,
        origin_record: origin_mod.Origin | None = None,
        audit: history.AuditContext | None = None,
    ) -> WriteReport:
        """write_journal 的实际实现；调用方必须已持有 _journal_lock。"""
        text = (text or "").strip()
        if not text:
            return WriteReport(False, "日记内容为空，未写入。")
        date = journal.journal_day(now, day_start_hour, tz).isoformat()
        name = journal.daily_name(date)
        content = await self.read(name)
        if content is not None:
            headings = journal.heading_dates(content)
            block = (
                f"\n\n{text}"
                if headings and headings[-1] == date
                else f"\n\n## {date}\n\n{text}"
            )
            report = await self.edit(
                name,
                "",
                block,
                mode="append",
                actor=actor,
                source=source,
                now=now,
                origin_record=origin_record,
                audit=audit,
            )
            report.file = name
            report.new = False
            return report
        content = compose_memory(
            name[: -len(MEMORY_FILE_SUFFIX)],
            f"{date} 的日记",
            journal.JOURNAL_TYPE,
            f"## {date}\n\n{text}",
            source=source,
        )
        report = await self.write(
            name,
            content,
            actor=actor,
            source=source,
            now=now,
            origin_record=origin_record,
            audit=audit,
        )
        report.file = name
        report.new = report.ok
        return report

    @staticmethod
    def _read_if_exists(path: Path) -> str | None:
        try:
            return path.read_text("utf-8") if path.is_file() else None
        except (OSError, UnicodeDecodeError):
            return None

    @staticmethod
    def _read_bytes_if_exists(path: Path) -> bytes | None:
        try:
            return path.read_bytes() if path.is_file() else None
        except OSError:
            return None

    @staticmethod
    def _read_text_preserve(path: Path) -> str:
        """保留原始换行符地读文本；section 编辑要原样保留小节之外的 CRLF。"""
        with open(path, "r", encoding="utf-8", newline="") as fh:
            return fh.read()

    @staticmethod
    def _read_for_update(path: Path) -> str | None:
        """覆盖前读取旧内容：不存在返回 None；存在但读不出来抛 OSError / UnicodeDecodeError。

        与 _read_if_exists 不同，这里绝不把"读失败"当成"没有旧文件"，
        否则会在没有历史副本的情况下把读不出来的内容直接覆盖掉。
        """
        if not path.is_file():
            return None
        return path.read_text("utf-8")

    async def edit(
        self,
        name: str,
        old: str,
        new: str,
        replace_all: bool = False,
        source: str = "",
        actor: str = "",
        mode: str = "replace",
        description: str | None = None,
        now: float | None = None,
        origin_record: origin_mod.Origin | None = None,
        audit: history.AuditContext | None = None,
    ) -> WriteReport:
        """局部修改：默认 replace 把 old 替换成 new；append 追加内容；section 换小节正文。

        replace：old 在文件里须恰好出现一次（replace_all 时可多次），其余原样保留。
        append：old 留空追加到文件末尾；old 是某个小节标题行时追加到该小节末尾。
        section：old 是小节标题行，new 替换这一节的正文（标题行保留），范围到
        下一个同级或更高级标题为止；标题不存在或重复时报错并列出全部标题。
        三种模式都持锁读改写，写入前同样把旧内容存进历史；替换后的全文照样过
        体积守门并同步索引行。精确替换只作用于正文，frontmatter 由插件生成。
        """
        mode = (mode or "").strip().lower()
        if mode not in ("replace", "append", "section"):
            return WriteReport(
                False, "mode 只能是 replace（默认）、append 或 section。"
            )
        name = (name or "").strip().lstrip("/")
        path = self._resolve(name)
        if path is None:
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        if name.lower() == INDEX_FILENAME.lower():
            return WriteReport(
                False,
                "MEMORY.md 索引由插件自动维护，不可直接修改。"
                "要改某条索引行，改对应记忆文件 frontmatter 里的 description 即可。",
            )
        # 模型传来的片段带 \r\n 时统一成 \n 再匹配；文件本身的换行风格保持不动
        old = (old or "").replace("\r\n", "\n")
        new = (new or "").replace("\r\n", "\n")
        if mode == "replace":
            if not old:
                return WriteReport(
                    False, "old_text 不能为空：请给出文件里要被替换的原文片段。"
                )
            if old == new:
                return WriteReport(False, "old_text 与 new_text 相同，没有可做的修改。")
        def with_description(text: str) -> str:
            return (
                rewrite_description(text, description)
                if description is not None
                else text
            )

        async with self._lock:
            if not path.is_file():
                return WriteReport(
                    False, f"文件不存在：{name}"
                )
            if mode == "section":
                # section 只替换一节，正文其余行的 CRLF 要原样留在磁盘上
                try:
                    content = await asyncio.to_thread(
                        self._read_text_preserve, path
                    )
                except (OSError, UnicodeDecodeError) as exc:
                    return WriteReport(False, f"读取 {name} 失败，未修改：{exc}")
            else:
                try:
                    content = await asyncio.to_thread(path.read_text, "utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    return WriteReport(False, f"读取 {name} 失败，未修改：{exc}")
            if mode == "append":
                updated, error = append_text(content, old, new)
                if error:
                    return WriteReport(False, error)
                return await self._commit(
                    name,
                    path,
                    with_description(updated),
                    f"已向 {name} 追加内容",
                    source,
                    content,
                    action=history.ACTION_EDIT,
                    actor=actor,
                    active_before=content,
                    now=now,
                    origin_record=origin_record,
                    audit=audit,
                )
            if mode == "section":
                if not old.strip():
                    return WriteReport(
                        False,
                        "old_text 不能为空：section 模式要给出一个小节标题行，"
                        "如 ## 作息与习惯。",
                    )
                updated, error = insights.replace_section(content, old, new)
                if error:
                    return WriteReport(False, error)
                return await self._commit(
                    name,
                    path,
                    with_description(updated),
                    f"已替换 {name} 的小节「{old.strip()}」",
                    source,
                    content,
                    action=history.ACTION_EDIT,
                    actor=actor,
                    active_before=content,
                    now=now,
                    origin_record=origin_record,
                    audit=audit,
                )
            # 精确替换只作用于正文：frontmatter 由插件生成，模型不能借
            # replace 改 type、created、source 这些字段
            frontmatter = _FRONTMATTER_RE.match(content)
            split_at = frontmatter.end() if frontmatter else 0
            head, body = content[:split_at], content[split_at:]
            count = body.count(old)
            if count == 0:
                return WriteReport(
                    False,
                    f"在 {name} 的正文里没有找到 old_text。请先用 memory_read 读出"
                    "当前内容，原样复制要改的片段（空格、换行、标点都要一致）；"
                    "frontmatter 由插件维护，不能修改。",
                )
            if count > 1 and not replace_all:
                return WriteReport(
                    False,
                    f"old_text 在 {name} 里出现了 {count} 处，无法确定改哪一处："
                    "把片段写长一些让它唯一，或设 replace_all=true 全部替换。",
                )
            replaced = count if replace_all else 1
            new_body = body.replace(old, new, replaced)
            if not new_body.strip():
                return WriteReport(
                    False,
                    "改完正文就空了，不会写入。",
                )
            updated = head + new_body
            return await self._commit(
                name,
                path,
                with_description(updated),
                f"已修改 {name}，替换 {replaced} 处",
                source,
                content,
                action=history.ACTION_EDIT,
                actor=actor,
                active_before=content,
                now=now,
                origin_record=origin_record,
                audit=audit,
            )

    def _self_content_problem(self, name: str, content: str) -> str:
        """导入、历史/回收站/遗忘恢复写 self.md / self-*.md 前的守门（PLAN 3.13.4）。

        `_commit` 会顺手把类型改回 note；这些路径是"原样恢复"，不改正文，
        所以类型不是 note（或 self.md 正文超过 3000 字）时整条拒绝，避免绕过
        自我设定系列文件的规则。
        """
        if self.layer != SCOPE_NOTEBOOK or not self_profile.is_self_series_name(
            name
        ):
            return ""
        doc = parse_memory(content)
        if doc.type and doc.type != self_profile.SELF_TYPE:
            label = (
                self_profile.SELF_FILENAME
                if self_profile.is_self_name(name)
                else name
            )
            return (
                f"{label} 的类型固定为 "
                f"{self_profile.SELF_TYPE}（这份是 {doc.type}），不能恢复或导入"
            )
        if self_profile.is_self_name(name):
            problem = self_profile.hard_limit_problem(doc.body)
            if problem:
                return problem
        return ""

    def _self_import_problem(self, name: str, entry: ImportEntry) -> str:
        """导入自我设定系列前的守门：self.md 与 self-*.md 不能以已遗忘副本导入。"""
        if self.layer != SCOPE_NOTEBOOK or not self_profile.is_self_series_name(
            name
        ):
            return ""
        if entry.forgotten:
            label = (
                f"{self_profile.SELF_FILENAME} 是常驻开头块的固定文件"
                if self_profile.is_self_name(name)
                else f"{name} 属于自我设定系列"
            )
            return f"{label}，不能作为已遗忘副本导入"
        return self._self_content_problem(name, entry.content)

    async def _commit(
        self,
        name: str,
        path: Path,
        content: str,
        done: str,
        source: str = "",
        previous: str | None = None,
        *,
        action: str = history.ACTION_WRITE,
        actor: str = "",
        active_before: str | None = None,
        now: float | None = None,
        origin_record: origin_mod.Origin | None = None,
        audit: history.AuditContext | None = None,
        enforce_limits: bool = True,
    ) -> WriteReport:
        """持锁落盘：补戳 → 体积守门 → 存旧版 → 原子写 → 失效头缓存 → 同步索引行。"""
        content = stamp_memory(
            content,
            time.time() if now is None else now,
            source,
            previous,
            origin_record=origin_record,
            name=name,
        )
        if self.layer == SCOPE_BOARD:
            # 留言板没有类型（PLAN 3.10.1）：编辑旧告示时 frontmatter 里
            # 残留的 type 一并去掉；没有 frontmatter 的旧文件也不补 type。
            content = strip_frontmatter_type(content)
        if self.layer == SCOPE_NOTEBOOK and self_profile.is_self_series_name(name):
            # self.md 与 self-*.md 自我设定系列的类型固定为 note（PLAN 3.13.4）：
            # 旧文件或管理页原文带来的 agreement/person 类型都在落盘前统一改回 note
            content = set_memory_type(content, self_profile.SELF_TYPE)
            if self_profile.is_self_name(name):
                # self.md 常驻开头块，上限按正文算：超过 3000 字整条拒绝，不截断；
                # 管理页与迁移脚本走同一个入口，规则只写一份。
                problem = self_profile.hard_limit_problem(parse_memory(content).body)
                if problem:
                    return WriteReport(False, problem)
        limit_hint = ""
        if enforce_limits and self.layer == SCOPE_NOTEBOOK:
            # 日记与 self.md 同一套字数规则（PLAN 3.13.5）：按正文算，
            # 超过 3000 字整条拒绝，超过 2500 字写入照常但回执提醒写短一点。
            # 管理页改日记也走这里，聊天工具与页面只有这一份规则。
            doc = parse_memory(content)
            if journal.is_journal(name, doc.type):
                problem = journal.hard_limit_problem(doc.body)
                if problem:
                    return WriteReport(False, problem)
                limit_hint = journal.soft_limit_hint(doc.body)
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            return WriteReport(
                False,
                f"内容超过单文件上限 {MAX_FILE_BYTES // 1024}KB，请精简后重写",
            )
        description, from_frontmatter = parse_description(content)
        version = None
        if active_before is not None:
            # 旧内容必须在新内容落盘之前存好，这是自动历史的硬规则
            try:
                version = await asyncio.to_thread(
                    self._history.save_version,
                    name,
                    active_before,
                    action,
                    actor,
                    source,
                )
            except OSError as exc:
                return WriteReport(False, f"旧版本保存失败，未写入 {name}：{exc}")
        await asyncio.to_thread(self._write_atomic, path, content)
        self._drop_header(name)
        self._history.record(
            action,
            name,
            actor,
            source,
            history.content_sha1(active_before) if active_before is not None else "",
            history.content_sha1(content),
            ts=version.ts if version is not None else None,
            audit=audit,
        )
        await asyncio.to_thread(self._discard_forgotten, name, actor, source, audit)
        lines, size = await asyncio.to_thread(
            self._sync_index_line, name, description
        )
        message = f"{done}，索引行已同步"
        if limit_hint:
            message += "。" + limit_hint
        if not from_frontmatter:
            message += (
                "（未找到 frontmatter 的 description，索引钩子暂取正文首行；"
                "建议按标准格式补全 frontmatter）"
            )
        health = self._index_health(lines, size)
        if health:
            message += "。" + health
        return WriteReport(True, message, content, name)

    async def delete(
        self,
        name: str,
        actor: str = "",
        reason: str = "",
        source: str = "",
        audit: history.AuditContext | None = None,
    ) -> WriteReport:
        name = (name or "").strip().lstrip("/")
        path = self._resolve(name)
        if path is None:
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        if name.lower() == INDEX_FILENAME.lower():
            return WriteReport(
                False,
                "MEMORY.md 索引由插件自动维护，不可删除；删除记忆文件时会自动移除对应索引行。",
            )
        if self.layer == SCOPE_NOTEBOOK and self_profile.is_self_name(name):
            return WriteReport(
                False,
                f"{self_profile.SELF_FILENAME} 是常驻开头块的固定文件，不能删除；"
                "要清空或改写请用 memory_write / memory_edit。",
            )
        async with self._lock:
            if not path.is_file():
                return WriteReport(False, f"文件不存在：{name}")
            try:
                await asyncio.to_thread(
                    self._history.move_to_trash,
                    path,
                    name,
                    history.ACTION_DELETE,
                    actor,
                    source,
                    reason=reason,
                    audit=audit,
                )
            except OSError as exc:
                return WriteReport(False, f"删除前保存到回收站失败，未删除 {name}：{exc}")
            self._drop_header(name)
            await asyncio.to_thread(self._remove_index_line, name)
            await asyncio.to_thread(self._forget_usage, name)
        return WriteReport(True, f"已删除 {name}，对应索引行已同步移除", file=name)

    def _renames_path(self) -> Path:
        return self.root / RENAMES_FILENAME

    def _load_renames(self) -> dict[str, list[str]]:
        """读改名谱系；坏文件、非法文件名一律忽略，不影响正常读写。"""
        path = self._renames_path()
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        result: dict[str, list[str]] = {}
        if not isinstance(data, dict):
            return result
        for key, raw in data.items():
            name = str(key)
            if not self.is_valid_name(name) or not isinstance(raw, list):
                continue
            names = [
                str(item)
                for item in raw
                if self.is_valid_name(str(item)) and str(item) != name
            ]
            if names:
                result[name] = list(dict.fromkeys(names))
        return result

    def _save_renames(self, data: dict[str, list[str]]) -> None:
        path = self._renames_path()
        if not data:
            try:
                path.unlink()
            except OSError:
                pass
            return
        try:
            self._write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))
        except OSError:
            # 谱系只用于清理 .trash-scopes 里的旧名副本；写失败不能让改名失败
            pass

    def _remember_rename(self, old: str, new: str) -> None:
        """记下 new 曾经叫过的名字，供彻底删除时清理归档里的旧名副本。"""
        data = self._load_renames()
        lineage = [old] + data.pop(old, [])
        merged: list[str] = []
        for name in data.get(new, []) + lineage:
            if name != new and name not in merged:
                merged.append(name)
        if merged:
            data[new] = merged
        else:
            data.pop(new, None)
        self._save_renames(data)

    def _forget_rename(self, name: str) -> None:
        """文件被彻底删除后，把谱系里与它相关的记录一并清掉。"""
        data = self._load_renames()
        changed = False
        if name in data:
            data.pop(name)
            changed = True
        for key, olds in list(data.items()):
            kept = [item for item in olds if item != name]
            if len(kept) != len(olds):
                changed = True
            if kept:
                data[key] = kept
            else:
                data.pop(key)
        if changed:
            self._save_renames(data)

    async def finalize_rename(
        self, old: str, new: str, actor: str = ""
    ) -> WriteReport:
        """改名收尾：迁移旧名的全部历史与回收站条目、删旧文件，记一条 rename 审计。

        调用方先把新内容写进新名字（write 会顺带更新索引）。这里在同一把锁里
        把旧正文存成新名字下的一个历史版本（动作 rename），再把旧名字的历史
        目录和回收站条目整份迁到新名字下，最后删掉旧文件。改名前整份作用域
        归档里可能还有旧名副本；谱系写进 .renames.json，之后按新名字
        「彻底删除（含历史）」时会一并清掉。
        """
        old = (old or "").strip().lstrip("/")
        new = (new or "").strip().lstrip("/")
        if not old or not new or old == new:
            return WriteReport(False, "改名前后必须是两个不同的文件名")
        if not self.is_valid_name(old) or not self.is_valid_name(new):
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        if (
            old.lower() == INDEX_FILENAME.lower()
            or new.lower() == INDEX_FILENAME.lower()
        ):
            return WriteReport(False, "MEMORY.md 索引由插件自动维护，不能改名")
        async with self._lock:
            old_path = self.root / old
            new_path = self.root / new
            if not old_path.is_file():
                return WriteReport(False, f"文件不存在：{old}")
            if not new_path.is_file():
                return WriteReport(False, f"新文件 {new} 不在册，未完成改名")
            try:
                try:
                    old_content: str | bytes | None = await asyncio.to_thread(
                        self._read_for_update, old_path
                    )
                except UnicodeDecodeError:
                    # 非 UTF-8 的老文件也按原始字节留一份，不因解码失败丢内容
                    old_content = await asyncio.to_thread(
                        self._read_bytes_if_exists, old_path
                    )
            except OSError as exc:
                return WriteReport(False, f"读取旧文件 {old} 失败，未完成改名：{exc}")
            if old_content is None:
                return WriteReport(False, f"文件不存在：{old}")
            try:
                version = await asyncio.to_thread(
                    self._history.save_version,
                    new,
                    old_content,
                    history.ACTION_RENAME,
                    actor,
                    old,
                )
            except OSError as exc:
                return WriteReport(False, f"旧版本保存失败，未完成改名：{exc}")
            try:
                moved_versions = await asyncio.to_thread(
                    self._history.move_versions, old, new
                )
                moved_trash = await asyncio.to_thread(
                    self._history.move_trash, old, new
                )
            except OSError as exc:
                return WriteReport(
                    False, f"旧名的历史或回收站条目迁移失败，未删除 {old}：{exc}"
                )
            try:
                await asyncio.to_thread(old_path.unlink)
            except OSError as exc:
                return WriteReport(
                    False, f"新文件 {new} 已写入，但删除旧文件 {old} 失败：{exc}"
                )
            self._drop_header(old)
            await asyncio.to_thread(self._remove_index_line, old)
            await asyncio.to_thread(self._forget_usage, old)
            self._remember_rename(old, new)
            before_sha = (
                history.content_sha1(old_content)
                if isinstance(old_content, str)
                else hashlib.sha1(old_content).hexdigest()
            )
            new_content = await asyncio.to_thread(
                self._read_if_exists, new_path
            ) or ""
            self._history.record(
                history.ACTION_RENAME,
                new,
                actor,
                old,
                before_sha,
                history.content_sha1(new_content),
                ts=version.ts,
            )
        return WriteReport(
            True,
            f"已改名为 {new}，旧名的 {moved_versions + 1} 个历史版本、"
            f"{moved_trash} 个回收站条目已迁到新名下",
        )

    async def purge(self, actor: str = "") -> int:
        """把整个作用域目录移进 memories/.trash-scopes/，返回在册记忆文件数。

        不再 rmtree：目录里的记忆、已遗忘文件、历史、回收站、使用统计与
        索引都原样留在归档里，需要时可以人工取回。
        """
        async with self._lock:
            count = len(self.list_files())
            if self.root.is_dir():
                await asyncio.to_thread(
                    history.move_scope,
                    self.root,
                    self._scopes_trash_dir,
                    self._scope_label,
                    actor,
                )
            with self._headers_lock:
                self._headers.clear()
        return count

    # ------------------------------------------------------------ 使用统计

    def _usage_path(self) -> Path:
        return self.root / USAGE_FILENAME

    def _load_usage(self) -> dict[str, Usage]:
        path = self._usage_path()
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(name): Usage.from_raw(raw)
            for name, raw in data.items()
            if self.is_valid_name(str(name))
        }

    def _save_usage(self, data: dict[str, Usage]) -> None:
        raw = {name: u.to_raw() for name, u in data.items() if u.to_raw()}
        path = self._usage_path()
        if not raw:
            if path.is_file():
                path.unlink()
            return
        self._write_atomic(
            path, json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
        )

    def usage(self) -> dict[str, Usage]:
        """全部文件的使用统计（同步方法）。"""
        with self._usage_lock:
            return self._load_usage()

    def usage_of(self, name: str) -> Usage:
        return self.usage().get((name or "").strip(), Usage())

    def note_used(self, names: Iterable[str], now: float | None = None) -> None:
        """记下这些文件刚被召回或读取（同步方法，放进线程执行）。"""
        wanted = [
            n for n in dict.fromkeys((n or "").strip() for n in names)
            if self.is_valid_name(n) and n != INDEX_FILENAME
        ]
        if not wanted:
            return
        now = time.time() if now is None else now
        with self._usage_lock:
            data = self._load_usage()
            for name in wanted:
                used = data.get(name, Usage())
                used.last_used = now
                used.uses += 1
                data[name] = used
            self._save_usage(data)
        # 头缓存按 (mtime, size) 失效，使用统计变了得原地改
        with self._headers_lock:
            for name in wanted:
                cached = self._headers.get(name)
                if cached is not None:
                    cached[1].last_used = now
                    cached[1].uses += 1

    def _forget_usage(self, name: str) -> None:
        """文件彻底删除后，它的使用统计也不留。"""
        with self._usage_lock:
            data = self._load_usage()
            if data.pop(name, None) is not None:
                self._save_usage(data)

    # ------------------------------------------------------------ 遗忘

    def _forgotten_path(self, name: str) -> Path:
        return self.root / FORGOTTEN_DIRNAME / name

    def forgotten_files(self) -> list[str]:
        """已遗忘的文件名（同步方法）。"""
        folder = self.root / FORGOTTEN_DIRNAME
        if not folder.is_dir():
            return []
        return sorted(
            p.name for p in folder.iterdir()
            if p.is_file() and self.is_valid_name(p.name) and p.name != INDEX_FILENAME
        )

    def _resolve_forgotten(self, name: str) -> Path | None:
        if not self.is_valid_name(name):
            return None
        try:
            path = self._forgotten_path(name).resolve()
            path.relative_to(self.root.resolve() / FORGOTTEN_DIRNAME)
        except (OSError, RuntimeError, ValueError):
            return None
        return path

    def has_forgotten(self, name: str) -> bool:
        path = self._resolve_forgotten((name or "").strip())
        return path is not None and path.is_file()

    async def read_forgotten(self, name: str) -> str | None:
        path = self._resolve_forgotten((name or "").strip())
        if path is None or not path.is_file():
            return None
        try:
            return await asyncio.to_thread(path.read_text, "utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def forgotten_headers(self) -> list[MemoryHeader]:
        """已遗忘文件的头信息（同步方法，不缓存：这份清单只给管理页与搜索）。"""
        usage = self.usage()
        result: list[MemoryHeader] = []
        for name in self.forgotten_files():
            path = self._resolve_forgotten(name)
            if path is None:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            header = self._read_header(path, name, st)
            if header is None:
                continue
            used = usage.get(name, Usage())
            header.last_used = used.last_used
            header.uses = used.uses
            header.forgotten_at = used.forgotten_at or st.st_mtime
            result.append(header)
        return result

    async def forget_stale(
        self,
        max_idle: float,
        now: float | None = None,
        actor: str = history.ACTOR_SYSTEM,
    ) -> list[str]:
        """把长期没用到的在册记忆移进 forgotten/，返回被遗忘的文件名。

        判定起点是最近一次被召回或读取的时间；从没用过的按最近修改时间。
        约定类（agreement）不遗忘。被遗忘的文件离开索引与召回，但不删除。
        """
        now = time.time() if now is None else now
        async with self._lock:
            return await asyncio.to_thread(
                self._forget_stale_sync, max_idle, now, actor
            )

    def _forget_stale_sync(
        self, max_idle: float, now: float, actor: str
    ) -> list[str]:
        forgotten: list[str] = []
        for header in self.headers():
            if (
                self.layer == SCOPE_NOTEBOOK
                and self_profile.is_self_series_name(header.file)
            ):
                # self.md 与 self-*.md 是她的自我设定系列，不参与遗忘（PLAN 3.13.4）
                continue
            if header.type in FORGET_EXEMPT_TYPES:
                continue
            if now - header.idle_since() < max_idle:
                continue
            if self._move_to_forgotten(header.file, now, actor):
                forgotten.append(header.file)
        return forgotten

    async def forget(
        self, name: str, now: float | None = None, actor: str = ""
    ) -> WriteReport:
        """管理员手动遗忘一个在册文件。"""
        name = (name or "").strip().lstrip("/")
        path = self._resolve(name)
        if path is None or name.lower() == INDEX_FILENAME.lower():
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        if self.layer == SCOPE_NOTEBOOK and self_profile.is_self_series_name(name):
            return WriteReport(
                False,
                f"{name} 属于自我设定系列（self.md / self-*.md），不能遗忘。",
            )
        now = time.time() if now is None else now
        async with self._lock:
            if not path.is_file():
                return WriteReport(False, f"文件不存在：{name}")
            moved = await asyncio.to_thread(
                self._move_to_forgotten, name, now, actor
            )
        if not moved:
            return WriteReport(False, f"遗忘 {name} 失败")
        return WriteReport(True, f"已遗忘 {name}，索引行已移除；需要时可恢复")

    def _move_to_forgotten(self, name: str, now: float, actor: str = "") -> bool:
        src = self.root / name
        dst = self._forgotten_path(name)
        # 审计只记哈希；非 UTF-8 文件照样要能遗忘，不能因解码失败卡住整轮扫描
        try:
            content = src.read_text("utf-8")
            before_sha1 = history.content_sha1(content)
        except UnicodeDecodeError:
            try:
                before_sha1 = hashlib.sha1(src.read_bytes()).hexdigest()
            except OSError:
                return False
        except OSError:
            return False
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            # 同名的遗忘副本还在时先把它留住，绝不直接覆盖
            if dst.is_file():
                self._history.move_to_trash(
                    dst, name, history.ACTION_DISCARD_FORGOTTEN, actor
                )
            src.replace(dst)
        except OSError:
            return False
        self._history.record(
            history.ACTION_FORGET,
            name,
            actor,
            "",
            before_sha1,
            "",
            ts=now,
        )
        self._drop_header(name)
        self._remove_index_line(name)
        with self._usage_lock:
            data = self._load_usage()
            used = data.get(name, Usage())
            used.forgotten_at = now
            data[name] = used
            self._save_usage(data)
        return True

    async def restore(
        self,
        name: str,
        now: float | None = None,
        actor: str = "",
        audit: history.AuditContext | None = None,
    ) -> WriteReport:
        """把已遗忘的文件恢复在册：回到索引与召回，并记为刚被用到。"""
        name = (name or "").strip().lstrip("/")
        if not self.is_valid_name(name) or name.lower() == INDEX_FILENAME.lower():
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        now = time.time() if now is None else now
        async with self._lock:
            return await asyncio.to_thread(
                self._restore_sync, name, now, actor, audit
            )

    def _restore_sync(
        self,
        name: str,
        now: float,
        actor: str = "",
        audit: history.AuditContext | None = None,
    ) -> WriteReport:
        src = self._forgotten_path(name)
        dst = self.root / name
        if not src.is_file():
            return WriteReport(False, f"没有已遗忘的 {name}")
        if dst.is_file():
            return WriteReport(False, f"同名记忆 {name} 仍在册，无法恢复；请先处理在册的那份")
        content: str | None = None
        try:
            content = src.read_text("utf-8")
            description = parse_description(content)[0]
            after_sha1 = history.content_sha1(content)
        except UnicodeDecodeError:
            # 非 UTF-8 文件按原始字节移回在册（它是被人放进来或损坏的，
            # 插件不擅自改写）；索引行只能记文件名，不解析正文
            description = ""
            try:
                after_sha1 = hashlib.sha1(src.read_bytes()).hexdigest()
            except OSError as exc:
                return WriteReport(False, f"恢复 {name} 失败：{exc}")
        if self.layer == SCOPE_NOTEBOOK and self_profile.is_self_name(name):
            if content is None:
                return WriteReport(
                    False,
                    f"{self_profile.SELF_FILENAME} 不是 UTF-8 文本，不能恢复",
                )
            problem = self._self_content_problem(name, content)
            if problem:
                return WriteReport(False, problem)
        try:
            src.replace(dst)
        except OSError as exc:
            return WriteReport(False, f"恢复 {name} 失败：{exc}")
        self._history.record(
            history.ACTION_RESTORE,
            name,
            actor,
            "",
            "",
            after_sha1,
            ts=now,
            audit=audit,
        )
        self._drop_header(name)
        self._sync_index_line(name, description)
        with self._usage_lock:
            data = self._load_usage()
            used = data.get(name, Usage())
            used.forgotten_at = 0.0
            used.last_used = now
            used.uses += 1
            data[name] = used
            self._save_usage(data)
        # _sync_index_line 可能已经把头信息重新缓存成恢复前的统计；使用统计
        # 变了要再丢掉缓存，否则同一轮的遗忘扫描会立刻把刚恢复的档案移走
        self._drop_header(name)
        self._prune_forgotten_dir()
        return WriteReport(True, f"已恢复 {name}，索引行已同步")

    async def delete_forgotten(self, name: str, actor: str = "") -> WriteReport:
        """彻底删除一个已遗忘的文件（先移进回收站，仍可恢复）。"""
        name = (name or "").strip().lstrip("/")
        if not self.is_valid_name(name):
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        async with self._lock:
            path = self._forgotten_path(name)
            if not path.is_file():
                return WriteReport(False, f"没有已遗忘的 {name}")
            try:
                await asyncio.to_thread(
                    self._history.move_to_trash,
                    path,
                    name,
                    history.ACTION_DELETE_FORGOTTEN,
                    actor,
                )
            except OSError as exc:
                return WriteReport(False, f"删除前保存到回收站失败，未删除 {name}：{exc}")
            await asyncio.to_thread(self._forget_usage, name)
            await asyncio.to_thread(self._prune_forgotten_dir)
        return WriteReport(
            True, f"已把 {name} 移入回收站，可在保留期内恢复"
        )

    def _discard_forgotten(
        self,
        name: str,
        actor: str = "",
        source: str = "",
        audit: history.AuditContext | None = None,
    ) -> None:
        """在册文件刚被重写：同名的遗忘副本移进回收站，使用统计里的遗忘标记清掉。"""
        path = self._forgotten_path(name)
        if path.is_file():
            try:
                self._history.move_to_trash(
                    path,
                    name,
                    history.ACTION_DISCARD_FORGOTTEN,
                    actor,
                    source,
                    audit=audit,
                )
            except OSError:
                # 旧副本没留住就不删它；宁可留一份重复，也不丢内容
                return
            self._prune_forgotten_dir()
        with self._usage_lock:
            data = self._load_usage()
            used = data.get(name)
            if used is not None and used.forgotten_at:
                used.forgotten_at = 0.0
                self._save_usage(data)

    def _prune_forgotten_dir(self) -> None:
        folder = self.root / FORGOTTEN_DIRNAME
        try:
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass

    # ------------------------------------------------------------ 历史与回收站

    def audit_entries(self) -> list[dict]:
        """本作用域的全部审计行；管理页按文件显示来源（含群名）时用。"""
        return self._history.audit_entries()

    def record_denied_write(
        self,
        file: str,
        *,
        reason: str = "",
        actor: str = "",
        source: str = "",
        audit: history.AuditContext | None = None,
    ) -> None:
        """记一次被拒绝的写入（PLAN 3.13.3）：只进审计，不留历史、不进回收站。

        文件正文不碰；审计行里的 reason 说明是哪条授权规则拒绝的。
        """
        self._history.record(
            AUDIT_DENIED,
            (file or "").strip().lstrip("/"),
            actor=actor,
            source=source,
            reason=reason,
            audit=audit,
        )

    def history_versions(self, name: str) -> list[history.HistoryVersion]:
        """某个文件的历史版本（新的在前）；同步方法，管理页放进线程调用。"""
        name = (name or "").strip().lstrip("/")
        if not self.is_valid_name(name) or name.lower() == INDEX_FILENAME.lower():
            return []
        return self._history.list_versions(name)

    def read_history(self, name: str, version: str) -> str | None:
        """读某一版历史的原文；版本标识来自 history_versions。"""
        name = (name or "").strip().lstrip("/")
        if not self.is_valid_name(name) or name.lower() == INDEX_FILENAME.lower():
            return None
        return self._history.read_version(name, version)

    async def restore_history(
        self, name: str, version: str, actor: str = history.ACTOR_WEBUI
    ) -> WriteReport:
        """恢复某一版历史：先把当前在册文件存进历史，再写回这一版。"""
        name = (name or "").strip().lstrip("/")
        if not self.is_valid_name(name) or name.lower() == INDEX_FILENAME.lower():
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        async with self._lock:
            content = await asyncio.to_thread(
                self._history.read_version, name, version
            )
            if content is None:
                return WriteReport(False, f"没有这个历史版本：{version}")
            problem = self._self_content_problem(name, content)
            if problem:
                return WriteReport(False, problem)
            path = self.root / name
            current: str | None = None
            current_bytes: bytes | None = None
            try:
                current = await asyncio.to_thread(self._read_for_update, path)
            except UnicodeDecodeError:
                # 在册文件不是 UTF-8：按原始字节留一份历史，再用这一版覆盖
                current_bytes = await asyncio.to_thread(
                    self._read_bytes_if_exists, path
                )
            except OSError as exc:
                return WriteReport(False, f"读取现有 {name} 失败，未恢复：{exc}")
            saved = None
            if current is not None:
                try:
                    saved = await asyncio.to_thread(
                        self._history.save_version,
                        name,
                        current,
                        history.ACTION_RESTORE,
                        actor,
                    )
                except OSError as exc:
                    return WriteReport(False, f"当前版本保存失败，未恢复：{exc}")
            elif current_bytes is not None:
                try:
                    saved = await asyncio.to_thread(
                        self._history.save_version,
                        name,
                        current_bytes,
                        history.ACTION_RESTORE,
                        actor,
                    )
                except OSError as exc:
                    return WriteReport(False, f"当前版本保存失败，未恢复：{exc}")
            await asyncio.to_thread(self._discard_forgotten_file, name, actor)
            try:
                await asyncio.to_thread(self._write_atomic, path, content)
            except OSError as exc:
                return WriteReport(False, f"恢复 {name} 失败：{exc}")
            before_sha1 = (
                history.content_sha1(current)
                if current is not None
                else (
                    hashlib.sha1(current_bytes).hexdigest()
                    if current_bytes is not None
                    else ""
                )
            )
            self._history.record(
                history.ACTION_RESTORE,
                name,
                actor,
                "",
                before_sha1,
                history.content_sha1(content),
                ts=saved.ts if saved is not None else None,
            )
            self._drop_header(name)
            description, _ = parse_description(content)
            await asyncio.to_thread(self._sync_index_line, name, description)
            await asyncio.to_thread(self.note_used, [name])
        return WriteReport(True, f"已恢复 {name} 的历史版本，索引行已同步")

    def trash_entries(self) -> list[history.TrashEntry]:
        """回收站条目（新的在前）；同步方法。"""
        return self._history.list_trash()

    def trash_count(self) -> int:
        """回收站条目数；只扫目录，管理页标签用它避免每次读完整审计。"""
        return self._history.count_trash()

    def read_trash(self, entry: str) -> str | None:
        """读回收站条目的原文。"""
        return self._history.read_trash(entry)

    def remove_index_copies(self) -> int:
        """删掉回收站里旧版本留下的 MEMORY.md 副本，返回份数（同步方法）。

        索引只是缓存（PLAN 3.12.3），不再从回收站恢复，旧副本没有保留价值。
        """
        return self._history.remove_index_copies()

    async def restore_trash(
        self, entry: str, actor: str = history.ACTOR_WEBUI
    ) -> WriteReport:
        """从回收站恢复一条：同名在册文件先存进历史，再覆盖。"""
        async with self._lock:
            info = await asyncio.to_thread(self._history.trash_info, entry)
            content = await asyncio.to_thread(self._history.read_trash, entry)
            if info is None:
                return WriteReport(False, "回收站里没有这个条目")
            if content is None:
                # 非 UTF-8 条目：不能拿替换字符改写原字节，按文本恢复不安全
                if await asyncio.to_thread(self._history.read_trash_bytes, entry) is not None:
                    return WriteReport(
                        False,
                        f"回收站里的 {info.file} 不是 UTF-8 文本，无法按文本恢复；"
                        "可以彻底删除这条回收站记录，或从回收站目录手工取回原始字节",
                    )
                return WriteReport(False, "回收站里没有这个条目")
            problem = self._self_content_problem(info.file, content)
            if problem:
                return WriteReport(False, problem)
            # 索引只是缓存（PLAN 3.12.3）：回收站列表不再列出 MEMORY.md 副本，
            # trash_info 也找不到它们，这里没有"恢复旧索引"的分支
            path = self.root / info.file
            current: str | None = None
            current_bytes: bytes | None = None
            try:
                current = await asyncio.to_thread(self._read_for_update, path)
            except UnicodeDecodeError:
                current_bytes = await asyncio.to_thread(
                    self._read_bytes_if_exists, path
                )
            except OSError as exc:
                return WriteReport(
                    False, f"读取现有 {info.file} 失败，未恢复：{exc}"
                )
            saved = None
            if current is not None:
                try:
                    saved = await asyncio.to_thread(
                        self._history.save_version,
                        info.file,
                        current,
                        history.ACTION_RESTORE,
                        actor,
                    )
                except OSError as exc:
                    return WriteReport(False, f"当前版本保存失败，未恢复：{exc}")
            elif current_bytes is not None:
                try:
                    saved = await asyncio.to_thread(
                        self._history.save_version,
                        info.file,
                        current_bytes,
                        history.ACTION_RESTORE,
                        actor,
                    )
                except OSError as exc:
                    return WriteReport(False, f"当前版本保存失败，未恢复：{exc}")
            await asyncio.to_thread(self._discard_forgotten_file, info.file, actor)
            try:
                await asyncio.to_thread(
                    self._write_file, path, content, info.mtime
                )
            except OSError as exc:
                return WriteReport(False, f"恢复 {info.file} 失败：{exc}")
            before_sha1 = (
                history.content_sha1(current)
                if current is not None
                else (
                    hashlib.sha1(current_bytes).hexdigest()
                    if current_bytes is not None
                    else ""
                )
            )
            self._history.record(
                history.ACTION_RESTORE,
                info.file,
                actor,
                "",
                before_sha1,
                history.content_sha1(content),
                ts=saved.ts if saved is not None else None,
            )
            await asyncio.to_thread(self._history.remove_entry, entry)
            self._drop_header(info.file)
            description, _ = parse_description(content)
            await asyncio.to_thread(
                self._sync_index_line, info.file, description
            )
            await asyncio.to_thread(self.note_used, [info.file])
        return WriteReport(True, f"已从回收站恢复 {info.file}，索引行已同步")

    async def delete_trash(
        self, entry: str, actor: str = history.ACTOR_WEBUI
    ) -> WriteReport:
        """彻底删除一条回收站条目（真正删除字节）。"""
        async with self._lock:
            removed = await asyncio.to_thread(
                self._history.delete_entry, entry, actor
            )
        if not removed:
            return WriteReport(False, "回收站里没有这个条目")
        return WriteReport(True, "已彻底删除回收站条目")

    async def delete_file_completely(
        self, name: str, actor: str = history.ACTOR_WEBUI
    ) -> WriteReport:
        """彻底删除一个文件及其全部历史、回收站条目（管理员要求遗忘时用）。"""
        name = (name or "").strip().lstrip("/")
        if not self.is_valid_name(name) or name.lower() == INDEX_FILENAME.lower():
            return WriteReport(False, f"文件名不合法：{self.path_rules()}")
        if self.layer == SCOPE_NOTEBOOK and self_profile.is_self_name(name):
            return WriteReport(
                False,
                f"{self_profile.SELF_FILENAME} 是常驻开头块的固定文件，不能彻底删除。",
            )
        async with self._lock:
            path = self.root / name
            forgotten = self._forgotten_path(name)
            active_present = path.is_file()
            dormant_present = forgotten.is_file()
            # 读正文只为了审计里记哈希；读不出来也要能删（这是管理员授权的彻底删除）
            active = (
                await asyncio.to_thread(self._read_if_exists, path)
                if active_present
                else None
            )
            dormant = (
                await asyncio.to_thread(self._read_if_exists, forgotten)
                if dormant_present
                else None
            )
            if active_present:
                try:
                    await asyncio.to_thread(path.unlink)
                except OSError as exc:
                    return WriteReport(False, f"删除 {name} 失败：{exc}")
            if dormant_present:
                try:
                    await asyncio.to_thread(forgotten.unlink)
                except OSError as exc:
                    return WriteReport(False, f"删除已遗忘的 {name} 失败：{exc}")
                await asyncio.to_thread(self._prune_forgotten_dir)
            removed_history = await asyncio.to_thread(
                self._history.remove_versions, name
            )
            removed_trash = await asyncio.to_thread(
                self._history.remove_trash_for, name
            )
            # 改名谱系里的旧名字也要从 .trash-scopes 归档里清掉；归档是
            # 改名前的整作用域快照时，里面只有旧名副本
            removed_archives = 0
            for target in [name] + self._load_renames().get(name, []):
                removed_archives += await asyncio.to_thread(
                    self._history.remove_from_archives,
                    self._scopes_trash_dir,
                    self._scope_label,
                    target,
                )
            if (
                not active_present
                and not dormant_present
                and not removed_history
                and not removed_trash
                and not removed_archives
            ):
                return WriteReport(False, f"没有找到 {name}")
            self._drop_header(name)
            await asyncio.to_thread(self._remove_index_line, name)
            await asyncio.to_thread(self._forget_usage, name)
            self._forget_rename(name)
            self._history.record(
                history.ACTION_PURGE_FILE,
                name,
                actor,
                "",
                history.content_sha1(
                    active if active is not None else (dormant or "")
                ),
                "",
            )
        return WriteReport(
            True,
            f"已彻底删除 {name}（含 {removed_history} 个历史版本、"
            f"{removed_trash} 个回收站条目、{removed_archives} 个作用域归档副本）",
        )

    # ------------------------------------------------------------ 原样导入导出

    def snapshot(self, include_forgotten: bool = True) -> tuple[list[ImportEntry], str]:
        """导出这个作用域：在册（与已遗忘）文件的原文、写入时间、使用统计，
        以及索引原文（同步方法）。"""
        usage = self.usage()
        entries: list[ImportEntry] = []
        sources = [(self.list_files(), False)]
        if include_forgotten:
            sources.append((self.forgotten_files(), True))
        for names, forgotten in sources:
            for name in names:
                path = self._forgotten_path(name) if forgotten else self.root / name
                try:
                    content = path.read_text("utf-8")
                    mtime = path.stat().st_mtime
                except (OSError, UnicodeDecodeError):
                    # 非 UTF-8 文件读不成文本；跳过这一份，别让整个导出失败
                    continue
                entries.append(
                    ImportEntry(
                        name=name,
                        content=content,
                        forgotten=forgotten,
                        usage=usage.get(name, Usage()),
                        mtime=mtime,
                    )
                )
        index_path = self.root / INDEX_FILENAME
        try:
            index = index_path.read_text("utf-8") if index_path.is_file() else ""
        except (OSError, UnicodeDecodeError):
            index = ""
        return entries, index

    async def import_files(
        self,
        entries: list[ImportEntry],
        policy: str = CONFLICT_NEWER,
        index: str = "",
        dry_run: bool = False,
        actor: str = "",
    ) -> list[ImportResult]:
        """原样落盘外来的记忆文件（迁移、恢复备份、撤销整理用）。

        与 write() 不同，这里不补戳：created / updated / source 与使用统计
        原样带过来，搬过去的老记忆不会看起来像刚写的。同名冲突按 policy
        处理——newer 留 updated 较新的一份、skip 留现有的、overwrite 用导入的。
        在册的同名文件总是优先于已遗忘的导入件。目标原本没有索引时先写入
        带来的索引（保留分组与顺序），再按实际文件修正。
        覆盖已有的在册或已遗忘文件前，旧内容先存进历史或回收站。
        dry_run 只给出每个文件的去向，不落盘。
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._import_sync, entries, policy, index, dry_run, actor
            )

    def _import_sync(
        self,
        entries: list[ImportEntry],
        policy: str,
        index: str,
        dry_run: bool,
        actor: str = "",
    ) -> list[ImportResult]:
        index_path = self.root / INDEX_FILENAME
        adopt_index = bool(index.strip()) and not index_path.is_file()
        results: list[ImportResult] = []
        written: list[tuple[str, str]] = []
        usage = self.usage() if not dry_run else {}
        # 只回写这一批动到的条目，别把并发记下的使用统计盖掉
        changes: dict[str, Usage] = {}
        seen: set[str] = set()
        for entry in entries:
            name = (entry.name or "").strip()
            outcome, reason = self._import_outcome(entry, name, policy, seen)
            seen.add(name)
            problem = self._self_import_problem(name, entry)
            if problem:
                results.append(ImportResult(name, IMPORT_INVALID, problem))
                continue
            results.append(ImportResult(name, outcome, reason))
            if dry_run or outcome in (IMPORT_KEPT, IMPORT_INVALID):
                continue
            incoming = Usage(
                last_used=entry.usage.last_used,
                uses=entry.usage.uses,
                forgotten_at=(entry.usage.forgotten_at or entry.mtime or time.time())
                if entry.forgotten
                else 0.0,
            )
            if outcome == IMPORT_SAME:
                current = usage.get(name, Usage())
                merged = Usage(
                    last_used=max(current.last_used, incoming.last_used),
                    uses=max(current.uses, incoming.uses),
                    forgotten_at=current.forgotten_at if entry.forgotten else 0.0,
                )
                if not entry.forgotten and self._forgotten_path(name).is_file():
                    # 导入件在册而目标这份已遗忘：把它恢复在册
                    self._write_file(self.root / name, entry.content, entry.mtime)
                    self._discard_forgotten_file(name, actor)
                    self._drop_header(name)
                    written.append((name, entry.content))
                if merged != current:
                    changes[name] = merged
                continue
            if outcome == IMPORT_REPLACED:
                # 覆盖的是同一条记忆的另一个版本，两边用到过的次数都算数
                current = usage.get(name, Usage())
                incoming = Usage(
                    last_used=max(current.last_used, incoming.last_used),
                    uses=max(current.uses, incoming.uses),
                    forgotten_at=incoming.forgotten_at,
                )
            # 覆盖前先把旧内容留住：在册的进历史，已遗忘的进回收站
            if entry.forgotten:
                target = self._forgotten_path(name)
                if target.is_file():
                    try:
                        self._history.move_to_trash(
                            target, name, history.ACTION_IMPORT, actor
                        )
                    except OSError:
                        results[-1] = ImportResult(
                            name, IMPORT_INVALID, "旧版本保存失败，未导入"
                        )
                        continue
                self._write_file(target, entry.content, entry.mtime)
                self._history.record(
                    history.ACTION_IMPORT,
                    name,
                    actor,
                    "",
                    "",
                    history.content_sha1(entry.content),
                )
            else:
                target = self.root / name
                try:
                    old = self._read_for_update(target)
                except (OSError, UnicodeDecodeError):
                    results[-1] = ImportResult(
                        name, IMPORT_INVALID, "读取现有文件失败，未导入"
                    )
                    continue
                version = None
                if old is not None:
                    try:
                        version = self._history.save_version(
                            name, old, history.ACTION_IMPORT, actor
                        )
                    except OSError:
                        results[-1] = ImportResult(
                            name, IMPORT_INVALID, "旧版本保存失败，未导入"
                        )
                        continue
                self._write_file(target, entry.content, entry.mtime)
                self._history.record(
                    history.ACTION_IMPORT,
                    name,
                    actor,
                    "",
                    history.content_sha1(old) if old is not None else "",
                    history.content_sha1(entry.content),
                    ts=version.ts if version is not None else None,
                )
                self._discard_forgotten_file(name, actor)
                written.append((name, entry.content))
            self._drop_header(name)
            changes[name] = incoming
        if dry_run:
            return results
        if changes:
            with self._usage_lock:
                current = self._load_usage()
                current.update(changes)
                self._save_usage(current)
        if written:
            if adopt_index:
                self._write_atomic(index_path, index.strip("\n") + "\n")
                self._rebuild_index_sync()
            else:
                for name, content in written:
                    self._sync_index_line(name, parse_description(content)[0])
        return results

    def _import_outcome(
        self, entry: ImportEntry, name: str, policy: str, seen: set[str]
    ) -> tuple[str, str]:
        if (
            not self.is_valid_name(name)
            or name.lower() == INDEX_FILENAME.lower()
            or self._resolve(name) is None
        ):
            return IMPORT_INVALID, "文件名不合法"
        if name in seen:
            return IMPORT_INVALID, "同一批里重复出现"
        if not entry.content.strip():
            return IMPORT_INVALID, "内容为空"
        if self.layer == SCOPE_BOARD and not parse_memory(entry.content).signature:
            return IMPORT_INVALID, "留言板告示缺少署名"
        if len(entry.content.encode("utf-8")) > MAX_FILE_BYTES:
            return IMPORT_INVALID, f"超过单文件上限 {MAX_FILE_BYTES // 1024}KB"
        try:
            active = self._read_for_update(self.root / name)
            dormant = self._read_for_update(self._forgotten_path(name))
        except (OSError, UnicodeDecodeError):
            # 读不出旧内容就不能导入覆盖：否则会在没有副本的情况下丢内容。
            # 非 UTF-8 文件也算读不出：不能因为一份坏文件让整批导入中断。
            return IMPORT_INVALID, "读取现有文件失败，未导入"
        if entry.forgotten and active is not None:
            # 目标这份正在用，已遗忘的导入件不去顶替它
            if active == entry.content:
                return IMPORT_SAME, ""
            return IMPORT_KEPT, "目标里同名记忆在册，已遗忘的这份不导入"
        current = active if active is not None else dormant
        if current is None:
            return IMPORT_ADDED, ""
        if current == entry.content:
            return IMPORT_SAME, ""
        if policy == CONFLICT_OVERWRITE:
            return IMPORT_REPLACED, ""
        if policy == CONFLICT_NEWER:
            path = self.root / name if active is not None else self._forgotten_path(name)
            if _content_updated(entry.content, entry.mtime) > _content_updated(
                current, _mtime_of(path)
            ):
                return IMPORT_REPLACED, ""
            return IMPORT_KEPT, "目标里的同名记忆更新，保留现有"
        return IMPORT_KEPT, "目标里已有同名记忆，保留现有"

    def _write_file(self, path: Path, content: str, mtime: float = 0.0) -> None:
        self._write_atomic(path, content)
        if mtime > 0:
            try:
                os.utime(path, (mtime, mtime))
            except OSError:
                pass

    def _discard_forgotten_file(self, name: str, actor: str = "") -> None:
        path = self._forgotten_path(name)
        if path.is_file():
            try:
                self._history.move_to_trash(
                    path, name, history.ACTION_DISCARD_FORGOTTEN, actor
                )
            except OSError:
                # 没留住就不删，宁可多一份重复
                return
            self._prune_forgotten_dir()

    def _drop_header(self, name: str) -> None:
        with self._headers_lock:
            self._headers.pop(name, None)

    def _write_atomic(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)

    # ------------------------------------------------------------ 索引维护

    def _journal_entries(
        self, headers: list[MemoryHeader] | None = None
    ) -> list[journal.JournalEntry]:
        """索引折叠用的日记条目：以磁盘上的实际文件为准，不信任旧索引行。"""
        headers = self.headers() if headers is None else headers
        entries = []
        for header in headers:
            if not journal.is_journal(header.file, header.type):
                continue
            # header.text 只有开头 8KB；旧日记可能很长，日期小标题在
            # 8KB 之后时也要算进索引日期范围
            content = self._read_text_lenient(header.file)
            start, end = journal.entry_span(
                header.file, content if content is not None else header.text,
                header.updated,
            )
            entries.append(
                journal.JournalEntry(
                    name=header.file,
                    description=header.description,
                    date=journal.journal_date(header.file),
                    updated=header.updated,
                    start_date=start,
                    end_date=end,
                )
            )
        return entries

    def _sync_index_line(self, filename: str, description: str) -> tuple[int, int]:
        """增改 filename 对应的索引行（原位更新，保持行序稳定）。

        只动匹配行与末尾追加，其余行原样保留——用户手工整理过的索引
        （分组标题、排序）不会被破坏。日记不占单独一行，统一折进末尾的
        日记块。
        返回注入视图的 (行数, 字节数) 供守门：注入时按紧凑行渲染，体积
        按紧凑后的文本算，避免用磁盘链接格式误报超限。
        """
        index_path = self.root / INDEX_FILENAME
        existing = ""
        if index_path.is_file():
            existing = index_path.read_text("utf-8")
        lines = existing.splitlines()
        entries = self._journal_entries()
        if not any(entry.name == filename for entry in entries):
            marker = f"]({filename})"
            new_line = format_index_line(filename, description)
            for i, line in enumerate(lines):
                if marker in line:
                    lines[i] = new_line
                    break
            else:
                lines.append(new_line)
        lines = journal.fold_index(lines, entries)
        text = "\n".join(lines).strip("\n") + "\n"
        self._write_atomic(index_path, text)
        return self._injection_metrics(text)

    def _remove_index_line(self, filename: str) -> None:
        index_path = self.root / INDEX_FILENAME
        if not index_path.is_file():
            return
        marker = f"]({filename})"
        lines = [
            line
            for line in index_path.read_text("utf-8").splitlines()
            if marker not in line
        ]
        lines = journal.fold_index(lines, self._journal_entries())
        text = "\n".join(lines).strip("\n")
        self._write_atomic(index_path, text + "\n" if text else "")

    @staticmethod
    def _injection_metrics(text: str) -> tuple[int, int]:
        """索引注入视图的 (行数, 字节数)：按紧凑行、去掉首尾空行计算。

        注入上限针对的是模型实际看到的文本，不是磁盘上的链接格式；用它
        做写入回执与管理页的体积提示，才不会在紧缩小文件上误报超限。
        """
        lines = text.splitlines()
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        size = sum(
            len(index_view.compact_index_line(line).encode("utf-8")) + 1
            for line in lines
        )
        return len(lines), size

    @staticmethod
    def _index_health(lines: int, size: int) -> str | None:
        """索引体积守门文案；健康时返回 None。上限是注入线，不是写入限制。"""
        if lines > INDEX_MAX_LINES or size > INDEX_MAX_BYTES:
            return (
                f"注意：MEMORY.md 的注入视图已 {lines} 行 / {size} 字节"
                f"（紧凑渲染后），超出注入上限 {INDEX_MAX_LINES} 行 / "
                f"{INDEX_MAX_BYTES} 字节，超出上限的内容不会全部注入："
                "日记块最先让位，其余条目按最近使用丢弃，可用 memory_search 找回；"
                "没有条目可丢时从底部截去非条目行。"
                "请把相关记忆合并进同一个文件、删除多余文件，索引会随之精简"
            )
        if (
            lines > INDEX_MAX_LINES * INDEX_WARN_RATIO
            or size > INDEX_MAX_BYTES * INDEX_WARN_RATIO
        ):
            return (
                f"MEMORY.md 的注入视图已 {lines} 行 / {size} 字节"
                f"（紧凑渲染后），接近注入上限 "
                f"{INDEX_MAX_LINES} 行 / {INDEX_MAX_BYTES} 字节，"
                "建议把相关记忆合并进同一个文件、删除多余文件"
            )
        return None

    def index_report(self) -> IndexReport:
        """索引体检（同步方法）：体积、截断、缺行与悬空行。

        日记不按单篇登记，但要求出现在末尾折叠块里；折叠块缺失或与磁盘上
        的日记对不上时，把日记文件一并报成缺行，提示重建索引。
        """
        index_path = self.root / INDEX_FILENAME
        files = set(self.list_files())
        headers = self.headers()
        journals = {
            header.file
            for header in headers
            if journal.is_journal(header.file, header.type)
        }
        if not index_path.is_file():
            return IndexReport(False, 0, 0, False, sorted(files), [])
        raw = index_path.read_text("utf-8")
        listed: list[str] = []
        for line in raw.splitlines():
            match = _INDEX_TARGET_RE.search(line)
            if match and match.group(1) not in listed:
                listed.append(match.group(1))
        missing = sorted((files - journals) - set(listed))
        if journals:
            lines = raw.splitlines()
            span = journal.block_span(lines, journals)
            actual = lines[span[0] : span[1] + 1] if span is not None else []
            if actual != journal.build_block(self._journal_entries(headers)):
                missing = sorted(set(missing) | journals)
        snap = _truncate_index(raw, journals, headers, self.usage())
        _, injected_size = self._injection_metrics(raw)
        return IndexReport(
            exists=True,
            lines=snap.total_lines,
            # 注入上限针对紧凑后的注入文本；管理页的体积条也按它显示
            size=injected_size,
            truncated=snap.truncated,
            missing=missing,
            dangling=[name for name in listed if name not in files],
        )

    async def rebuild_index(self) -> int:
        """按磁盘上的实际文件重建 MEMORY.md，返回索引行数。

        已有行原位刷新钩子、保留手工加的标题与分组，指向不存在文件的行
        删掉，没登记的文件追加到末尾；日记只保留末尾折叠块。索引只是缓存
        （PLAN 3.12.3），重建不需要先备份，也不改任何记忆文件。
        """
        async with self._lock:
            return await asyncio.to_thread(self._rebuild_index_sync)

    def _rebuild_index_sync(self) -> int:
        headers = {h.file: h for h in self.headers()}
        entries = self._journal_entries(list(headers.values()))
        index_path = self.root / INDEX_FILENAME
        existing = index_path.read_text("utf-8") if index_path.is_file() else ""
        lines: list[str] = []
        listed: set[str] = set()
        for line in existing.splitlines():
            match = _INDEX_TARGET_RE.search(line)
            if not match:
                lines.append(line)
                continue
            target = match.group(1)
            header = headers.get(target)
            if header is None or target in listed:
                continue
            listed.add(target)
            if journal.is_journal(target, header.type):
                # 日记不占原位行，统一由末尾折叠块重建
                continue
            lines.append(format_index_line(target, header.description))
        for name, header in headers.items():
            if name not in listed and not journal.is_journal(name, header.type):
                lines.append(format_index_line(name, header.description))
        lines = journal.fold_index(lines, entries)
        text = "\n".join(lines).strip("\n")
        if not text and not headers:
            if index_path.is_file():
                index_path.unlink()
            return 0
        self._write_atomic(index_path, text + "\n")
        return len(headers)

    # ------------------------------------------------------------ 索引加载

    async def load_index(self) -> IndexSnapshot:
        """读取并渲染注入用的索引快照。

        使用统计在这里读一次，供超限时的丢行顺序使用；快照由调用方缓存，
        之后的轮次不再重读，记忆不变时注入文本逐字不变。

        渲染前先按当前在册日记折叠一次：索引里散落的日记行不逐条列给
        模型，日记块要么完整显示、要么在超限时整块让位。本方法保持只读，
        磁盘上的索引文件由写入/删除/重建操作维护。
        """
        raw = await self.read(INDEX_FILENAME)
        if raw is None:
            return IndexSnapshot(text="", total_lines=0, loaded_lines=0)
        headers = await asyncio.to_thread(self.headers)
        usage = await asyncio.to_thread(self.usage)
        journals = {
            header.file
            for header in headers
            if journal.is_journal(header.file, header.type)
        }
        lines = journal.fold_index(raw.splitlines(), self._journal_entries(headers))
        folded = "\n".join(lines).strip("\n")
        raw = folded + "\n" if folded else ""
        return _truncate_index(raw, journals, headers, usage)

    # ------------------------------------------------------------ 全文搜索

    @staticmethod
    def _search_text(content: str) -> tuple[str, str]:
        """匹配用去掉原始来源的全文，段落展示只用正文，保留缩进。"""
        frontmatter = _FRONTMATTER_RE.match(content)
        if frontmatter is None:
            return content, content
        # 解析器也识别大小写变体和 YAML 多行值，搜索不得泄露它们。
        lines: list[str] = []
        origin_indent: int | None = None
        for line in frontmatter[1].split("\n"):
            indent = _indent(line)
            if origin_indent is not None:
                if not line.strip() or indent > origin_indent:
                    continue
                origin_indent = None
            key, sep, _ = line.partition(":")
            if sep and key.strip().lower() == "origin":
                origin_indent = indent
                continue
            lines.append(line)
        searchable = (
            content[:frontmatter.start(1)] + "\n".join(lines) + content[frontmatter.end(1):]
        )
        closing = frontmatter.end(1) + len("\n---")
        newline = content.find("\n", closing, frontmatter.end())
        body = content[newline + 1 if newline >= 0 else frontmatter.end():]
        return searchable, body

    @staticmethod
    def _probe_search_updated(fh: TextIO, mtime: float) -> float | None:
        """只读到 frontmatter 闭合处。超长或未闭合的头留给全文解析。"""
        first = fh.readline(MAX_FILE_BYTES)
        if first.rstrip() != "---":
            return mtime
        lines = [first]
        remaining = MAX_FILE_BYTES - len(first)
        has_fields = False
        while remaining > 0:
            line = fh.readline(remaining)
            if not line:
                return mtime
            remaining -= len(line)
            if remaining == 0:
                break
            lines.append(line)
            if line.startswith("---"):
                # 空头和不规范的分隔行由完整解析器决定，以免提前筛掉旧文件。
                if not has_fields or line.rstrip() != "---":
                    break
                return parse_stamp(parse_memory("".join(lines)).updated) or mtime
            has_fields = has_fields or bool(line.strip())
        return None

    @staticmethod
    def _search_date_matches(
        updated: float, start_date: date | None, end_date: date | None,
    ) -> bool:
        if start_date is None and end_date is None:
            return True
        day = insights.local_updated_date(updated)
        return day is not None and (
            (start_date is None or start_date <= day) and (end_date is None or day <= end_date)
        )

    def _search_hits_sync(
        self,
        terms: list[str],
        mode: str,
        *,
        forgotten: bool,
        file: str,
        start_date: date | None,
        end_date: date | None,
        include_paragraphs: bool,
    ) -> list[insights.SearchHit]:
        try:
            folder = self.root.resolve()
            if forgotten:
                folder /= FORGOTTEN_DIRNAME
                if folder.is_symlink():
                    return []
            names = (file,) if file else tuple(path.name for path in folder.iterdir())
        except (OSError, RuntimeError, ValueError):
            return []
        hits: list[insights.SearchHit] = []
        for name in names:
            if name == INDEX_FILENAME or not self.is_valid_name(name):
                continue
            try:
                path = (folder / name).resolve()
                if (
                    path.parent != folder
                    or path.name == INDEX_FILENAME
                    or not self.is_valid_name(path.name)
                    or not path.is_file()
                ):
                    continue
                # 导入的 UTF-8 BOM 不属于正文，也不能挡住头信息的来源清洗。
                with path.open(encoding="utf-8-sig") as fh:
                    st = os.fstat(fh.fileno())
                    if not S_ISREG(st.st_mode):
                        continue
                    if start_date is not None or end_date is not None:
                        updated = self._probe_search_updated(fh, st.st_mtime)
                        if updated is not None and not self._search_date_matches(updated, start_date, end_date):
                            continue
                        fh.seek(0)
                    content = fh.read()
            except (OSError, RuntimeError, ValueError):  # 包括路径循环和非 UTF-8 文件
                continue
            doc = parse_memory(content)
            updated = parse_stamp(doc.updated) or st.st_mtime
            if not self._search_date_matches(updated, start_date, end_date):
                continue
            searchable, body = self._search_text(content)
            hit = insights.build_hit(
                name, self._display_type(self.layer, name, doc.type), updated,
                searchable, terms, mode, doc.expires, doc.origin,
                body=body if include_paragraphs else None,
            )
            if hit is not None:
                hits.append(hit)
        return insights.rank_hits(hits)

    async def _search_hits(
        self, query: str, mode: str, *, forgotten: bool, file: str,
        start_date: date | None, end_date: date | None, include_paragraphs: bool,
    ) -> list[insights.SearchHit]:
        mode = insights.normalize_search_mode(mode)
        terms = insights.search_terms(query)
        if mode is None or not terms:
            return []
        return await asyncio.to_thread(
            self._search_hits_sync, terms, mode, forgotten=forgotten, file=file,
            start_date=start_date, end_date=end_date, include_paragraphs=include_paragraphs,
        )

    @staticmethod
    def _search_lines(hits: list[insights.SearchHit]) -> list[str]:
        return [f"{hit.file}: {hit.excerpt}" for hit in hits[:MAX_SEARCH_RESULTS]]

    async def search(self, query: str, mode: str = insights.SEARCH_ALL) -> list[str]:
        """大小写不敏感的多词全文搜索，返回可读的结果行。

        默认 all 要求所有词都命中，any 命中任意一个词即可。结果按
        insights.rank_hits 排序：非日记在前，再按命中词数、updated 倒序；
        最多 MAX_SEARCH_RESULTS 条，每条带首行片段，供管理页展示。
        """
        return self._search_lines(await self.search_hits(query, mode))

    async def search_hits(
        self,
        query: str,
        mode: str = insights.SEARCH_ALL,
        *,
        file: str = "",
        start_date: date | None = None,
        end_date: date | None = None,
        include_paragraphs: bool = False,
    ) -> list[insights.SearchHit]:
        """在册文件的结构化搜索结果（已排序、未截断）。"""
        return await self._search_hits(
            query, mode, forgotten=False, file=file, start_date=start_date,
            end_date=end_date, include_paragraphs=include_paragraphs,
        )

    async def search_forgotten(
        self, query: str, mode: str = insights.SEARCH_ALL
    ) -> list[str]:
        """同样的单行片段，只搜已遗忘的文件。"""
        return self._search_lines(await self.search_forgotten_hits(query, mode))

    async def search_forgotten_hits(
        self,
        query: str,
        mode: str = insights.SEARCH_ALL,
        *,
        file: str = "",
        start_date: date | None = None,
        end_date: date | None = None,
        include_paragraphs: bool = False,
    ) -> list[insights.SearchHit]:
        """已遗忘文件的结构化搜索结果（已排序、未截断）。"""
        return await self._search_hits(
            query, mode, forgotten=True, file=file, start_date=start_date,
            end_date=end_date, include_paragraphs=include_paragraphs,
        )

    async def long_files(self) -> list[insights.LongFile]:
        """当前作用域里超过体积或日期密度阈值的文件，供写入回执与 /mb_status。"""
        headers = await asyncio.to_thread(self.headers)
        result: list[insights.LongFile] = []
        for header in headers:
            content = await asyncio.to_thread(
                self._read_text_lenient, header.file
            )
            if content is None:
                continue
            doc = parse_memory(content)
            reasons = insights.long_file_reasons(
                header.file,
                self._display_type(
                    self.layer, header.file, doc.type or header.type
                ),
                doc.body,
                header.size,
            )
            if reasons:
                result.append(
                    insights.LongFile(
                        header.file, header.size, tuple(reasons)
                    )
                )
        return result

    def _read_text_lenient(self, name: str) -> str | None:
        """读正文并用替换符容忍非 UTF-8 字节；只给长文件统计这类只读路径用。"""
        path = self._resolve(name)
        if path is None or not path.is_file():
            return None
        try:
            return path.read_text("utf-8", errors="replace")
        except OSError:
            return None


# 人物档案（PLAN 3.10.2）：主档案 user-<平台ID>.md，主题档案
# user-<平台ID>-<主题>.md，主题只用小写英文、数字和连字符。
# 平台 ID 是字母、数字或下划线（QQ 是数字，Slack 等平台可能带字母）；
# 前缀与扩展名的匹配不区分大小写，主题必须小写。
_PERSON_FILE_RE = re.compile(
    r"^user-(?P<id>[A-Za-z0-9_]+)"
    r"(?:-(?P<topic>[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*))?"
    r"\.md$",
    re.I,
)
# user- 前缀加 .md 是人物档案的命名空间。不合规的写法（大写主题、
# 主题里有下划线等）也要认成"某个人的档案"来执行所有权规则，否则
# 第三人可以借一个不合规的文件名把内容写成没人保护的普通笔记。
_PERSON_OWNER_RE = re.compile(r"^user-(?P<id>[A-Za-z0-9_]+)(?:-.*)?\.md$", re.I)


def _person_match(name: str) -> re.Match | None:
    match = _PERSON_FILE_RE.match((name or "").strip())
    if match is None:
        return None
    topic = match.group("topic")
    if topic and topic != topic.lower():
        return None
    return match


def is_person_file(name: str) -> bool:
    """是否是这个人的档案：主档案或主题档案（文件名与类型必须一致）。"""
    return _person_match(name) is not None


def is_primary_person_file(name: str) -> bool:
    """是否主档案 user-<平台ID>.md；只有主档案会被强制召回。"""
    match = _person_match(name)
    return match is not None and not match.group("topic")


def person_id(name: str) -> str:
    """合规人物档案文件名里的平台 ID；不是人物档案返回空串。"""
    match = _person_match(name)
    return match.group("id") if match else ""


def person_owner(name: str) -> str:
    """文件名声称属于哪个平台 ID；不合规的 user- 写法也算。

    给所有权校验用：`user-<ID>-<含大写主题>.md` 这类不合规的名字已经在
    写入时被拒绝，但磁盘上如果已经有这种文件，也不能因为命名不合规就
    变成谁都能改的普通笔记。
    """
    match = _PERSON_OWNER_RE.match((name or "").strip())
    return match.group("id") if match else ""


def effective_type(name: str, mem_type: str = "") -> str:
    """文件实际按哪种类型对待（PLAN 3.10.1、3.10.2）。

    日记按类型或文件名判定；人物档案由文件名决定（主档案与主题档案都算
    这个人）；约定认 type=agreement；其余一律按笔记处理，包括文件里出现
    的不认识类型（旧版本的类型名、手改错的类型），不报错。
    """
    raw = (mem_type or "").strip().lower()
    # 人物档案由文件名决定，优先于 frontmatter 里写的类型（当且仅当）
    if is_person_file(name):
        return PERSON_TYPE
    if journal.is_journal(name, raw):
        return journal.JOURNAL_TYPE
    if raw == AGREEMENT_TYPE:
        return AGREEMENT_TYPE
    return NOTE_TYPE


def person_type_problem(
    name: str, mem_type: str, *, previous_type: str | None = None
) -> str:
    """人物档案的"类型与文件名必须对上"校验；对不上时返回回执说明。

    type=person 只允许主档案与主题档案；人物档案的文件名也只允许
    type=person。两边对不上的写入一律拒绝（PLAN 3.10.2）。

    previous_type 是这个文件在磁盘上已有的类型（没有这个文件时为 None）。
    管理页的原文保存如果原样保留了旧版本写的、现在已经不认识的类型
    （比如 user），就不算一次新的不匹配写入：否则旧人物档案在原文
    编辑器里永远保存不了。类型改了或者旧类型本身是认识的，照样拒绝。
    """
    filename_is_person = is_person_file(name)
    if not filename_is_person and _PERSON_OWNER_RE.match((name or "").strip()):
        # 形似人物档案但命名不合规：任何类型都不允许写，免得它落成一份
        # 不受"本人或管理员"保护的普通笔记
        return (
            "人物档案的文件名不符合规定：以 user- 开头的档案必须是 "
            "user-<平台ID>.md（主档案）或 user-<平台ID>-<主题>.md"
            "（主题只用小写英文、数字和连字符）；类型和文件名必须对上"
        )
    type_is_person = (mem_type or "").strip().lower() == PERSON_TYPE
    if type_is_person == filename_is_person:
        return ""
    incoming = (mem_type or "").strip().lower()
    if (
        previous_type is not None
        and incoming == previous_type.strip().lower()
        and incoming not in MEMORY_TYPES
        and is_person_file(name)
    ):
        return ""
    return (
        "人物档案的类型和文件名必须对上：type=person 只能用于 "
        "user-<平台ID>.md（主档案）或 user-<平台ID>-<主题>.md（主题档案，"
        "主题只用小写英文、数字和连字符）；这两个文件名也只能写 type=person"
    )


def set_memory_type(content: str, mem_type: str) -> str:
    """把 frontmatter 的类型改成指定值；没有 frontmatter 时原样返回。

    self.md 的类型固定为 note（PLAN 3.13.4）：不管写入来自工具、迁移还是
    管理页的旧文件，落盘前统一改回 note。先去掉顶层与 metadata 下的旧
    type，再写一个 metadata.type；description、来源记录等其余字段原样保留。
    """
    if _FRONTMATTER_RE.match(content or "") is None:
        return content
    content = strip_frontmatter_type(content)
    match = _FRONTMATTER_RE.match(content or "")
    if match is None:
        return content
    head = _rewrite_metadata(match.group(1), {"type": (mem_type or "").strip()})
    return content[: match.start(1)] + head + content[match.end(1):]


def strip_frontmatter_type(content: str) -> str:
    """去掉 frontmatter 里的 type 键（顶层或 metadata 下一级）；没有时原样返回。

    只删真正的键行：description 这类块标量（`description: |`）里缩进更深
    的正文即使以 `type:` 开头也原样保留，否则保存留言板原文时会静默
    丢掉描述的一部分。
    """
    match = _FRONTMATTER_RE.match(content or "")
    if match is None:
        return content
    inner = match.group(1)
    kept: list[str] = []
    block_indent: int | None = None
    for line in inner.splitlines(keepends=True):
        stripped = line.strip()
        indent = _indent(line)
        if block_indent is not None:
            # 块标量的续行：空行或缩进更深，全部原样保留
            if not stripped or indent > block_indent:
                kept.append(line)
                continue
            block_indent = None
        key, sep, value = line.partition(":")
        if sep and key.strip().lower() == "type":
            continue
        if sep and _BLOCK_SCALAR_RE.match(value.strip()):
            block_indent = indent
        kept.append(line)
    cleaned = "".join(kept)
    if cleaned == inner:
        return content
    # inner 不含闭合 --- 前的那个 \n；最后一行被删掉时，上一行的换行会
    # 与闭合行的 \n 叠成空行，这里去掉多出来的那一个 \n（CRLF 保留 \r）。
    if cleaned.endswith("\n"):
        cleaned = cleaned[:-1]
    return content[: match.start(1)] + cleaned + content[match.end(1):]


class MemoryStore:
    """三层作用域的记忆库根：board（留言板）、notebook（每个平台的小本本）、
    whisper（每段对话的悄悄话）。作用域目录按需创建、ScopeStore 按键缓存。"""

    def __init__(
        self,
        base_dir: Path,
        history_keep_days: int = history.DEFAULT_KEEP_DAYS,
        trash_keep_days: int = history.DEFAULT_KEEP_DAYS,
    ):
        self.base_dir = base_dir
        self._scopes: dict[Path, ScopeStore] = {}
        # 作用域对象可能同时被事件循环、WebUI 线程与保留期清理线程取用；
        # 同一目录只能有一个 ScopeStore（串行写入的锁挂在它上面）
        self._scopes_lock = threading.RLock()
        self.history_keep_days = max(0, int(history_keep_days))
        self.trash_keep_days = max(0, int(trash_keep_days))

    def set_retention(self, history_keep_days: int, trash_keep_days: int) -> None:
        """更新保留期配置，已缓存的作用域一并生效。"""
        try:
            self.history_keep_days = max(0, int(history_keep_days))
            self.trash_keep_days = max(0, int(trash_keep_days))
        except (TypeError, ValueError):
            return
        with self._scopes_lock:
            stores = list(self._scopes.values())
        for store in stores:
            store.set_retention(self.history_keep_days, self.trash_keep_days)

    def _scope_label(self, path: Path) -> str:
        try:
            rel = path.relative_to(self.base_dir.resolve())
        except ValueError:
            return path.name
        return "-".join(rel.parts) or path.name

    def _scope(self, path: Path, layer: str = "") -> ScopeStore:
        path = path.resolve()
        with self._scopes_lock:
            store = self._scopes.get(path)
            if store is None:
                store = ScopeStore(
                    path,
                    scope_label=self._scope_label(path),
                    scopes_trash_dir=self.base_dir / history.SCOPE_TRASH_DIRNAME,
                    layer=layer,
                )
                store.set_retention(self.history_keep_days, self.trash_keep_days)
                self._scopes[path] = store
        return store

    def board_scope(self) -> ScopeStore:
        """留言板：整个 AstrBot 共用一份，所有机器人的所有会话都能读。"""
        return self._scope(self.base_dir / SCOPE_BOARD, SCOPE_BOARD)

    def notebook_scope(self, platform: str) -> ScopeStore:
        """某个平台（机器人）的小本本：这台机器人的所有群聊和私聊共享。

        按平台分目录是因为不同平台的数字 ID 可能撞号。
        """
        return self._scope(
            self.base_dir / SCOPE_NOTEBOOK / safe_key(platform or "unknown"),
            SCOPE_NOTEBOOK,
        )

    def notebook_scope_by_key(self, key: str) -> ScopeStore | None:
        """按目录名取小本本；目录名不合法返回 None。"""
        if not is_scope_key(key):
            return None
        return self._scope(self.base_dir / SCOPE_NOTEBOOK / key, SCOPE_NOTEBOOK)

    def notebook_keys(self) -> list[str]:
        """磁盘上已有小本本的平台目录名。"""
        return self._subdirs(SCOPE_NOTEBOOK)

    def whisper_scope(self, session_key: str) -> ScopeStore:
        """一段对话的悄悄话：私聊就是机器人和这个人，群聊就是这个群。"""
        return self._scope(
            self.base_dir / SCOPE_WHISPER / safe_key(session_key), SCOPE_WHISPER
        )

    def whisper_scope_by_key(self, key: str) -> ScopeStore | None:
        """按会话目录名取悄悄话；目录名不合法返回 None。"""
        if not is_scope_key(key):
            return None
        return self._scope(self.base_dir / SCOPE_WHISPER / key, SCOPE_WHISPER)

    def whisper_keys(self) -> list[str]:
        """磁盘上已有悄悄话的会话（目录名）。"""
        return self._subdirs(SCOPE_WHISPER)

    def _subdirs(self, layer: str) -> list[str]:
        root = self.base_dir / layer
        if not root.is_dir():
            return []
        return sorted(
            p.name for p in root.iterdir() if p.is_dir() and is_scope_key(p.name)
        )

    def remove_index_copies(self) -> int:
        """删掉各层回收站里旧版本留下的 MEMORY.md 副本，返回份数。

        插件加载时调用（PLAN 3.12.3）；扫的是 board 与小本本、悄悄话三类
        作用域目录下的 .trash，不认识或名字不合法的目录不碰。
        """
        removed = 0
        for store in self.scopes_for_cleanup():
            removed += store.remove_index_copies()
        return removed

    def scopes_for_cleanup(self) -> list[ScopeStore]:
        """参与保留期清理的作用域；应在事件循环里取好再进工作线程。"""
        stores = [self.board_scope()]
        for key in self.notebook_keys():
            store = self.notebook_scope_by_key(key)
            if store is not None:
                stores.append(store)
        for key in self.whisper_keys():
            store = self.whisper_scope_by_key(key)
            if store is not None:
                stores.append(store)
        return stores

    def cleanup_history(
        self,
        now: float | None = None,
        scopes: list[ScopeStore] | None = None,
    ) -> dict[str, dict[str, int]]:
        """按保留期清理各作用域的历史与回收站（同步方法，放进线程执行）。

        scopes 由调用方在事件循环里用 scopes_for_cleanup() 取好；不传时
        在这里现取（_scope 有锁，也不会产生同一目录的两个实例）。
        """
        now = time.time() if now is None else now
        stores = self.scopes_for_cleanup() if scopes is None else list(scopes)
        result: dict[str, dict[str, int]] = {}
        for store in stores:
            removed = store.cleanup_history(now)
            if removed:
                result[str(store.root)] = removed
        # 整作用域归档（.trash-scopes）同样是删除后的字节，按回收站保留期清理
        archives = history.cleanup_scope_archives(
            self.base_dir / history.SCOPE_TRASH_DIRNAME,
            self.trash_keep_days,
            now,
        )
        if archives:
            result[str(self.base_dir / history.SCOPE_TRASH_DIRNAME)] = {
                "archives": archives
            }
        return result


def is_scope_key(key: str) -> bool:
    """目录名是否是合法的作用域键（小本本的平台目录 / 悄悄话的会话目录）。"""
    return bool(key) and bool(_SCOPE_KEY_RE.match(key))
