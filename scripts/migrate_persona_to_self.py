"""把现有的三份 persona-* 合并进小本本的固定文件 self.md（PLAN 3.13.4）。

背景：小本本里已经有 ``persona-appearance``、``persona-private-settings``、
``persona-likes-and-growth`` 三份重复的自我设定。这个脚本把它们按小节合并
成 ``self.md``，原文措辞一个字不改：

- 文件里已有的 Markdown 标题原样保留，同名小节合并、正文按文件顺序拼接；
- 没有标题的文件按文件名补一个小节标题（如 persona-appearance → 外貌）；
- 合并后的正文超过 3000 字（self.md 的上限）就整份不写，先让人精简；
- 写入成功后原文件移进回收站（`.trash/`），可以恢复。

默认只试运行，打印每个机器人会处理哪些文件、多少字；加 ``--apply`` 才写。
写入走 ScopeStore：照常留历史、进回收站、同步索引。只输出文件名、小节数
和字数，不打印任何记忆正文。迁移由用户执行，脚本不碰 AstrBot 配置。

用法：
    python scripts/migrate_persona_to_self.py --data-dir <插件数据目录>
    python scripts/migrate_persona_to_self.py --data-dir <插件数据目录> --apply
    python scripts/migrate_persona_to_self.py --data-dir <插件数据目录> --platform Bot-深海小鲸
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import memstore, self_profile  # noqa: E402

ACTOR = "migrate"
SELF_DESCRIPTION = "我是谁：身体与外形、性格、喜好与经历（第一人称）"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.M)
# 没有标题的 persona 文件用这个补小节标题；不在表里的按文件名去掉前缀
_KNOWN_HEADINGS = {
    "persona-appearance.md": "## 外貌",
    "persona-private-settings.md": "## 私密设定",
    "persona-likes-and-growth.md": "## 喜好与成长",
}


def _split_sections(body: str) -> tuple[str, list[tuple[str, str]]]:
    """把正文切成 (开头没有标题的部分, [(标题行, 正文), …])。

    标题行原样保留；正文只去掉首尾空行，内部换行与措辞不动。
    """
    matches = list(_HEADING_RE.finditer(body or ""))
    if not matches:
        return (body or "").strip("\n"), []
    preamble = body[: matches[0].start()].strip("\n")
    sections: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        heading = match.group(0).strip()
        text = body[match.end() : end].strip("\n")
        sections.append((heading, text))
    return preamble, sections


def _file_heading(name: str) -> str:
    """没有标题的文件补的小节标题；用文件名，不猜内容。"""
    known = _KNOWN_HEADINGS.get(name.lower())
    if known:
        return known
    stem = name[: -len(memstore.MEMORY_FILE_SUFFIX)]
    if stem.lower().startswith("persona-"):
        stem = stem[len("persona-") :]
    return f"## {stem or '自我设定'}"


def merge_bodies(docs: list[tuple[str, str]]) -> tuple[str, int]:
    """把 [(文件名, 正文), …] 按小节合并；返回 (合并后的正文, 小节数)。

    同名标题合并到第一次出现的位置，正文按传入顺序拼接；没有标题的
    文件按文件名补一个小节，第一个标题之前的序言也归到这个文件自己的
    小节里，不再提前拼到全文最前面（否则会脱离所属主题、跑到别的小节
    之前）。原文只去首尾空行。
    """
    order: list[str] = []
    sections: dict[str, list[str]] = {}
    for name, body in docs:
        preamble, pieces = _split_sections(body)
        if not pieces:
            pieces = [(_file_heading(name), preamble)]
        elif preamble.strip():
            # 序言属于这个文件：用文件名对应的小节装起来，保持原文顺序
            pieces.insert(0, (_file_heading(name), preamble))
        for heading, text in pieces:
            if heading not in sections:
                order.append(heading)
                sections[heading] = []
            if text.strip():
                sections[heading].append(text.strip("\n"))
    parts: list[str] = []
    for heading in order:
        body = "\n\n".join(sections[heading])
        parts.append(f"{heading}\n\n{body}".rstrip())
    return "\n\n".join(part for part in parts if part).strip("\n"), len(order)


def _notebook_dirs(base: Path) -> list[str]:
    """数据目录下所有小本本（notebook/<平台ID>）的名字。"""
    root = base / memstore.SCOPE_NOTEBOOK
    if not root.is_dir():
        return []
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and not path.name.startswith(".")
    )


async def migrate_scope(
    store: memstore.ScopeStore,
    platform: str,
    *,
    apply: bool,
    log,
) -> int:
    """处理一个机器人的小本本；返回错误数（0 表示全部可迁移）。"""
    active = store.list_files()
    forgotten = store.forgotten_files()
    # persona 文件不是 FORGET_EXEMPT_TYPES，放久了会被移进 forgotten/；
    # 只扫在册文件会得到「没有 persona-*，跳过」，内容就永远进不了 self.md。
    files = sorted(set(active) | set(forgotten))
    sources = sorted(
        name
        for name in files
        if name.lower().startswith("persona-")
        and name.lower().endswith(memstore.MEMORY_FILE_SUFFIX)
    )
    if not sources:
        log(f"{platform}: 没有 persona-* 文件，跳过")
        return 0
    if any(self_profile.is_self_name(name) for name in files):
        log(f"{platform}: 已经有 self.md，跳过（不覆盖现有自我设定）")
        return 1
    active_set = set(active)
    forgotten_set = set(forgotten)
    docs: list[tuple[str, str]] = []
    for name in sources:
        content = await store.read(name)
        if content is None:
            content = await store.read_forgotten(name)
        if content is None:
            log(f"{platform}: 读不出 {name}，整个机器人跳过")
            return 1
        docs.append((name, memstore.parse_memory(content).body))
    merged, section_count = merge_bodies(docs)
    size = len(merged)
    log(
        f"{platform}: 合并 {len(sources)} 个 persona-* 文件 -> self.md"
        f"（{size} 字，{section_count} 个小节）"
    )
    for name, body in docs:
        log(f"  - {name}（{len(body)} 字）")
    if size > self_profile.HARD_LIMIT:
        log(
            f"{platform}: 合并后 {size} 字，超过 self.md 的 "
            f"{self_profile.HARD_LIMIT} 字上限；未写入，请先精简原文件再重跑"
        )
        return 1
    if size > self_profile.SOFT_LIMIT:
        log(
            f"{platform}: 注意：合并后超过 {self_profile.SOFT_LIMIT} 字精简线，"
            "写好后记得提醒她精简"
        )
    if not apply:
        log(f"{platform}: 试运行，未写入；加 --apply 才会写 self.md 并移走原文件")
        return 0
    content = memstore.compose_memory(
        "self", SELF_DESCRIPTION, self_profile.SELF_TYPE, merged
    )
    report = await store.write(self_profile.SELF_FILENAME, content, actor=ACTOR)
    if not report.ok:
        log(f"{platform}: 写 self.md 失败：{report.message}")
        return 1
    log(f"{platform}: 已写入 self.md")
    errors = 0
    # 在册的移进回收站；之前就被遗忘的副本也从 forgotten/ 移进回收站，
    # 免得以后恢复旧 persona 又出现一份重复内容。
    for name in sources:
        if name in active_set:
            removed = await store.delete(
                name, actor=ACTOR, reason="合并进 self.md（PLAN 3.13.4）"
            )
        elif name in forgotten_set:
            removed = await store.delete_forgotten(name, actor=ACTOR)
        else:  # pragma: no cover - sources 只来自这两个集合
            continue
        if removed.ok:
            log(f"{platform}: 已把 {name} 移进回收站")
        else:
            errors += 1
            log(f"{platform}: 移走 {name} 失败：{removed.message}")
    return errors


async def run(data_dir: Path, platforms: list[str], apply: bool, log=print) -> int:
    """迁移入口；返回进程退出码，0 表示全部成功（试运行也算成功）。"""
    base = Path(data_dir) / "memories"
    store_root = memstore.MemoryStore(base)
    # 指定的平台按真实平台 ID 打开；自动发现的是磁盘上的目录名（已经过
    # safe_key），必须按目录名打开，不能再 safe_key 一次，否则非 ASCII
    # 平台会算出另一个目录、把 self.md 写丢。
    targets: list[tuple[str, memstore.ScopeStore]] = []
    if platforms:
        targets = [
            (platform, store_root.notebook_scope(platform))
            for platform in platforms
        ]
    else:
        for key in _notebook_dirs(base):
            store = store_root.notebook_scope_by_key(key)
            if store is not None:
                targets.append((key, store))
    if not targets:
        log(f"没有找到小本本目录：{base / memstore.SCOPE_NOTEBOOK}")
        return 1
    errors = 0
    for platform, store in targets:
        try:
            errors += await migrate_scope(
                store,
                platform,
                apply=apply,
                log=log,
            )
        except Exception as exc:  # noqa: BLE001 - 单个机器人失败不拖垮整次迁移
            errors += 1
            log(f"{platform}: 迁移失败（{type(exc).__name__}）")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 persona-* 合并进小本本的 self.md（默认只试运行）"
    )
    parser.add_argument(
        "--data-dir", required=True, help="插件数据目录（含 memories/）"
    )
    parser.add_argument(
        "--platform",
        action="append",
        default=[],
        help="只处理这个机器人（平台 ID，可重复）；默认处理全部小本本",
    )
    parser.add_argument(
        "--apply", action="store_true", help="真正写入 self.md 并把原文件移进回收站"
    )
    args = parser.parse_args(argv)
    return asyncio.run(
        run(Path(args.data_dir), list(args.platform), bool(args.apply))
    )


if __name__ == "__main__":
    raise SystemExit(main())
