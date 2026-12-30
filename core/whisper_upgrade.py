"""从按窗口存放的悄悄话升级为按机器人存放。旧文件与历史保留在原处。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

from astrbot.api import logger

from . import LOG_PREFIX, history, memstore, registry, transfer


def _platform(key, record, platforms):
    """旧目录名有损，只接受与目录哈希吻合的会话标识。"""
    if record and record.umo and memstore.safe_key(record.umo) == key:
        return registry.parse_umo(record.umo)[0]
    return registry.resolve_private_key(key, platforms)[0]


async def migrate(plugin):
    store = plugin._store
    records = plugin._registry.all()
    platforms = plugin._configured_platform_ids()
    path = plugin._state_dir / "whisper_imports.json"
    try:
        saved = json.loads(path.read_text("utf-8")) if path.exists() else []
        if not isinstance(saved, list) or not all(
            isinstance(key, str) for key in saved
        ):
            raise ValueError("升级记录格式错误")
        done = set(saved)
    except (OSError, ValueError, TypeError):
        logger.warning(LOG_PREFIX + "无法读取悄悄话升级记录，保留旧目录，暂停自动导入")
        return
    for key in store.whisper_keys():
        if key in done:
            continue
        platform = _platform(key, records.get(key), platforms)
        if not platform or memstore.safe_key(platform) == key:
            continue
        old = store.whisper_scope_by_key(key)
        dst = store.whisper_scope(platform)
        try:
            entries, _ = await asyncio.to_thread(old.snapshot)
            if not entries:
                continue
            current, _ = await asyncio.to_thread(dst.snapshot)
            # 中途退出后重试时，也要认出已经加过序号的同名文件。
            existing = {(e.name, e.content, e.forgotten) for e in current}
            for entry in entries:
                if (entry.name, entry.content, entry.forgotten) in existing:
                    continue
                if dst.exists(entry.name) or dst.has_forgotten(entry.name):
                    new_name = transfer.free_name(dst, entry.name)
                    suffix = int(new_name[:-3].rsplit("-", 1)[-1])
                    if any(
                        (f"{entry.name[:-3]}-{i}.md", entry.content, entry.forgotten)
                        in existing
                        for i in range(2, suffix)
                    ):
                        continue
                    entry = replace(entry, name=new_name)
                result = await dst.import_files(
                    [entry], memstore.CONFLICT_SKIP, actor=history.ACTOR_TRANSFER
                )
                if not result or not result[0].landed:
                    raise transfer.TransferError("无法保留文件 " + entry.name)
            done.add(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(done)), encoding="utf-8")
            tmp.replace(path)
        except (OSError, ValueError, transfer.TransferError) as exc:
            logger.warning(LOG_PREFIX + f"旧悄悄话 {key} 导入未完成，原件已保留：{exc}")
