"""插件运行态：会话运行时、上下文统计持久化与后台维护。

``RuntimeSession`` 本身与快照刷新条件在 ``core.session_view``；这里负责
把它接进插件实例：

- 取用会话运行时，首次取用时读回上次落盘的上下文统计；
- 作废开头块快照：WebUI 改动、工具写入、删除与遗忘都从这里通知；
- 上下文统计的读、写与落盘路径；
- 会话登记簿的触摸与落盘；
- 历史与回收站的定时清理、遗忘扫描，以及后台任务的统一登记。

这些都是插件生命周期里的基础设施，不涉及具体对话内容；函数第一个参数
是插件实例，由它提供数据目录、作用域存储与运行时表。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

from astrbot.api import logger

from . import LOG_PREFIX, context_stats, history, memstore, session_view
from .session_view import RuntimeSession

# 遗忘扫描：每个作用域目录至多每隔这么久扫一次（秒）
FORGET_SWEEP_INTERVAL = 6 * 3600

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

    from ..main import MemoryPodPlugin


async def get_runtime(plugin: "MemoryPodPlugin", umo: str) -> RuntimeSession:
    """取会话运行时；没有时新建并读回上次落盘的上下文统计。"""
    rt = session_view.get_session(plugin._sessions, umo)
    if rt is not None:
        return rt
    rt = RuntimeSession()
    stats = await load_stats_for_key(plugin, memstore.safe_key(umo))
    if stats is not None:
        rt.stats = stats
    session_view.store_session(plugin._sessions, umo, rt)
    return rt


def invalidate_index_cache(plugin: "MemoryPodPlugin", umo: str | None) -> None:
    """作废索引快照，下次请求从磁盘重读。umo 为 None 时作废全部会话
    （留言板与小本本的变更对所有会话可见）。"""
    if umo is None:
        targets = list(plugin._sessions.values())
    else:
        rt = plugin._sessions.get(umo)
        targets = [rt] if rt is not None else []
    for rt in targets:
        rt.clear_index()


def invalidate_pinned(
    plugin: "MemoryPodPlugin", scope: str, files: list[str]
) -> None:
    """档案被删除或移入遗忘后，作废把它钉在开头块的快照。

    普通修改不走这里：主流程要把最新内容附在本轮召回块里并注明，
    直到下次快照刷新；删除/遗忘没有最新全文可附，继续注入旧内容
    等于让用户删不掉。
    """
    refs = {f"{scope}/{file}" for file in files if file}
    if not refs:
        return
    for rt in plugin._sessions.values():
        if refs & set(rt.index_pinned):
            rt.clear_index()


def runtime_for_key(
    plugin: "MemoryPodPlugin", key: str
) -> tuple[str, RuntimeSession] | None:
    """按会话目录名找到已加载的运行时（WebUI 改动后同步内存态用）。"""
    for umo, rt in plugin._sessions.items():
        if memstore.safe_key(umo) == key:
            return umo, rt
    return None


def invalidate_scope(
    plugin: "MemoryPodPlugin", scope: str, key: str | None = None
) -> None:
    """管理页改动记忆后作废相应的开头块快照。

    留言板与小本本对所有会话可见，作废全部快照；悄悄话只作废对应会话。
    属于其他会话的悄悄话不对应任何运行时，也就不需要作废。
    """
    if scope in (memstore.SCOPE_BOARD, memstore.SCOPE_NOTEBOOK):
        invalidate_index_cache(plugin, None)
        return
    if scope == memstore.SCOPE_WHISPER and key:
        found = runtime_for_key(plugin, key)
        if found is not None:
            invalidate_index_cache(plugin, found[0])


def stats_path_for_key(plugin: "MemoryPodPlugin", key: str) -> Path:
    return plugin._state_dir / "context" / f"{key}.json"


def _stats_path(plugin: "MemoryPodPlugin", umo: str) -> Path:
    return stats_path_for_key(plugin, memstore.safe_key(umo))


async def load_stats_file(
    plugin: "MemoryPodPlugin", path: Path
) -> context_stats.ContextStats | None:
    """读取一个会话的上下文统计；没有或损坏时返回 None（不影响对话）。"""
    try:
        if path.is_file():
            raw = await asyncio.to_thread(path.read_text, "utf-8")
            return context_stats.ContextStats.from_dict(json.loads(raw))
    except (OSError, ValueError) as exc:
        logger.warning(LOG_PREFIX + f"读取上下文统计失败（{path.name}）：{exc}")
    return None


async def load_stats_for_key(
    plugin: "MemoryPodPlugin", key: str
) -> context_stats.ContextStats | None:
    return await load_stats_file(plugin, stats_path_for_key(plugin, key))


async def save_stats(plugin: "MemoryPodPlugin", umo: str) -> None:
    rt = plugin._sessions.get(umo)
    if rt is not None:
        await save_stats_file(plugin, _stats_path(plugin, umo), rt.stats)


async def save_stats_file(
    plugin: "MemoryPodPlugin", path: Path, stats: context_stats.ContextStats
) -> None:

    def _write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(stats.to_dict(), ensure_ascii=False), encoding="utf-8"
        )
        tmp.replace(path)

    try:
        await asyncio.to_thread(_write)
    except OSError as exc:
        logger.warning(LOG_PREFIX + f"持久化上下文统计失败（{path.name}）：{exc}")


def spawn(plugin: "MemoryPodPlugin", coro, desc: str):
    """启动后台任务并保留引用（插件卸载时统一取消）。"""
    task = asyncio.create_task(coro, name=f"memory_pod:{desc}")
    plugin._tasks.add(task)
    task.add_done_callback(plugin._tasks.discard)
    return task


def schedule_history_cleanup(plugin: "MemoryPodPlugin") -> None:
    """每 6 小时在后台清理一次各作用域的历史与回收站。

    ScopeStore 自己也会按间隔兜住，所以即便这里偶尔多调度一次，
    每个作用域最多还是每 6 小时清一次；清理全程在工作线程里。
    """
    # 配置页里改过保留期时，已缓存的作用域也跟着生效
    plugin._store.set_retention(
        plugin._int("history_keep_days", history.DEFAULT_KEEP_DAYS),
        plugin._int("trash_keep_days", history.DEFAULT_KEEP_DAYS),
    )
    now = time.time()
    if now - plugin._history_cleanup_at < history.CLEANUP_INTERVAL:
        return
    plugin._history_cleanup_at = now
    spawn(plugin, cleanup_history(plugin, now), "history-cleanup")


async def cleanup_history(plugin: "MemoryPodPlugin", now: float) -> None:
    try:
        # 作用域对象在事件循环里取好再进线程：同一目录只能有一个实例
        scopes = plugin._store.scopes_for_cleanup()
        await asyncio.to_thread(plugin._store.cleanup_history, now, scopes)
    except Exception:  # noqa: BLE001 - 清理失败不能影响对话
        logger.warning(LOG_PREFIX + "历史与回收站清理失败", exc_info=True)


def touch_registry(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent", umo: str
) -> bool:
    """登记会话活跃；返回是否需要落盘。登记失败不影响请求。"""
    try:
        return plugin._registry.touch(
            memstore.safe_key(umo), umo, plugin._session_label(event)
        )
    except Exception:  # noqa: BLE001
        logger.debug(LOG_PREFIX + "会话登记失败", exc_info=True)
        return False


async def flush_registry(plugin: "MemoryPodPlugin") -> None:
    try:
        await asyncio.to_thread(plugin._registry.flush)
    except OSError as exc:
        logger.warning(LOG_PREFIX + f"会话登记簿写盘失败：{exc}")


def maybe_forget(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent", now: float
) -> None:
    """遗忘扫描：本会话涉及的每个作用域目录至多每隔一段时间扫一次，后台进行。"""
    if not plugin._forgetting_on():
        return
    umo = str(event.unified_msg_origin)
    # (作用域, 会话目录名, store)；留言板与小本本对所有会话可见，
    # 遗忘后作废全部开头块；悄悄话只作废这一段对话。
    targets: list[tuple[str, str, memstore.ScopeStore]] = [
        (
            memstore.SCOPE_WHISPER,
            memstore.safe_key(umo),
            plugin._whisper_scope(umo),
        ),
        (
            memstore.SCOPE_NOTEBOOK,
            "",
            plugin._notebook_scope(event),
        ),
        (memstore.SCOPE_BOARD, "", plugin._board_scope()),
    ]
    due = [
        (scope, key, store)
        for scope, key, store in targets
        if now - plugin._last_sweep.get(store.root, 0.0) >= FORGET_SWEEP_INTERVAL
    ]
    if not due:
        return
    for _, _, store in due:
        plugin._last_sweep[store.root] = now
    spawn(plugin, forget_sweep(plugin, due, now), f"forget:{umo}")


async def forget_sweep(
    plugin: "MemoryPodPlugin",
    targets: list[tuple[str, str, memstore.ScopeStore]],
    now: float,
) -> int:
    """对给定作用域做一次遗忘扫描，返回遗忘的文件总数。"""
    max_idle = plugin._forget_after_days() * 86400.0
    total = 0
    for scope, key, store in targets:
        try:
            forgotten = await store.forget_stale(max_idle, now)
        except Exception:  # noqa: BLE001 - 遗忘失败不影响对话
            logger.warning(LOG_PREFIX + f"遗忘扫描失败：{store.root}", exc_info=True)
            continue
        if not forgotten:
            continue
        total += len(forgotten)
        logger.info(
            LOG_PREFIX
            + f"{store.layer}/{store.root.name} 遗忘了 {len(forgotten)} 条"
            f"长期未用的记忆：{', '.join(forgotten)}"
        )
        plugin.invalidate_scope(scope, key or None)
        # 钉在私聊开头块的档案要单独作废，否则遗忘后还继续注入。
        invalidate_pinned(plugin, scope, forgotten)
    return total
