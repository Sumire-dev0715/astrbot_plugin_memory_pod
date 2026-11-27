"""把多天混写的日记按日期拆成单日文件（PLAN 3.13.5）。

旧版本会把每天写进最近一篇日记，结果一篇文件里出现多个
``## YYYY-MM-DD`` 小标题。这个脚本把它们拆成一天一篇
``journal-<日期>.md``（不加时段后缀，也不加序号），正文措辞与段落
顺序不变：

- 第一个日期标题之前的正文无法判断属于哪一天，原样并进最早那天的文件；
- 目标文件已经存在且正文不同时整篇跳过，不覆盖；正文已经相同则视为
  上次已经拆好，可以继续（中断后重跑不会卡住）；
- 同一天旧版留下的 ``journal-<日期>-N.md``、``journal-<日期>-morning.md``
  等分篇会合并回 ``journal-<日期>.md``，保证每天只有一个文件；
- 原文件在写入成功后移进回收站（``.trash/``），可以恢复。与原名相同的
  单日目标先写进 ``split-pending-*`` 临时文件，删源后进程被杀也能在下次
  运行时补完，不会只剩回收站里的一份。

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
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import journal, memstore  # noqa: E402

ACTOR = "split-journal"
REASON = "按日期拆分日记（PLAN 3.13.5）"
ROLLBACK_REASON = "拆分失败回滚"
# 同名单日目标先写成 <前缀><目标名>：删源之后、写目标之前进程被杀时，
# 下一次运行靠这个临时文件把内容补完，不用只依赖回收站。
PENDING_PREFIX = "split-pending-"
PENDING_REASON = "拆分日记的临时文件"
# 旧版同一天的分篇文件名：journal-<日期>-2.md（更早的数字序号）、
# journal-<日期>-morning.md / -morning-2.md（dev.1 到 dev.3 的时段分篇）。
# 这些是历史数据的格式，只在这个一次性脚本里识别；插件运行时只写
# journal-<日期>.md，不再产生任何后缀。
_LEGACY_SUFFIX_RE = re.compile(
    r"^journal-(?P<date>\d{4}-\d{2}-\d{2})-"
    r"(?:(?P<serial>\d+)"
    r"|(?P<period>morning|afternoon|evening|night)(?:-(?P<period_serial>\d+))?)"
    r"\.md$",
    re.I,
)
_PERIOD_ORDER = {"night": 0, "morning": 1, "afternoon": 2, "evening": 3}


def _legacy_order(name: str) -> tuple[int, int, str] | None:
    """旧分篇在当天合并时的先后顺序；不是旧分篇返回 None。

    无后缀的 base 由调用方单独排在最前；数字序号视为更早版本的续篇，
    排在时段分篇之前；时段按 night → morning → afternoon → evening。
    """
    match = _LEGACY_SUFFIX_RE.match(name or "")
    if match is None:
        return None
    if match.group("serial"):
        return (0, int(match.group("serial")), name)
    period = (match.group("period") or "").lower()
    return (1, _PERIOD_ORDER.get(period, 9) * 100 + int(match.group("period_serial") or 1), name)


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


def _same_body(content: str | None, body: str) -> bool:
    """目标文件是否已经是一模一样的单日正文；读不出来按不同内容处理。"""
    if content is None:
        return False
    return memstore.parse_memory(content).body == body


async def _rollback(
    store: memstore.ScopeStore, names: list[str], label: str, log
) -> int:
    """把本次运行刚写出的目标文件移走，让下一次重跑有干净的起点。"""
    errors = 0
    for name in names:
        report = await store.delete(name, actor=ACTOR, reason=ROLLBACK_REASON)
        if report.ok:
            log(f"{label}: 回滚已写入的 {name}")
        else:
            errors += 1
            log(f"{label}: 回滚 {name} 失败：{report.message}")
    return errors


def _forget_targets(existing: dict[str, str], names: list[str]) -> None:
    """回滚成功后同步冲突表，后续源文件不会把已删掉的目标当成存在的。"""
    for name in names:
        existing.pop(name.lower(), None)


def _pending_name(target: str) -> str:
    return f"{PENDING_PREFIX}{target}"


def _is_pending(name: str) -> bool:
    return name.startswith(PENDING_PREFIX)


async def _recover_pending(store: memstore.ScopeStore, label: str, log) -> int:
    """补完上次在「删源文件」与「写同名单日文件」之间中断的拆分。

    临时文件只在目标与源同名时使用。目标不在册说明源文件已经进回收站、
    目标还没写出来：把临时文件的内容写成目标；目标在册说明已经写完
    （或源文件还在，拆分还没开始），直接清掉临时文件。
    """
    errors = 0
    for name in store.list_files():
        if not _is_pending(name):
            continue
        target = name[len(PENDING_PREFIX) :]
        content = await store.read(name)
        if content is None:
            errors += 1
            log(f"{label}: 读不出临时文件 {name}，请手工检查")
            continue
        if not store.exists(target):
            report = await store.write(
                target, content, actor=ACTOR, enforce_limits=False
            )
            if not report.ok:
                errors += 1
                log(f"{label}: 补写 {target} 失败：{report.message}")
                continue
            log(f"{label}: 上次中断，已用临时文件补写 {target}")
        removed = await store.delete(name, actor=ACTOR, reason=PENDING_REASON)
        if not removed.ok:
            errors += 1
            log(f"{label}: 清理临时文件 {name} 失败：{removed.message}")
    return errors


async def split_scope(
    store: memstore.ScopeStore,
    label: str,
    *,
    apply: bool,
    log,
) -> int:
    """处理一个作用域；返回错误数（0 表示全部可拆分）。"""
    errors = 0
    if apply:
        errors += await _recover_pending(store, label, log)
    else:
        pending = [name for name in store.list_files() if _is_pending(name)]
        if pending:
            log(
                f"{label}: 发现上次中断留下的临时文件，加 --apply 才会补完"
            )
    files = store.list_files()
    existing = {name.lower(): name for name in files}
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
            (journal.daily_name(date), _day_content(doc, date, body), body)
            for date, body in sections
        ]
        source_key = name.lower()
        conflicts: list[str] = []
        already: set[str] = set()
        for target, _target_content, body in targets:
            key = target.lower()
            if key == source_key:
                continue
            existing_name = existing.get(key)
            if existing_name is None:
                continue
            existing_content = await store.read(existing_name)
            if _same_body(existing_content, body):
                already.add(key)
            else:
                conflicts.append(existing_name)
        span = f"{dates[0]} ~ {dates[-1]}" if dates[0] != dates[-1] else dates[0]
        detail = (
            f"{label}: {name}（{len(dates)} 天：{span}，{len(doc.body)} 字）"
            f" -> {len(targets)} 个单日文件"
        )
        if preamble:
            detail += f"；开头 {len(preamble)} 字并入 {dates[0]}"
        if conflicts:
            log(detail + f"；跳过：目标已存在 {('、'.join(sorted(set(conflicts))))}")
            errors += 1
            continue
        log(detail)
        if not apply:
            continue
        # 目标文件里与原名相同的一篇要等原文件进回收站之后再写，其余先写；
        # 任何一篇失败都回滚本次已写的目标并保留原文件，保证重跑能继续。
        written: list[str] = []
        failed = False
        for target, target_content, body in targets:
            key = target.lower()
            if key == source_key:
                continue
            if key in already:
                log(f"{label}: {target} 已经是同样的单日正文，跳过")
                continue
            report = await store.write(
                target, target_content, actor=ACTOR, previous=content,
                enforce_limits=False,
            )
            if report.ok:
                written.append(target)
                existing[key] = target
                log(f"{label}: 已写入 {target}")
            else:
                failed = True
                log(f"{label}: 写入 {target} 失败：{report.message}")
                break
        if failed:
            errors += 1 + await _rollback(store, written, label, log)
            _forget_targets(existing, written)
            continue
        same_name = next(
            (
                (target, target_content, body)
                for target, target_content, body in targets
                if target.lower() == source_key
            ),
            None,
        )
        if same_name is not None:
            target, target_content, _body = same_name
            pending = _pending_name(target)
            # 先把单日内容落到临时文件：删源之后、写目标之前进程被杀，
            # 下一次运行能从临时文件补完，不会只剩回收站里的一份。
            staged = await store.write(
                pending, target_content, actor=ACTOR, enforce_limits=False
            )
            if not staged.ok:
                errors += 1 + await _rollback(store, written, label, log)
                _forget_targets(existing, written)
                log(f"{label}: 暂存 {target} 失败：{staged.message}")
                continue
            removed = await store.delete(name, actor=ACTOR, reason=REASON)
            if not removed.ok:
                await store.delete(pending, actor=ACTOR, reason=ROLLBACK_REASON)
                errors += 1 + await _rollback(store, written, label, log)
                _forget_targets(existing, written)
                log(f"{label}: 移走 {name} 失败：{removed.message}")
                continue
            log(f"{label}: 已把 {name} 的旧版移进回收站")
            existing.pop(source_key, None)
            report = await store.write(
                target, target_content, actor=ACTOR, previous=content,
                enforce_limits=False,
            )
            if report.ok:
                existing[target.lower()] = target
                log(f"{label}: 已写入 {target}")
                cleaned = await store.delete(
                    pending, actor=ACTOR, reason=ROLLBACK_REASON
                )
                if not cleaned.ok:
                    # 临时文件没清掉不影响归档结果，下次运行会再收尾
                    log(f"{label}: 清理临时文件失败：{cleaned.message}")
            else:
                errors += 1
                log(f"{label}: 写入 {target} 失败：{report.message}")
                # 目标与原名相同，原文件已经进回收站：先把它写回来，
                # 再回滚其余目标，下一次重跑仍有源文件可拆。
                restored = await store.write(
                    name, content, actor=ACTOR, enforce_limits=False
                )
                if restored.ok:
                    log(f"{label}: 已恢复原文件 {name}，可修复后重跑")
                else:
                    errors += 1
                    log(f"{label}: 恢复原文件 {name} 失败：{restored.message}")
                await store.delete(pending, actor=ACTOR, reason=ROLLBACK_REASON)
                errors += await _rollback(store, written, label, log)
                _forget_targets(existing, written)
        else:
            removed = await store.delete(name, actor=ACTOR, reason=REASON)
            if removed.ok:
                existing.pop(source_key, None)
                log(f"{label}: 已把 {name} 移进回收站")
            else:
                errors += 1 + await _rollback(store, written, label, log)
                _forget_targets(existing, written)
                log(f"{label}: 移走 {name} 失败：{removed.message}")
    errors += await merge_legacy_same_day(store, label, apply=apply, log=log)
    return errors


async def merge_legacy_same_day(
    store: memstore.ScopeStore,
    label: str,
    *,
    apply: bool,
    log,
) -> int:
    """把旧版同一天的多个分篇合并回 ``journal-<日期>.md``。

    旧版会按时段加后缀（``-morning`` 等）或加序号（``-2``）；新规则一天
    一个文件（PLAN 3.13.5），这里把同一天的旧分篇按开篇先后并进 base，
    再把旧文件移进回收站。只认上面两种历史后缀，别的手工文件不动。
    """
    files = store.list_files()
    groups: dict[str, list[tuple[tuple[int, int, str], str]]] = {}
    for name in files:
        date = journal.journal_date(name)
        if not date:
            continue
        if name.lower() == journal.daily_name(date).lower():
            order = (-1, 0, name)
        else:
            order = _legacy_order(name)
            if order is None:
                continue
        groups.setdefault(date, []).append((order, name))
    errors = 0
    for date, group in sorted(groups.items()):
        if len(group) < 2:
            continue
        names = [name for _order, name in sorted(group)]
        base = journal.daily_name(date)
        contents: list[tuple[str, str]] = []
        for name in names:
            content = await store.read(name)
            if content is None:
                log(f"{label}: 读不出 {name}，同一天合并跳过")
                errors += 1
                break
            contents.append((name, content))
        if len(contents) != len(names):
            continue
        bodies = [memstore.parse_memory(content).body for _name, content in contents]
        base_item = next(
            (
                (name, content)
                for name, content in contents
                if name.lower() == base.lower()
            ),
            None,
        )
        base_content = base_item[1] if base_item is not None else contents[0][1]
        base_body = (
            memstore.parse_memory(base_content).body.strip("\n")
            if base_item is not None
            else ""
        )
        # base 里已经有的正文不再重复追加：上次合并写完但清理由文件失败、
        # 或进程中断后重跑，都不会把同一段内容叠两遍。
        missing = [
            body.strip("\n")
            for body in bodies
            if body.strip("\n") and body.strip("\n") not in base_body
        ]
        merged = "\n\n".join(part for part in [base_body, *missing] if part)
        doc = memstore.parse_memory(base_content)
        detail = (
            f"{label}: 同一天有 {len(names)} 篇旧分篇日记"
            f"（{date}） -> 合并回 {base}"
        )
        if not missing:
            detail += "（base 已包含这些正文，只清理旧文件）"
        if not apply:
            log(detail)
            continue
        if missing or base_item is None:
            target_content = memstore.compose_memory(
                f"journal-{date}",
                f"{date} 的日记",
                journal.JOURNAL_TYPE,
                merged,
                created=doc.created,
                updated=doc.updated,
                source=doc.source,
                origin=doc.origin,
            )
            report = await store.write(
                base, target_content, actor=ACTOR, previous=base_content,
                enforce_limits=False,
            )
            if not report.ok:
                errors += 1
                log(f"{label}: 写入 {base} 失败：{report.message}")
                continue
            log(f"{label}: 已合并写入 {base}")
        else:
            log(f"{label}: {base} 已包含这些正文，跳过重写")
        for name in names:
            if name.lower() == base.lower():
                continue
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
