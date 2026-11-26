"""把多天混写的日记按日期拆成单日文件（PLAN 3.13.5）。

旧版本会把每天写进最近一篇日记，结果一篇文件里出现多个
``## YYYY-MM-DD`` 小标题。这个脚本把它们拆成一天一篇
``journal-<日期>.md``，正文措辞与段落顺序不变：

- 第一个日期标题之前的正文无法判断属于哪一天，原样并进最早那天的文件；
- 目标文件已经存在（同一天已经有单日日记）时整篇跳过，不覆盖；
- 原文件在写入成功后移进回收站（``.trash/``），可以恢复。

只处理小本本和悄悄话里的日记文件，不碰留言板。默认只试运行，打印每个
作用域会拆哪些文件、拆成几天；加 ``--apply`` 才真正写入。脚本只输出
文件名、日期和字数，不打印任何记忆正文。

用法：
    python scripts/split_journal_by_day.py --data-dir <插件数据目录>
    python scripts/split_journal_by_day.py --data-dir <插件数据目录> --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import journal, memstore  # noqa: E402

ACTOR = "split-journal"
REASON = "按日期拆分日记（PLAN 3.13.5）"


def _day_content(doc: memstore.MemoryDoc, date: str, body: str) -> str:
    """用原文件的戳拼出一篇单日日记；正文只加日期标题，不改措辞。"""
    return memstore.compose_memory(
        f"journal-{date}",
        f"{date} 的日记",
        journal.JOURNAL_TYPE,
        body,
        created=doc.created,
        updated=doc.updated,
        source=doc.source,
        origin=doc.origin,
    )


def _scope_targets(store_root: memstore.MemoryStore):
    """磁盘上已有的小本本与悄悄话作用域。"""
    targets: list[tuple[str, memstore.ScopeStore]] = []
    for key in store_root.notebook_keys():
        store = store_root.notebook_scope_by_key(key)
        if store is not None:
            targets.append((f"{memstore.SCOPE_NOTEBOOK}/{key}", store))
    for key in store_root.whisper_keys():
        store = store_root.whisper_scope_by_key(key)
        if store is not None:
            targets.append((f"{memstore.SCOPE_WHISPER}/{key}", store))
    return targets


async def split_scope(
    store: memstore.ScopeStore,
    label: str,
    *,
    apply: bool,
    log,
) -> int:
    """处理一个作用域；返回错误数（0 表示全部可拆分）。"""
    files = store.list_files()
    existing = {name.lower(): name for name in files}
    errors = 0
    for name in files:
        content = await store.read(name)
        if content is None:
            log(f"{label}: 读不出 {name}，跳过")
            errors += 1
            continue
        doc = memstore.parse_memory(content)
        if not journal.is_journal(name, doc.type):
            continue
        preamble, sections = journal.split_days(doc.body)
        if len(sections) < 2:
            continue
        dates = [date for date, _body in sections]
        if preamble:
            first_date, first_body = sections[0]
            heading, _sep, rest = first_body.partition("\n")
            merged = f"{heading}\n\n{preamble}"
            if rest.strip():
                merged += f"\n\n{rest.strip()}"
            sections[0] = (first_date, merged)
        targets = [
            (journal.daily_name(date), _day_content(doc, date, body))
            for date, body in sections
        ]
        source_key = name.lower()
        conflicts = sorted(
            {
                existing[target.lower()]
                for target, _body in targets
                if target.lower() in existing and target.lower() != source_key
            }
        )
        span = f"{dates[0]} ~ {dates[-1]}" if dates[0] != dates[-1] else dates[0]
        detail = (
            f"{label}: {name}（{len(dates)} 天：{span}，{len(doc.body)} 字）"
            f" -> {len(targets)} 个单日文件"
        )
        if preamble:
            detail += f"；开头 {len(preamble)} 字并入 {dates[0]}"
        if conflicts:
            log(detail + f"；跳过：目标已存在 {('、'.join(conflicts))}")
            errors += 1
            continue
        log(detail)
        if not apply:
            continue
        # 目标文件里与原名相同的一篇要等原文件进回收站之后再写，其余先写；
        # 任何一篇失败都不动原文件，避免丢内容。
        write_errors = 0
        for target, body in targets:
            if target.lower() == source_key:
                continue
            report = await store.write(
                target, body, actor=ACTOR, previous=content
            )
            if report.ok:
                log(f"{label}: 已写入 {target}")
            else:
                write_errors += 1
                log(f"{label}: 写入 {target} 失败：{report.message}")
        if write_errors:
            errors += write_errors
            continue
        same_name = next(
            (
                (target, body)
                for target, body in targets
                if target.lower() == source_key
            ),
            None,
        )
        if same_name is not None:
            removed = await store.delete(name, actor=ACTOR, reason=REASON)
            if not removed.ok:
                log(f"{label}: 移走 {name} 失败：{removed.message}")
                errors += 1
                continue
            log(f"{label}: 已把 {name} 的旧版移进回收站")
            target, body = same_name
            report = await store.write(
                target, body, actor=ACTOR, previous=content
            )
            if report.ok:
                log(f"{label}: 已写入 {target}")
            else:
                errors += 1
                log(f"{label}: 写入 {target} 失败：{report.message}")
        else:
            removed = await store.delete(name, actor=ACTOR, reason=REASON)
            if removed.ok:
                log(f"{label}: 已把 {name} 移进回收站")
            else:
                errors += 1
                log(f"{label}: 移走 {name} 失败：{removed.message}")
    return errors


async def run(data_dir: Path, apply: bool, log=print) -> int:
    """脚本入口；返回进程退出码，0 表示全部成功（试运行也算成功）。"""
    base = Path(data_dir) / "memories"
    if not base.is_dir():
        log(f"没有找到记忆目录：{base}")
        return 1
    store_root = memstore.MemoryStore(base)
    targets = _scope_targets(store_root)
    if not targets:
        log(f"没有找到小本本或悄悄话目录：{base}")
        return 1
    errors = 0
    for label, store in targets:
        try:
            errors += await split_scope(
                store, label, apply=apply, log=log
            )
        except Exception as exc:  # noqa: BLE001 - 单个作用域失败不拖垮整次迁移
            errors += 1
            log(f"{label}: 拆分失败（{type(exc).__name__}）")
    if not apply:
        log("试运行结束，未写入；加 --apply 才会拆分并移走原文件")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把多天混写的日记按日期拆成单日文件（默认只试运行）"
    )
    parser.add_argument(
        "--data-dir", required=True, help="插件数据目录（含 memories/）"
    )
    parser.add_argument(
        "--apply", action="store_true", help="真正写入单日文件并把原文件移进回收站"
    )
    args = parser.parse_args(argv)
    return asyncio.run(run(Path(args.data_dir), bool(args.apply)))


if __name__ == "__main__":
    raise SystemExit(main())
