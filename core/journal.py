"""journal 日记：类型判定、按日分篇命名、索引折叠与拆分。

日记按日历日期写，一天一篇（PLAN 3.13.5，时区沿用 3.9.2 第 1 条）：

- 当天还没有日记就新开一篇 ``journal-<日期>.md``；
- 当天这一篇超过 3000 字时另开一篇，文件名按开篇时的时段加后缀：
  ``-morning``（6–12 点）、``-afternoon``（12–18 点）、``-evening``
  （18–24 点）、``-night``（0–6 点）；
- 同一时段又写满，再加序号：``journal-<日期>-morning-2.md``。

日记在索引里不占单独一行：非日记行保持原顺序，日记折叠成索引末尾的一
个块——最近两篇各占一行，再加一行汇总。注入通道超出 200 行 / 25KB 时
日记块整块最先让位（见 core/index_view.py），不显示半截日记目录。

判定规则（任一成立即为日记）：
- frontmatter 的 type 是 journal；
- 文件名以 journal-<YYYY-MM-DD> 开头。

日记不参与关键词召回、身份必选，也不占单独的索引行；需要时按日期用
memory_read 读取，或用 memory_search 搜索。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, tzinfo

JOURNAL_TYPE = "journal"
# 索引里保留最近几篇日记各占一行；其余只进汇总
RECENT_ENTRIES = 2

JOURNAL_DATE_RE = re.compile(r"^journal-(\d{4}-\d{2}-\d{2})")
_DAY_HEADING_RE = re.compile(
    r"^##\s+(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+.*)?$"
)
# ``` / ~~~ 围栏代码块；里面的日期标题不是日记分界
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
# 一天之内的发文时段：night 0–6、morning 6–12、afternoon 12–18、evening 18–24
PERIODS = (
    ("night", 0, 6),
    ("morning", 6, 12),
    ("afternoon", 12, 18),
    ("evening", 18, 24),
)
_PERIOD_ORDER = {name: index for index, (name, _start, _end) in enumerate(PERIODS)}
# 当天的分篇文件名：journal-<日期>[-<时段>[-<序号>]]
_DAILY_NAME_RE = re.compile(
    r"^journal-(?P<date>\d{4}-\d{2}-\d{2})"
    r"(?:-(?P<period>night|morning|afternoon|evening)"
    r"(?:-(?P<serial>\d+))?"
    r"|-(?P<legacy_serial>\d+))?\.md$",
    re.I,
)
_TARGET_RE = re.compile(r"\]\(([^()\s]+\.md)\)")
_SUMMARY_PREFIX = "- 日记共 "
_SUMMARY_MARK = "不自动召回"


@dataclass(frozen=True)
class JournalEntry:
    """一篇日记在索引折叠时需要的头信息。"""

    name: str
    description: str = ""
    # 文件名里的日期（YYYY-MM-DD）；没有日期规则时由 updated 推算
    date: str = ""
    # 没有日期时按最近修改排序
    updated: float = 0.0
    # 这篇日记覆盖的日期范围（最早的 ## 日期小标题 ~ 最晚的日期）
    start_date: str = ""
    end_date: str = ""


def is_journal_name(name: str) -> bool:
    """文件名是否符合日记规则（不看 frontmatter）。"""
    return bool(JOURNAL_DATE_RE.match(name or ""))


def is_journal(name: str, mem_type: str = "") -> bool:
    """是否为日记：frontmatter 类型或文件名任一命中即可。"""
    return (
        (mem_type or "").strip().lower() == JOURNAL_TYPE
        or is_journal_name(name)
    )


def journal_date(name: str) -> str:
    """从日记文件名取出日期；不是日期命名的日记返回空串。"""
    match = JOURNAL_DATE_RE.match(name or "")
    return match.group(1) if match else ""


def daily_name(date: str) -> str:
    """一天的第一篇日记文件名：journal-<日期>.md。"""
    return f"journal-{date}.md"


def period_of(now: float, tz: tzinfo | None = None) -> str:
    """开篇时的时段名；tz 为 None 时用本机时区（与插件其他日期逻辑一致）。"""
    hour = datetime.fromtimestamp(now, tz).hour
    for name, start, end in PERIODS:
        if start <= hour < end:
            return name
    return "night"


def same_day_serial(name: str) -> int | None:
    """同日分篇的旧序号：base 为 0，journal-<日期>-N.md 为 N。

    按时段分篇的 journal-<日期>-morning(-N).md 不属于旧序号，返回 None。
    拆分脚本用它把旧版同一天写满留下的多篇合并回 base。
    """
    match = _DAILY_NAME_RE.match(name or "")
    if match is None or match.group("period"):
        return None
    if match.group("legacy_serial"):
        return int(match.group("legacy_serial"))
    return 0


def journal_order(name: str) -> tuple[int, int, str]:
    """当天几篇日记的先后顺序：无后缀 → 旧版数字后缀 → 各时段及序号。

    整理记忆会重写旧日记、刷新 updated，所以当天该接着哪一篇写不能看
    mtime，只能按文件名里记录的“开篇先后”判断。
    """
    match = _DAILY_NAME_RE.match(name or "")
    if match is None:
        return (0, 0, name or "")
    if match.group("legacy_serial"):
        return (1, int(match.group("legacy_serial")), name)
    if not match.group("period"):
        return (0, 0, name)
    order = 2 + _PERIOD_ORDER.get(match.group("period").lower(), len(PERIODS))
    return (order, int(match.group("serial") or 1), name)


def next_daily_name(
    date: str,
    now: float,
    tz: tzinfo | None = None,
    existing: set[str] | None = None,
) -> str:
    """当天需要另开一篇时的文件名。

    当天还没有日记时用无后缀的 ``journal-<日期>.md``；已经有这一篇时按
    开篇时的时段加后缀，同一时段已有文件就依次加 -2、-3…。
    """
    names = {str(name).lower() for name in (existing or set())}
    base = f"journal-{date}"
    if f"{base}.md" not in names:
        return f"{base}.md"
    prefix = f"{base}-{period_of(now, tz)}"
    candidate = f"{prefix}.md"
    if candidate not in names:
        return candidate
    serial = 2
    while f"{prefix}-{serial}.md" in names:
        serial += 1
    return f"{prefix}-{serial}.md"


def _day_headings(text: str) -> list[tuple[str, int, int]]:
    """正文里的日期小标题：返回 [(规范日期, 标题起始, 标题行结束), …]。

    跳过 ``` / ~~~ 围栏代码块里的行；日期允许不补零（2026-11-2）和
    标题后带说明（## 2026-11-02 晴），返回的日期统一补成 YYYY-MM-DD。
    """
    result: list[tuple[str, int, int]] = []
    offset = 0
    fence = ""
    for line in (text or "").splitlines(keepends=True):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)[0]
            if not fence:
                fence = marker
            elif fence[0] == marker:
                fence = ""
            offset += len(line)
            continue
        if not fence:
            match = _DAY_HEADING_RE.match(line.rstrip("\r\n"))
            if match:
                year, month, day = match.groups()
                date = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
                result.append((date, offset, offset + len(line)))
        offset += len(line)
    return result


def heading_dates(text: str) -> list[str]:
    """正文里的 `## YYYY-MM-DD` 小标题日期（去重保序，跳过代码块）。"""
    dates: list[str] = []
    for date, _start, _end in _day_headings(text):
        if date not in dates:
            dates.append(date)
    return dates


