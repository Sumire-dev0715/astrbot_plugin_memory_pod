"""修日记落错篇的历史数据。

背景：旧版 write_journal 按 frontmatter 的 updated 选“最近一篇”，整理记忆重写
旧日记会把 updated 刷成当前时间，后续流水就一直追加到那一篇里。代码已改成按
日记记录的日期选（core/journal.py 的 content_date），这个脚本收拾已经写错的数据：

1. 日记里日期晚于本篇文件名日期的小节（例如 journal-2026-10-29.md 里的
   ## 2026-11-12），搬到 journal-<该日期>.md；
2. 临时存成笔记的 log-<日期>.md（type: note），把正文并进 journal-<日期>.md，
   然后把这份笔记移进回收站。

默认只打印计划，加 --apply 才真正写入。所有写入都走 ScopeStore，照常留历史、
进回收站、同步索引。只输出文件名、日期和字数，不打印任何记忆内容。

用法：
    python scripts/repair_journals.py --data-dir <插件数据目录>
    python scripts/repair_journals.py --data-dir <插件数据目录> --apply
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import journal, memstore  # noqa: E402

HEADING_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*$", re.M)
LOG_NAME_RE = re.compile(r"^log-(\d{4}-\d{2}-\d{2})\.md$", re.I)
ACTOR = "repair"


def _sections(body: str) -> list[tuple[str, str]]:
    """把正文切成 (小节标题, 整段原文)；第一段标题为空，是从开头到第一个小标题的内容。"""
    matches = list(HEADING_RE.finditer(body))
    parts: list[tuple[str, str]] = []
    if not matches:
        return [("", body)]
    if body[: matches[0].start()].strip():
        parts.append(("", body[: matches[0].start()]))
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        parts.append((match.group(0), body[match.start() : end]))
    return parts


def _scopes(data_dir: Path) -> list[tuple[str, memstore.ScopeStore]]:
    base = data_dir / "memories"
    found: list[tuple[str, memstore.ScopeStore]] = []
    if (base / memstore.SCOPE_BOARD).is_dir():
        found.append(("board", memstore.ScopeStore(base / memstore.SCOPE_BOARD)))
    for layer in (memstore.SCOPE_NOTEBOOK, memstore.SCOPE_WHISPER):
        root = base / layer
        if not root.is_dir():
            continue
        for sub in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            found.append((f"{layer}/{sub.name}", memstore.ScopeStore(sub)))
    return found


async def _target_for(store: memstore.ScopeStore, day: str) -> str:
    name = f"journal-{day}.md"
    for index in range(1, 100):
        candidate = name if index == 1 else f"journal-{day}-{index}.md"
        if not store.exists(candidate):
            return candidate
    return name


async def repair(store: memstore.ScopeStore, apply: bool, log) -> tuple[int, int]:
    moves = 0
    merges = 0
    files = store.list_files()
    docs: dict[str, tuple[memstore.MemoryDoc, str, str]] = {}
    for name in files:
        content = await store.read(name)
        if content is None:
            continue
        doc = memstore.parse_memory(content)
        is_journal = journal.is_journal(name, doc.type)
        day = journal.content_date(name, doc.body) if is_journal else ""
        docs[name] = (doc, content, day)

    # 日记本来就跨天续写（3.8.3），所以“小标题日期比文件名新”是正常的。
    # 只有比其它所有日记的内容日期都新、却落在旧文件里的小节，才是按 updated
    # 选篇时写错的数据。
    for name, (doc, _content, day) in docs.items():
        if not day:
            continue
        others_max = max(
            (other_day for other_name, (_d, _c, other_day) in docs.items() if other_name != name and other_day),
            default="",
        )
        body = doc.body
        for heading, text in _sections(body):
            section_day = heading[len("## ") :].strip() if heading else ""
            if not section_day or section_day <= others_max:
                continue
            target = await _target_for(store, section_day)
            chars = len(text.strip())
            log(
                f"  把 {name} 里的 ## {section_day}（{chars} 字）搬到 {target}"
                + ("" if store.exists(target) else "（新建）")
            )
            if apply:
                existing = await store.read(target)
                if existing is None:
                    new_body = f"## {section_day}\n\n{text.strip()}"
                    report = await store.write(
                        target,
                        memstore.compose_memory(
                            target[: -len(memstore.MEMORY_FILE_SUFFIX)],
                            f"{section_day} 的日记",
                            journal.JOURNAL_TYPE,
                            new_body,
                            source=doc.source,
                        ),
                        actor=ACTOR,
                        source=doc.source,
                    )
                else:
                    target_body = memstore.parse_memory(existing).body
                    block = (
                        f"\n\n{text.strip()}"
                        if journal.last_heading_date(target_body) == section_day
                        else f"\n\n## {section_day}\n\n{text.strip()}"
                    )
                    report = await store.edit(target, "", block, mode="append", actor=ACTOR, source=doc.source)
                if not report.ok:
                    log(f"    失败：{report.message}")
                    continue
                cleared = await store.edit(name, text, "", actor=ACTOR, source=doc.source)
                if not cleared.ok:
                    log(f"    已写入 {target}，但清理原小节失败：{cleared.message}")
            moves += 1

    for name in files:
        entry = docs.get(name)
        if entry is None:
            continue
        doc = entry[0]
        match = LOG_NAME_RE.match(name)
        if not match or (doc.type or "").strip().lower() == journal.JOURNAL_TYPE:
            continue
        body = doc.body
        day = match.group(1)
        target = await _target_for(store, day)
        chars = len(body.strip())
        log(f"  把 {name}（笔记，{chars} 字）并进 {target}" + ("" if store.exists(target) else "（新建）"))
        if apply:
            existing = await store.read(target)
            if existing is None:
                report = await store.write(
                    target,
                    memstore.compose_memory(
                        target[: -len(memstore.MEMORY_FILE_SUFFIX)],
                        f"{day} 的日记",
                        journal.JOURNAL_TYPE,
                        f"## {day}\n\n{body.strip()}",
                        source=doc.source,
                    ),
                    actor=ACTOR,
                    source=doc.source,
                )
            else:
                report = await store.edit(
                    target, "", f"\n\n{body.strip()}", mode="append", actor=ACTOR, source=doc.source
                )
            if not report.ok:
                log(f"    失败：{report.message}")
                continue
            removed = await store.delete(name, actor=ACTOR, reason="并入日记")
            if not removed.ok:
                log(f"    已并入 {target}，但删除 {name} 失败：{removed.message}")
        merges += 1
    return moves, merges


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="修日记落错篇的历史数据")
    parser.add_argument("--data-dir", required=True, help="插件数据目录，例如 data/plugin_data/astrbot_plugin_memory_pod")
    parser.add_argument("--apply", action="store_true", help="真正写入；不加时只打印计划")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).expanduser()
    if not (data_dir / "memories").is_dir():
        print(f"找不到记忆目录：{data_dir / 'memories'}", file=sys.stderr)
        return 2

    mode = "写入" if args.apply else "预览（加 --apply 才写入）"
    print(f"{mode}：{data_dir}")
    total_moves = 0
    total_merges = 0
    for label, store in _scopes(data_dir):
        lines: list[str] = []
        moves, merges = await repair(store, args.apply, lines.append)
        if lines:
            print(f"{label}：")
            for line in lines:
                print(line)
        total_moves += moves
        total_merges += merges
    print(f"共 {total_moves} 个小节需要搬到对应日期的日记，{total_merges} 份临时笔记需要并入。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
