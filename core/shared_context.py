"""把同一 QQ 机器人的文字消息交给一个 AstrBot 原生会话。"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from pathlib import Path
from uuid import uuid4

from astrbot.api import logger

from . import LOG_PREFIX

QQ = {"aiocqhttp", "qq_official", "qq_official_webhook"}
TARGET = "__whale_shared__"
TOKEN = "memory_pod_turn"
TOOLS = {
    "memory_read",
    "memory_search",
    "memory_write",
    "memory_edit",
    "memory_delete",
    "memory_now",
    "silence",
}


def address(platform: str) -> str:
    return f"{platform}:FriendMessage:{TARGET}"


def is_shared(umo: str) -> bool:
    return umo.endswith(f":FriendMessage:{TARGET}")


class MemoryEvent:
    """只供本插件读取。SDK 仍持有原生事件，权限始终取内部事件。"""

    def __init__(self, inner, original):
        self.inner = inner
        self.original = original
        self.memory_source_umo = original.unified_msg_origin

    def __getattr__(self, name):
        if name in {
            "get_sender_id",
            "get_sender_name",
            "get_self_id",
            "get_messages",
            "get_group_id",
            "message_obj",
        }:
            return getattr(self.original, name)
        return getattr(self.inner, name)


def source(event):
    return event.original if isinstance(event, MemoryEvent) else event


def memory_event(plugin, event):
    if getattr(event, "event_kind", "") != "agent_wakeup":
        return event
    metadata = event.get_extra("agent_metadata") or {}
    token = metadata.get(TOKEN) if isinstance(metadata, dict) else None
    if isinstance(token, str):
        outer = plugin.shared.pending.get(token)
        if outer and event.unified_msg_origin == address(outer.get_platform_id()):
            return MemoryEvent(event, outer)
    return event


def input_text(event, config: dict) -> str:
    """等待请求钩子在框架处理模型唤醒词之前执行，沿用同样的匹配方式。"""
    settings = config.get("provider_settings", {})
    if (
        not settings.get("enable", True)
        or config.get("agent", {}).get("runtime", "astrbot") != "astrbot"
    ):
        return ""
    prefix = settings.get("wake_prefix", "")
    for trigger in config.get("wake_prefix", []):
        prefix = prefix.removeprefix(trigger)
    text = event.message_str or ""
    if not text.startswith(prefix):
        return ""
    text = text.removeprefix(prefix)
    if not text.strip() or text.lstrip().startswith("/"):
        return ""
    return text


class SharedContext:
    def __init__(self, state_dir: Path):
        self.path = state_dir / "shared_context.json"
        self.enabled: set[str] = set()
        self.groups: dict[str, list[str]] = {}
        self.pending: dict = {}
        self._locks = defaultdict(asyncio.Lock)
        self._tasks = set()
        self._closed = False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                groups = data.get("groups")
                if isinstance(groups, dict):
                    self.groups = {
                        pid: ids
                        for pid, ids in groups.items()
                        if isinstance(ids, list)
                        and all(isinstance(i, str) and i for i in ids)
                    }
                data = data.get("enabled")
            # 2.6.0-dev.3 只存开启私聊的平台列表，不擅自加入群聊。
            if isinstance(data, list):
                self.enabled = {p for p in data if isinstance(p, str) and p}
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            logger.warning(LOG_PREFIX + "共享上下文开关读取失败，默认关闭")

    def options(self, plugin) -> list[dict]:
        ids = set(self.enabled)
        for inst in plugin._platform_insts():
            try:
                meta = inst.meta()
                if meta.name in QQ and meta.id:
                    ids.add(meta.id)
            except Exception:  # noqa: BLE001 - 单个适配器未就绪不影响其他平台
                logger.debug(LOG_PREFIX + "读取平台信息失败", exc_info=True)
        return [
            {
                "platform": p,
                "enabled": p in self.enabled,
                "groups": self.groups.get(p, []),
            }
            for p in sorted(ids)
        ]

    def _check_idle(self, platform):
        if self._locks[platform].locked() or any(
            e.get_platform_id() == platform for e in self.pending.values()
        ):
            raise ValueError("这台机器人正在处理共享上下文，请稍后再试")

    async def restart(self, plugin, platform: str):
        self._check_idle(platform)
        if platform not in self.enabled:
            raise ValueError("请先开启这台机器人的共享上下文")
        async with self._locks[platform]:
            await plugin.context.conversation_manager.new_conversation(
                address(platform), platform_id=platform
            )

    def configure(self, platform: str, enabled: bool, groups: list[str] | None = None):
        self._check_idle(platform)
        selected = self.groups.copy()
        if groups is not None:
            if not isinstance(groups, list) or any(
                not isinstance(g, str)
                or not g
                or len(g) > 128
                or not all(c.isalnum() or c in "-_" for c in g)
                for g in groups
            ):
                raise ValueError("请填入完整的群号或群 ID")
            selected[platform] = sorted(set(groups))
        updated = self.enabled | {platform} if enabled else self.enabled - {platform}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {"enabled": sorted(updated), "groups": selected}, ensure_ascii=False
            ),
            encoding="utf-8",
        )
        tmp.replace(self.path)
        self.enabled = updated
        self.groups = selected

    async def handle(self, plugin, event):
        if (
            self._closed
            or not self.enabled
            or getattr(event, "event_kind", "") != "message"
        ):
            return
        pid = event.get_platform_id()
        if (
            pid not in self.enabled
            or event.get_platform_name() not in QQ
            or not event.get_sender_id()
            or is_shared(event.unified_msg_origin)
            or event.is_stopped()
            or event.get_extra("provider_request") is not None
            or event.get_extra("action_type")
            or event.get_extra("handlers_parsed_params")
            or not event.message_obj.message
        ):
            return
        group = not event.is_private_chat()
        if group:
            gid = str(getattr(event.message_obj, "group_id", "") or "")
            if (
                not event.unified_msg_origin.startswith(f"{pid}:GroupMessage:")
                or not gid
                or gid not in self.groups.get(pid, [])
            ):
                return
        # 沿用 AstrBot 的唤醒规则。群里的 @机器人 属于寻址，其他富媒体留给原流程。
        parts = event.message_obj.message
        if not any(p.type == "Plain" for p in parts) or any(
            p.type != "Plain"
            and not (group and p.type == "At" and str(p.qq) == str(event.get_self_id()))
            for p in parts
        ):
            return
        text = input_text(event, plugin._astrbot_config(event.unified_msg_origin))
        if not text:
            return
        config = plugin._astrbot_config(address(pid))
        allowed = config.get("plugin_set", ["*"])
        if (
            config.get("agent", {}).get("runtime", "astrbot") != "astrbot"
            or not config.get("provider_settings", {}).get("enable", True)
            or ("*" not in allowed and plugin.plugin_name not in allowed)
            or plugin.plugin_name in config.get("disabled_plugins", [])
        ):
            # 内部窗口没有本插件就无法还原身份，交还原窗口处理。
            return
        # 接管后即使运行或发送失败，也不能让原始窗口再生成一次。
        event.stop_event()
        token = uuid4().hex
        self.pending[token] = event
        # 重载只取消本插件启动的任务，不取消框架的事件处理协程。
        task = asyncio.create_task(self._relay(plugin, event, pid, token, text))
        self._tasks.add(task)
        try:
            await task
        except asyncio.CancelledError:
            if not self._closed:
                raise
        finally:
            self.pending.pop(token, None)
            self._tasks.discard(task)

    async def _relay(self, plugin, event, pid, token, text):
        run = None
        try:
            from astrbot.api.agents import PlainInput

            async with self._locks[pid]:
                run = await plugin.context.agent.run_turn(
                    umo=address(pid),
                    input_message=[PlainInput(text=text)],
                    send_to_user=False,
                    metadata={TOKEN: token},
                )
            result = await run.result()
            if result.status.value != "completed":
                logger.warning(
                    LOG_PREFIX + f"共享上下文未完成：{pid} {result.status.value}"
                )
                return
            reply = "".join(q.text for q in result.content if q.type == "plain")
            if reply.strip() and not self._closed:
                await event.send(event.plain_result(reply))
        except asyncio.CancelledError:
            if run is not None:
                await run.cancel()
            raise
        except Exception:  # noqa: BLE001 - 模型和平台异常统一在此结束本轮
            logger.exception(LOG_PREFIX + f"共享上下文处理失败：{pid}")

    async def close(self):
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