def split_days(text: str) -> tuple[str, list[tuple[str, str]]]:
    """把多天混写的日记正文按日期小标题切开。

    返回 ``(第一个日期标题之前的正文, [(日期, 该日正文), …])``。每天的
    正文从日期标题行开始，到下一个日期标题为止，原文措辞与段落顺序
    不变；标题行里的说明（如“## 2026-11-02 晴”）保留。代码块里的日期
    行不算分界；同一天出现多个标题时合并到第一次出现的位置，只保留
    第一个标题行。没有日期标题时返回 (整段正文, [])。
    """
    body = text or ""
    matches = _day_headings(body)
    if not matches:
        return body.strip("\n"), []
    preamble = body[: matches[0][1]].strip("\n")
    sections: list[tuple[str, str]] = []
    slot_by_date: dict[str, int] = {}
    for position, (date, start, line_end) in enumerate(matches):
        end = matches[position + 1][1] if position + 1 < len(matches) else len(body)
        heading = body[start:line_end].strip("\r\n")
        content = body[line_end:end].strip("\n")
        if date in slot_by_date:
            slot = slot_by_date[date]
            old_date, old_piece = sections[slot]
            if content:
                sections[slot] = (old_date, f"{old_piece}\n\n{content}")
            continue
        slot_by_date[date] = len(sections)
        sections.append(
            (date, f"{heading}\n\n{content}" if content else heading)
        )
    return preamble, sections


def entry_span(name: str, text: str, updated: float) -> tuple[str, str]:
    """一篇日记的日期范围。

    按日分篇后每篇只记一天；旧的多天混写日记在正文里带多个日期小标题，
    索引里显示最早的标题到最晚的标题。完全没有日期时退回文件名日期与
    最近修改时间，避免整理类文件在汇总里没有日期可写。
    """
    dates = heading_dates(text)
    file_date = journal_date(name)
    dated = [date for date in (file_date, *dates) if date]
    if dated:
        return min(dated), max(dated)
    fallback = file_date or _updated_date(updated)
    return fallback, fallback


def _updated_date(updated: float) -> str:
    if updated <= 0:
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(updated))


def _entry_span(entry: JournalEntry) -> tuple[str, str]:
    start = entry.start_date or entry.date or journal_date(entry.name)
    end = entry.end_date or entry.date or _updated_date(entry.updated)
    if not start:
        start = end
    if not end:
        end = start
    if start and end and end < start:
        end = start
    return start, end


def _span_label(start: str, end: str) -> str:
    if not start:
        return ""
    if not end or end == start:
        return f"（{start}）"
    return f"（{start} ~ {end}）"


def _index_line(entry: JournalEntry) -> str:
    # 标准索引行的清洗与格式化在 memstore；这里延迟导入避免循环依赖。
    from .memstore import format_index_line

    line = format_index_line(entry.name, entry.description)
    start, end = _entry_span(entry)
    return line + _span_label(start, end)


def _entry_date(entry: JournalEntry) -> str:
    """日记的最近日期；用于"最近两篇"排序的次键。"""
    _, end = _entry_span(entry)
    return end


def _summary_line(entries: list[JournalEntry]) -> str:
    spans = [_entry_span(entry) for entry in entries]
    starts = sorted(start for start, _ in spans if start)
    ends = sorted(end for _, end in spans if end)
    if not starts or not ends:
        span = ""
    elif starts[0] == ends[-1]:
        span = f"（{starts[0]}）"
    else:
        span = f"（{starts[0]} ~ {ends[-1]}）"
    return (
        f"{_SUMMARY_PREFIX}{len(entries)} 篇{span}，不自动召回；"
        "按日期用 memory_read 读日记文件，或用 memory_search 搜"
    )


def build_block(entries: list[JournalEntry]) -> list[str]:
    """索引末尾的日记块：最近两篇各一行，再加一行汇总；没有日记返回空列表。"""
    if not entries:
        return []
    ordered = sorted(
        entries,
        # 最近 = 最近一次写入；文件名日期只做次排序键与汇总区间，
        # 这样 type: journal 但文件名不带日期的日记也能排进最近两篇。
        key=lambda entry: (entry.updated, _entry_date(entry), entry.name),
        reverse=True,
    )
    lines = [_index_line(entry) for entry in ordered[:RECENT_ENTRIES]]
    lines.append(_summary_line(entries))
    return lines


def is_summary_line(line: str) -> bool:
    return line.startswith(_SUMMARY_PREFIX) and _SUMMARY_MARK in line


_SUMMARY_COUNT_RE = re.compile(r"^- 日记共 (\d+) 篇")


def summary_count(line: str) -> int:
    """日记块汇总行里的日记篇数；不是汇总行返回 0。"""
    match = _SUMMARY_COUNT_RE.match(line or "")
    return int(match.group(1)) if match else 0


def _is_entry_line(line: str, journal_files: set[str] | None = None) -> bool:
    match = _TARGET_RE.search(line)
    target = match.group(1) if match else ""
    return is_journal_name(target) or bool(journal_files and target in journal_files)


def split_index(
    lines: list[str], journal_files: set[str] | None = None
) -> tuple[list[str], list[str]]:
    """把索引行拆成（非日记行, 日记行）；两边都保持原顺序。

    journal_files 是当前在册日记的文件名集合，用来识别以 type: journal
    标注、但文件名不带日期的日记；文件名符合日期规则的也一并认出来。
    """
    names = journal_files or set()
    kept: list[str] = []
    removed: list[str] = []
    for line in lines:
        match = _TARGET_RE.search(line)
        target = match.group(1) if match else ""
        if is_summary_line(line) or target in names or is_journal_name(target):
            removed.append(line)
        else:
            kept.append(line)
    return kept, removed


def fold_index(lines: list[str], entries: list[JournalEntry]) -> list[str]:
    """把索引里的日记行收拢到末尾：非日记行原样保序，日记块重新生成。

    每次索引同步都调用它，把散落在索引里的日记行收拢到末尾，重复调用
    结果不变。
    """
    kept, _ = split_index(lines, {entry.name for entry in entries})
    return kept + build_block(entries)


def block_span(
    lines: list[str], journal_files: set[str] | None = None
) -> tuple[int, int] | None:
    """索引里日记块的范围 (起始行, 汇总行)；找不到完整日记块时返回 None。

    从最后一条汇总行往前认块：末尾的空行，以及汇总行之后手工加的行
    （WebUI 编辑器允许，注入侧 index_view._journal_span 同样认可），都
    不影响识别。供截断与索引体检使用：日记块要么完整显示，要么整块让位。
    journal_files 是当前在册日记的文件名集合，用来认出以 type: journal
    标注、文件名不带日期的日记；不传时只按日期文件名识别。
    """
    end = None
    for index in range(len(lines) - 1, -1, -1):
        if is_summary_line(lines[index]):
            end = index
            break
    if end is None:
        return None
    start = end
    while start > 0 and _is_entry_line(lines[start - 1], journal_files):
        start -= 1
    return start, end
