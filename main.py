"""鲸群记忆 —— 为 AstrBot 重新设计的长期记忆系统。

核心理念：真相在磁盘，上下文只带索引，细节按需取回；上下文的截断与压缩
默认完全交给 AstrBot 的「上下文管理策略」。打开「由本插件进行压缩上下文」
后，插件先用当前模型写摘要，超限时仍由 AstrBot 兜底。

分层约定：
    main.py     —— 平台适配层（本文件）：生命周期、钩子/工具/指令注册与
                   分发，以及测试与管理页按名字调用的薄包装
    web_api.py  —— WebUI 记忆管理页的后端接口（页面在 pages/memory）
    core/       —— 插件逻辑：三层记忆库、索引、召回、注入编排、运行态、
                   提供商调用、上下文统计、会话登记、记忆整理

AstrBot 4.30 原生 Agent 的注入位置：
- 记忆规范接入系统提示词。开头块、召回和提醒作为本轮用户消息的
  _no_save 内容块，恢复对话时由 AstrBot 排除。
- 可选的压缩在 on_agent_begin 处理。摘要副本剔除临时内容，仅另附
  本轮可见的 self.md，正常聊天继续使用原来的近期消息和附加块。
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .core import (
    LOG_PREFIX,
    compression,
    context_stats,
    history,
    identity,
    injection,
    injection_flow,
    journal,
    journal_reminder,
    memstore,
    now as now_state,
    origin,
    prompts,
    provider,
    registry,
    reminder,
    runtime,
    self_profile,
    shared_context,
    silence as silence_state,
    status,
    tidy,
    tools_read,
    tools_write,
    whisper_state,
)
from .core.session_view import RuntimeSession
from .web_api import MemoryDashboard

PLUGIN_NAME = "astrbot_plugin_memory_pod"


def resolve_tidy_timeout(prompt: str, setting: dict | None) -> float | None:
    """这一次整理调用该等多少秒；None 表示不限时。"""
    return provider.resolve_tidy_timeout(prompt, setting)


SCOPE_ARG_ERROR = "scope 参数必须是 board、notebook 或 whisper。"
# 配置页把这几个开关收在「长期记忆」分组下（为了缩进），读配置时兼容两种写法
CONFIG_GROUP = "memory"
# 默认多久没用到算遗忘（天）
FORGET_DEFAULT_DAYS = 90
# 召回块与写记忆提醒的 _no_save 数据声明；同一条请求被重复处理时据此避免重复追加。
RECALL_MARKER = injection_flow.RECALL_MARKER
REMINDER_MARKER = injection_flow.REMINDER_MARKER


class MemoryPodPlugin(Star):
    plugin_name = PLUGIN_NAME

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        data_dir = self._resolve_data_dir()
        self.data_dir = data_dir
        self._store = memstore.MemoryStore(data_dir / "memories")
        self._store.set_retention(
            self._int("history_keep_days", history.DEFAULT_KEEP_DAYS),
            self._int("trash_keep_days", history.DEFAULT_KEEP_DAYS),
        )
        # 索引只是缓存（PLAN 3.12.3）：旧版本留在回收站里的 MEMORY.md 副本不再恢复
        try:
            index_copies = self._store.remove_index_copies()
        except OSError as exc:
            logger.warning(LOG_PREFIX + f"清理回收站里的旧索引副本失败：{exc}")
        else:
            logger.info(
                LOG_PREFIX
                + f"回收站里旧版本留下的 MEMORY.md 副本：清理了 {index_copies} 份"
            )
        self._history_cleanup_at = 0.0
        self._state_dir = data_dir / "state"
        self.shared = shared_context.SharedContext(self._state_dir)
        self._registry = registry.SessionRegistry(data_dir / "sessions.json")
        # 悄悄话按人授权（PLAN 3.13.3）：状态存在 state/ 下，默认「无」；
        # 加载时把加载前已有悄悄话数据的私聊对象一次性迁移为「只读」
        self._whisper_grants = whisper_state.WhisperGrants(
            self._state_dir / whisper_state.FILENAME
        )
        # 心情与近况（PLAN 3.13.4）：同一个机器人的所有私聊共用一份，
        # 和开头块分开存，改心情不会让开头块的提示词缓存失效
        self._now = now_state.NowState(self._state_dir / now_state.FILENAME)
        # 日记提醒（PLAN 3.13.5）：每个机器人每天提醒一次，提醒过的日子
        # 记在 state/ 里，重启不重复
        self._journal_reminder = journal_reminder.JournalReminderState(
            self._state_dir / journal_reminder.FILENAME
        )
        # 日界与提醒时刻：不是 0–23 的整数时回退默认值并记 warning
        self._journal_day_start = self._journal_hour(
            "journal_day_start_hour", journal.DEFAULT_DAY_START_HOUR
        )
        self._journal_reminder_hour = self._journal_hour(
            "journal_reminder_hour", journal.DEFAULT_REMINDER_HOUR
        )
        try:
            migrated = self._whisper_grants.migrate(self._whisper_grant_seeds())
        except OSError as exc:
            logger.warning(LOG_PREFIX + f"悄悄话授权迁移失败：{exc}")
        else:
            if migrated:
                logger.info(
                    LOG_PREFIX
                    + f"悄悄话授权迁移：{migrated} 个已有悄悄话的私聊对象记为只读"
                )
        self._sessions: OrderedDict[str, RuntimeSession] = OrderedDict()
        self._tasks: set[asyncio.Task] = set()
        # 作用域目录 -> 上次遗忘扫描时间
        self._last_sweep: dict[Path, float] = {}
        # 管理页整理的任务状态、记录与进度
        self._tidy = tidy.TidyBook(data_dir / "tidy")
        try:
            interrupted = self._tidy.mark_interrupted()
        except OSError as exc:
            # 数据目录只读等情况下不能因为标记中断而拖垮插件加载
            logger.warning(LOG_PREFIX + f"标记整理中断失败：{exc}")
            interrupted = 0
        if interrupted:
            logger.info(
                LOG_PREFIX + f"上次有 {interrupted} 个整理任务没有跑完，已标记为中断"
            )
        self.dashboard = MemoryDashboard(self)
        self.dashboard.register()

        logger.info(LOG_PREFIX + f"已加载：数据目录 {data_dir}")

    @staticmethod
    def _resolve_data_dir() -> Path:
        try:
            return Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:  # noqa: BLE001 - 旧版本 StarTools 行为不一，逐级回退
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            return Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME

    # ================================================================ 配置

    def _cfg(self, key: str, default):
        """读配置：先看「长期记忆」分组，再看顶层同名项。

        配置页把各项收进了 object 分组（为了缩进层级），保存进配置文件的是
        memory.<key>，以它为准；顶层同名键是旧配置留下的写法，作为兜底，
        免得升级后新界面改了却读到旧值。
        """
        cfg = self.config or {}
        group = cfg.get(CONFIG_GROUP)
        if isinstance(group, dict) and key in group:
            return group[key]
        if key in cfg:
            return cfg[key]
        return default

    def _bool(self, key: str, default: bool) -> bool:
        return bool(self._cfg(key, default))

    def _int(self, key: str, default: int) -> int:
        try:
            return int(self._cfg(key, default))
        except (TypeError, ValueError):
            return default

    def _journal_hour(self, key: str, default: int) -> int:
        """读日界 / 日记提醒的小时；不是 0–23 的整数时回退默认值并记 warning。"""
        raw = self._cfg(key, default)
        value, valid = journal.parse_hour(raw, default)
        if not valid:
            logger.warning(
                LOG_PREFIX
                + f"配置 {key} 必须是 0–23 的整数（现在是 {raw!r}），"
                f"已改用默认值 {default}"
            )
        return value

    def journal_day_start_hour(self) -> int:
        """日记的日界（PLAN 3.13.5）；测试桩没走 __init__ 时按需初始化。"""
        value = getattr(self, "_journal_day_start", None)
        if value is None:
            value = self._journal_hour(
                "journal_day_start_hour", journal.DEFAULT_DAY_START_HOUR
            )
            self._journal_day_start = value
        return value

    def journal_reminder_hour(self) -> int:
        """日记提醒的时刻（PLAN 3.13.5）；测试桩没走 __init__ 时按需初始化。"""
        value = getattr(self, "_journal_reminder_hour", None)
        if value is None:
            value = self._journal_hour(
                "journal_reminder_hour", journal.DEFAULT_REMINDER_HOUR
            )
            self._journal_reminder_hour = value
        return value

    def _journal_reminder_state(self) -> journal_reminder.JournalReminderState:
        """日记提醒的已提醒记录；测试桩没走 __init__ 时按需初始化。"""
        state = getattr(self, "_journal_reminder", None)
        if state is None:
            state = journal_reminder.JournalReminderState(
                self._state_dir / journal_reminder.FILENAME
            )
            self._journal_reminder = state
        return state

    # ============================================================ 会话运行时

    async def _runtime(self, umo: str) -> RuntimeSession:
        return await runtime.get_runtime(self, umo)

    def runtime_for_key(self, key: str) -> tuple[str, RuntimeSession] | None:
        return runtime.runtime_for_key(self, key)

    def invalidate_scope(self, scope: str, key: str | None = None) -> None:
        runtime.invalidate_scope(self, scope, key)

    def stats_path_for_key(self, key: str) -> Path:
        return runtime.stats_path_for_key(self, key)

    async def load_stats_for_key(
        self, key: str
    ) -> context_stats.ContextStats | None:
        return await runtime.load_stats_for_key(self, key)

    async def _save_stats(self, umo: str) -> None:
        await runtime.save_stats(self, umo)

    def _schedule_history_cleanup(self) -> None:
        runtime.schedule_history_cleanup(self)

    def _touch_registry(self, event: AstrMessageEvent, umo: str) -> bool:
        return runtime.touch_registry(self, event, umo)

    # ============================================================ 身份与作用域

    @staticmethod
    def _sender_identity(event: AstrMessageEvent) -> tuple[str, str]:
        """当前发送者的 (数字 ID, 昵称)。ID 不可伪造，昵称仅作附注。"""
        info = identity.parse_event_identity(event)
        return info.sender_id, info.sender_name

    @staticmethod
    def _event_actor(event: AstrMessageEvent) -> str:
        """审计里的 actor：工具调用记当前事件的平台 ID。"""
        return identity.parse_event_identity(event).platform_id

    def _origin_for(self, event: AstrMessageEvent) -> origin.Origin | None:
        """这次工具写入的来源记录（PLAN 3.9.1 第 1 条）。

        显示名优先用群名片，没有就用 QQ 名；先按发送者标注的规则清洗，
        再去掉方括号、尖括号这类可能冒充格式的字符。只记会话键的短哈希，
        群号与群名不进记忆文件。
        """
        info = identity.parse_event_identity(event)
        if info.is_group_message:
            kind = origin.KIND_GROUP
        elif info.session_type == registry.KIND_GROUP:
            kind = origin.KIND_GROUP
        elif info.session_type == registry.KIND_PRIVATE:
            kind = origin.KIND_PRIVATE
        else:
            # 既不是群聊也不是私聊（OtherMessage 或格式不符的 UMO）：
            # 规格只允许写"群聊/私聊"，宁可不记来源，也不说错来源
            return None
        name = info.sender_name
        if info.qq_name is not None:
            name = (
                (info.group_card or "").strip()
                or (info.qq_name or "").strip()
                or info.sender_name
            )
        display = prompts.clean_origin_name(name)
        if not info.umo or (not info.sender_id and not display):
            return None
        return origin.Origin(
            kind=kind,
            speaker=info.sender_id,
            name=display,
            ts=time.time(),
            session=origin.session_hash(shared_context.source(event).unified_msg_origin),
        )

    async def _audit_context(self, event: AstrMessageEvent) -> history.AuditContext:
        """审计用的会话上下文：会话键、群名与发送者是否管理员。

        这些字段只进 .audit.jsonl，供管理页显示来源；记忆文件与交给模型的
        内容里都没有它们（PLAN 3.9.1 第 1、2 条）。事件里没有群名时用
        AstrBot 的 event.get_group() 补齐（aiocqhttp 会去平台查一次），
        查不到就留空，不影响写入。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        msg_obj = getattr(event, "message_obj", None)
        group = ""
        if getattr(msg_obj, "group_id", ""):
            group = self._session_label(event)
            if not group:
                getter = getattr(event, "get_group", None)
                if callable(getter):
                    try:
                        info = await provider.maybe_await(getter())
                        group = str(
                            getattr(info, "group_name", "") or ""
                        ).strip()
                    except Exception:  # noqa: BLE001 - 群名只是审计附注
                        group = ""
        return history.AuditContext(
            session=getattr(shared_context.source(event), "unified_msg_origin", umo),
            group=group, admin=self._is_admin_event(event)
        )

    @staticmethod
    def _session_label(event: AstrMessageEvent) -> str:
        """会话的可读名称：群聊取平台提供的群名，私聊取对方昵称。"""
        if isinstance(event, shared_context.MemoryEvent):
            return "共享私聊"
        return identity.session_label(event)

    @staticmethod
    def _mentioned_ids(event: AstrMessageEvent) -> list[str]:
        """本条消息 @ 到的人与被回复消息的发送者（数字 ID），不含机器人自己。"""
        try:
            self_id = str(event.get_self_id() or "")
        except Exception:  # noqa: BLE001
            self_id = ""
        try:
            segments = list(event.get_messages() or [])
        except Exception:  # noqa: BLE001
            return []
        ids: list[str] = []
        for seg in segments:
            if type(seg).__name__ == "Reply":
                raw = getattr(seg, "sender_id", None)
            else:
                raw = getattr(seg, "qq", None)
            uid = str(raw or "").strip()
            if uid.isdigit() and uid != self_id and uid not in ids:
                ids.append(uid)
        return ids

    def _forgetting_on(self) -> bool:
        """记忆遗忘开关，默认开启。开启后长期没被召回或读取的记忆移出索引与
        召回（文件保留在 forgotten/ 下），再被用到时自动恢复；关闭时什么都不动，
        使用统计照常记录。"""
        return self._bool("enable_forgetting", True)

    def _forget_after_days(self) -> int:
        return max(1, self._int("forget_after_days", FORGET_DEFAULT_DAYS))

    def _platform_insts(self) -> list:
        """当前启用的平台适配器；拿不到时返回空列表。"""
        manager = getattr(self.context, "platform_manager", None)
        try:
            getter = getattr(manager, "get_insts", None)
            insts = getter() if callable(getter) else getattr(manager, "platform_insts", [])
        except Exception:  # noqa: BLE001 - 平台管理器的实现随版本变化
            return []
        return list(insts or [])

    def platform_ids(self) -> list[str]:
        """当前启用的机器人（平台适配器）ID，迁移时给管理员选。"""
        ids: list[str] = []
        for inst in self._platform_insts():
            try:
                platform_id = str(getattr(inst.meta(), "id", "") or "")
            except Exception:  # noqa: BLE001
                continue
            if platform_id and platform_id not in ids:
                ids.append(platform_id)
        return ids

    def _guidance(self, umo: str = "") -> str:
        return prompts.memory_guidance(shared=shared_context.is_shared(umo))

    @staticmethod
    def _is_private_event(event: AstrMessageEvent) -> bool:
        """当前事件是不是私聊；群聊与其他会话类型都返回 False。"""
        return identity.is_private_event(event)

    @staticmethod
    def _is_chat_event(event: AstrMessageEvent) -> bool:
        """当前事件是不是私聊或群聊；判断与注释在 core.identity。"""
        return identity.is_chat_event(event)

    @staticmethod
    def _self_file_name(store: memstore.ScopeStore) -> str:
        """在册的 self.md 实际文件名；没有返回空串。

        导入/恢复可能留下大小写不同的写法（如 SELF.md），在大小写敏感的
        文件系统上也要能读进开头块。
        """
        files = store.list_files()
        if self_profile.SELF_FILENAME in files:
            return self_profile.SELF_FILENAME
        return next(
            (name for name in files if self_profile.is_self_name(name)), ""
        )

    def _board_scope(self) -> memstore.ScopeStore:
        return self._store.board_scope()

    def _notebook_scope(self, event: AstrMessageEvent) -> memstore.ScopeStore:
        """事件所在机器人的小本本：身份优先用事件的 platform_id。

        platform_id 取不到时退回 UMO 前缀；AstrBot 正常构造时两者一致。
        """
        return self._store.notebook_scope(identity.platform_key(event))

    def _whisper_scope(self, umo: str) -> memstore.ScopeStore:
        """当前这段对话的悄悄话；目录名是会话目录名（safe_key(UMO)）。"""
        return self._store.whisper_scope(memstore.safe_key(umo))

    def _whisper_grant_seeds(self) -> list[tuple[str, str]]:
        """已有悄悄话数据的私聊对象 (平台 ID, 对方 ID)，供一次性迁移使用。

        只认私聊：群聊的悄悄话不参与授权。登记记录里的平台与对方 ID 最
        可信；没有登记记录的旧目录按目录名还原，并用当前配置里的平台 ID
        核对哈希（平台名里的非 ASCII 字符在目录名里被替换过）。还原不出
        来的旧目录跳过并记日志，绝不拿猜出来的平台写授权。
        """
        records = self._registry.all()
        candidates = self._configured_platform_ids()
        seeds: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for key in self._store.whisper_keys():
            store = self._store.whisper_scope_by_key(key)
            if store is None:
                continue
            if not store.list_files() and not store.forgotten_files():
                continue
            record = records.get(key)
            platform, kind, target = registry.resolve_private_key(key, candidates)
            if record is not None:
                platform = record.platform or platform
                if record.kind != registry.KIND_OTHER:
                    kind = record.kind
                target = record.target or target
            if kind != registry.KIND_PRIVATE or not platform or not target:
                logger.warning(
                    LOG_PREFIX
                    + f"悄悄话授权迁移：无法识别旧目录 {key} 的平台或对方，跳过"
                )
                continue
            pair = (platform, target)
            if pair not in seen:
                seen.add(pair)
                seeds.append(pair)
        return seeds

    def _configured_platform_ids(self) -> list[str]:
        """可用的机器人平台 ID：已加载的适配器 + AstrBot 配置里的 platform 段。

        插件加载发生在平台适配器初始化之前，platform_ids() 这时是空的；
        配置里的 platform 段已经可用，用它补上，供旧悄悄话目录按哈希还原
        真实平台名（如 "Bot-深海小鲸"）。
        """
        ids = list(self.platform_ids())
        section = self._astrbot_config().get("platform")
        if not isinstance(section, list):
            return ids
        for item in section:
            if not isinstance(item, dict):
                continue
            platform_id = str(item.get("id") or "").strip()
            if platform_id and platform_id not in ids:
                ids.append(platform_id)
        return ids

    def _whisper_grant_state(
        self, event: AstrMessageEvent, *, migrate_legacy: bool = True
    ) -> str:
        """当前私聊对象的悄悄话状态；群聊返回空串（群聊不受授权限制）。

        身份取事件 UMO 里的「平台 + 对方 ID」：QQ 私聊的对方 ID 就是 QQ 号。
        管理页、迁移与工具都按同一个键，避免 webchat 这类「会话 ID 不等于
        发送者 ID」的平台上两边对不上。只有群聊返回空串；OtherMessage 或
        格式认不出的会话不能当成群聊放行，按「无」处理：宁可拒绝写入，
        也不能在身份不明时把私密内容写进某段悄悄话。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        info = identity.parse_event_identity(event)
        platform = identity.platform_of(umo)
        target = info.session_target
        if info.is_group:
            return ""
        if not info.is_private:
            return whisper_state.STATE_NONE
        if isinstance(event, shared_context.MemoryEvent):
            return whisper_state.STATE_ON
        state = self._whisper_grants.state(platform, target)
        if (
            not migrate_legacy
            or state != whisper_state.STATE_NONE
            or self._whisper_grants.has_entry(platform, target)
        ):
            return state
        # 旧目录在加载时可能还原不出身份（平台或对方含非 ASCII 字符），
        # 第一次收到消息时补一次迁移：有悄悄话内容就记为只读并落盘。
        # 没登记过、又没有内容的私聊保持「无」。
        store = self._whisper_scope(umo)
        if not store.list_files() and not store.forgotten_files():
            return whisper_state.STATE_NONE
        try:
            self._whisper_grants.set_state(
                platform, target, whisper_state.STATE_READONLY
            )
        except OSError as exc:
            logger.warning(LOG_PREFIX + f"悄悄话授权补记失败：{exc}")
        return whisper_state.STATE_READONLY

    def _scope_for(
        self, event: AstrMessageEvent, scope: str
    ) -> memstore.ScopeStore | None:
        scope = (scope or "").strip().lower()
        if scope == memstore.SCOPE_BOARD:
            return self._board_scope()
        if scope == memstore.SCOPE_NOTEBOOK:
            return self._notebook_scope(event)
        if scope == memstore.SCOPE_WHISPER:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            return self._whisper_scope(umo) if umo else None
        return None

    def _tool_store(
        self, event: AstrMessageEvent, scope: str
    ) -> tuple[memstore.ScopeStore | None, str, str]:
        """记忆工具的作用域解析：返回 (作用域, 归一化名称, 拒绝原因)。

        悄悄话只解析到当前事件所在的这段对话，工具参数里没有会话键可填。
        授权状态限制写入和恢复，显式读取与搜索共用这里的可见范围。
        """
        scope = (scope or "").strip().lower()
        store = self._scope_for(event, scope)
        if store is None:
            return None, scope, SCOPE_ARG_ERROR
        return store, scope, ""

    # ================================================================ 钩子

    @filter.on_waiting_llm_request(priority=-100)
    async def share_text_message(self, event: AstrMessageEvent):
        """只接管已进入默认模型流程的 QQ 文字私聊。"""
        await self.shared.handle(self, event)

    @filter.on_llm_request()
    async def inject_memory(
        self, event: AstrMessageEvent, req: ProviderRequest
    ):
        """请求前的介入点：记忆规范接进系统提示词，开头块与召回块作为本轮
        用户消息的附加内容。默认由 AstrBot 自己决定如何截断、压缩上下文；
        打开「由本插件进行压缩上下文」后由 on_agent_begin 钩子先写摘要。"""
        event = shared_context.memory_event(self, event)
        if isinstance(event, shared_context.MemoryEvent) and req.func_tool:
            # 内部会话没有真实收件人，只开放本插件的记忆工具和沉默。
            for tool in list(req.func_tool.tools):
                if tool.name not in shared_context.TOOLS:
                    req.func_tool.remove_tool(tool.name)
        try:
            await injection_flow.process_request(self, event, req)
        except Exception:  # noqa: BLE001 - 插件缺陷不能拖垮 LLM 请求链路
            logger.exception(LOG_PREFIX + "on_llm_request 处理失败，本轮跳过记忆注入")

    # 以下方法保留为薄包装：测试与管理页按名字调用，实现都在 core.injection_flow。

    async def _process_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        await injection_flow.process_request(self, event, req)

    @staticmethod
    def _is_handoff_review(event: AstrMessageEvent) -> bool:
        return injection_flow.is_handoff_review(event)

    async def _index_block(
        self,
        rt: RuntimeSession,
        event: AstrMessageEvent,
        contexts: list[dict] | None = None,
        *,
        record_usage: bool = False,
    ) -> str | None:
        return await injection_flow.index_block(
            self, rt, event, contexts, record_usage=record_usage
        )

    async def _recall_message(
        self,
        event: AstrMessageEvent,
        umo: str,
        query: str,
        rt: RuntimeSession | None = None,
        *,
        record_usage: bool = True,
    ) -> str | None:
        return await injection_flow.recall_message(
            self, event, umo, query, rt, record_usage=record_usage
        )

    def _now_block(
        self,
        event: AstrMessageEvent,
        moment: float | None = None,
        rt: RuntimeSession | None = None,
    ) -> str:
        return injection_flow.build_now_block(self, event, moment, rt)

    async def _board_notices(
        self, now: float | None = None
    ) -> list[injection.BoardNotice]:
        return await injection_flow.board_notices(self, now)

    @staticmethod
    def _attach_temp_part(req: ProviderRequest, block: str, marker: str) -> None:
        injection_flow.attach_temp_part(req, block, marker)

    def _label_sender(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        injection_flow.label_sender(event, req)

    def notice_expired(self, expires: str, now: float | None = None) -> bool:
        return injection_flow.notice_expired(self, expires, now)

    async def _maybe_remind(
        self,
        req: ProviderRequest,
        rt: RuntimeSession,
        umo: str,
        *,
        event: AstrMessageEvent,
        truncated: bool,
        estimate: int,
    ) -> None:
        await injection_flow.maybe_remind(
            self,
            req,
            rt,
            umo,
            event=event,
            truncated=truncated,
            estimate=estimate,
        )

    async def _restore_identities(
        self, event: AstrMessageEvent, umo: str, query: str
    ) -> None:
        await injection_flow.restore_identities(self, event, umo, query)

    # ============================================================ 遗忘

    def _maybe_forget(self, event: AstrMessageEvent, now: float) -> None:
        runtime.maybe_forget(self, event, now)

    async def _forget_sweep(
        self, targets: list[tuple[str, str, memstore.ScopeStore]], now: float
    ) -> int:
        return await runtime.forget_sweep(self, targets, now)

    # ============================================================ 角色判定

    @staticmethod
    def _is_admin_event(event: AstrMessageEvent) -> bool:
        """发送者是不是 AstrBot 管理员；事件没有管理员接口时返回 False。"""
        checker = getattr(event, "is_admin", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:  # noqa: BLE001 - 判定失败按非管理员处理
                return False
        return str(getattr(event, "role", "") or "").strip().lower() == "admin"

    # ============================================================ 模型调用链

    def tidy_model_options(self) -> list[dict]:
        return provider.tidy_model_options(self)

    def tidy_model_state(self) -> dict:
        return provider.tidy_model_state(self)

    def set_tidy_timeout(self, raw: object) -> dict:
        return provider.set_tidy_timeout(self, raw)

    async def _generate_with_provider(self, provider_id: str, prompt: str):
        return await provider.generate_with_provider(self, provider_id, prompt)

    async def call_tidy_model(
        self, prompt: str, model: dict | None = None
    ) -> tuple[str | None, list[str]]:
        return await provider.call_tidy_model(
            self, prompt, model, resolve_timeout=resolve_tidy_timeout
        )

    def _astrbot_config(self, umo: str | None = None) -> dict:
        """读取 AstrBot 的全局/会话配置；取不到时返回空字典。

        跟随 AstrBot 取上下文窗口时从这里读。AstrBot 的配置结构随版本
        变化，任何异常都按"没这一项"处理，不影响其他功能。
        """
        try:
            getter = getattr(self.context, "get_config", None)
            if not callable(getter):
                return {}
            conf = getter(umo=umo) if umo else getter()
            return conf if isinstance(conf, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def expiry_timezone(self):
        return provider.expiry_timezone(self)

    def _astrbot_turn_limit(self, umo: str | None = None) -> int:
        return provider.astrbot_turn_limit(self, umo)

    async def _resolve_window_for(self, umo: str | None) -> tuple[int, str]:
        return await provider.resolve_window_for(self, umo)

    def _astrbot_window(self, provider_inst, umo: str | None) -> tuple[int, str]:
        return provider.astrbot_window(self, provider_inst, umo)

    async def context_status(self, umo: str | None = None) -> dict:
        status = await provider.context_status(self, umo)
        percent = compression.threshold_percent(self)
        status["compressionPercent"] = percent
        status["warningPercent"] = reminder.warning_percent(percent)
        return status

    @filter.on_llm_response()
    async def record_usage(self, event: AstrMessageEvent, resp: LLMResponse):
        """provider 返回真实用量时记下来，供 /mb_status 与上下文面板展示。"""
        await provider.record_usage(self, event, resp)

    @filter.on_agent_begin()
    async def compress_context_by_session_model(
        self, event: AstrMessageEvent, run_context
    ):
        """上下文接近上限时，用当前会话模型写摘要并替换 run_context.messages。

        AstrBot 的 ContextManager 在这个钩子之后才截断或压缩；摘要失败时
        core.compression 不替换，交给 AstrBot 自己兜底。
        """
        await compression.maybe_compress(self, event, run_context)

    @filter.on_agent_done()
    async def suppress_silence_reply(
        self, event: AstrMessageEvent, run_context, llm_response: LLMResponse
    ):
        """本轮调用过 silence 时清空最终回复，不改 run_context.messages。

        run_context 只是 AstrBot 钩子签名的一部分：工具调用与结果已经写进
        历史，这里刻意一个字段都不动。
        """
        silence_state.suppress(event, llm_response)

    # ============================================================ 沉默工具

    @filter.llm_tool(name="silence")
    async def silence(self, event: AstrMessageEvent) -> str:
        """结束本回合，不产生任何回复正文。

        想安静地结束、不打扰对方时调用；调用后本轮立即结束，不要再说话。
        """
        return silence_state.request(self, event)

    # ============================================================ 记忆工具

    @filter.llm_tool(name="memory_read")
    async def memory_read(
        self, event: AstrMessageEvent, scope: str, file: str = "MEMORY.md"
    ) -> str:
        """读取记忆文件的完整内容。

        Args:
            scope(string): 作用域：board、notebook 或 whisper
            file(string): 文件名，可省略 .md，默认 MEMORY.md
        """
        event = shared_context.memory_event(self, event)
        return await tools_read.memory_read(self, event, scope, file)

    @filter.llm_tool(name="memory_search")
    async def memory_search(
        self,
        event: AstrMessageEvent,
        query: str,
        scope: str = "all",
        mode: str = "all",
        file: str = "",
        start_date: str = "",
        end_date: str = "",
    ) -> str:
        """搜索记忆的标题、元数据或正文；返回正文命中段落及相邻段落。

        Args:
            query(string): 搜索词，可用空格分隔多个词
            scope(string): board、notebook、whisper 或 all（默认）
            mode(string): all（默认，所有词都命中）或 any（命中任一）
            file(string): 可选，精确文件名，可省略 .md
            start_date(string): 可选，更新日期下限，YYYY-MM-DD（含当天）
            end_date(string): 可选，更新日期上限，YYYY-MM-DD（含当天）
        """
        event = shared_context.memory_event(self, event)
        return await tools_read.memory_search(
            self, event, query, scope, mode, file, start_date, end_date
        )

    # ------------------------------------------------------------ 写工具

    def _bot_name(self, event: AstrMessageEvent) -> str:
        """留言板代发署名里的机器人名。

        AstrBot 4.29.4 的事件没有公开的机器人昵称接口；先找平台实例上
        适配器自己提供的名称字段，取不到就用这个机器人在这个 AstrBot 里的
        platform_id（如 Bot-深海小鲸），不再退回 QQ 号（PLAN 3.9.5）。
        """
        # 这里故意不走 core.identity：它会把平台 ID strip，而这里要与
        # 适配器 meta().id 精确比较；先保留原始值，返回时再 strip。
        try:
            getter = getattr(event, "get_platform_id", None)
            platform_id = str(getter() if callable(getter) else "")
        except Exception:  # noqa: BLE001
            platform_id = ""
        try:
            for inst in self._platform_insts():
                meta = inst.meta()
                if str(getattr(meta, "id", "") or "") != platform_id:
                    continue
                for attr in ("bot_name", "self_name", "self_nickname"):
                    value = str(getattr(inst, attr, "") or "").strip()
                    if value:
                        return value
        except Exception:  # noqa: BLE001 - 平台实现不可控，取不到就退回 platform_id
            pass
        return platform_id.strip() or "机器人"

    @filter.llm_tool(name="memory_write")
    async def memory_write(
        self,
        event: AstrMessageEvent,
        scope: str,
        file: str,
        type: str = "",
        description: str = "",
        content: str = "",
        expires: str = "",
    ) -> str:
        """新建记忆文件，或整篇重写已有文件；重写前先 memory_read 最新版本。

        Args:
            scope(string): 作用域：board、notebook 或 whisper
            file(string): 文件名，可省略 .md
            type(string): 类型 person/agreement/note（日记用 memory_edit）；留言板不填
            description(string): 一句话摘要，说明何时该读全文
            content(string): 完整正文，不含 frontmatter
            expires(string): 可选到期日 YYYY-MM-DD，只限留言板
        """
        event = shared_context.memory_event(self, event)
        return await tools_write.memory_write(
            self, event, scope, file, type, description, content, expires
        )

    @filter.llm_tool(name="memory_edit")
    async def memory_edit(
        self,
        event: AstrMessageEvent,
        scope: str,
        file: str,
        mode: str = "append",
        old_text: str = "",
        new_text: str = "",
        description: str = "",
    ) -> str:
        """局部修改已有记忆：replace 精确替换、append 追加、section 替换小节正文。
        replace 的 old_text 须恰好出现一次；append 可指定小节。日记用
        scope=notebook、file=journal（只追加）。

        Args:
            scope(string): 作用域：board、notebook 或 whisper
            file(string): 文件名，可省略 .md；日记填 journal（仅小本本）
            mode(string): replace、append 或 section，默认 append
            old_text(string): replace 的原文；section 的小节标题（必填）；append 的标题可空。标题可省略 # 前缀
            new_text(string): 新内容；append 与日记为追加正文
            description(string): 可选，同时更新一句话摘要
        """
        event = shared_context.memory_event(self, event)
        return await tools_write.memory_edit(
            self, event, scope, file, mode, old_text, new_text, description
        )

    @filter.llm_tool(name="memory_delete")
    async def memory_delete(
        self,
        event: AstrMessageEvent,
        scope: str,
        file: str,
        reason: str = "",
    ) -> str:
        """删除记忆文件：移入回收站，原因记进审计。

        Args:
            scope(string): 作用域：board、notebook 或 whisper
            file(string): 要删除的文件名，可省略 .md
            reason(string): 删除原因，写进审计记录
        """
        event = shared_context.memory_event(self, event)
        return await tools_write.memory_delete(self, event, scope, file, reason)

    @filter.llm_tool(name="memory_now")
    async def memory_now(
        self,
        event: AstrMessageEvent,
        mood: str = "",
        status: str = "",
        expires: str = "",
        remove: int = 0,
    ) -> str:
        """更新心情与近况，所有私聊共用，只在私聊生效。

        心情覆盖旧的，只写情绪，不要复述发生了什么；近况写打算，最多
        5 条，超出挤掉最旧的，可按序号删。

        Args:
            mood(string): 新心情；留空不改
            status(string): 新近况；留空不加
            expires(string): 到期时间，如 30分钟、11-28 20:00
            remove(int): 删第几条（按显示序号）；0 不删
        """
        event = shared_context.memory_event(self, event)
        return await tools_write.memory_now(self, event, mood, status, expires, remove)

    # ============================================================ 管理指令

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("mb_status")
    async def show_status(self, event: AstrMessageEvent):
        """查看鲸群记忆当前会话的记忆与上下文状态。"""
        yield event.plain_result(
            "\n".join(await status.status_lines(self, event))
        )

    async def astrbot_summary(self, umo: str) -> str:
        return await status.astrbot_summary(self, umo)

    async def terminate(self):
        """卸载/重载时：撤下 WebUI 接口、取消后台扫描任务、登记簿落盘。

        上下文统计与记忆在每次变更时已即时落盘。
        """
        self.dashboard.unregister()
        await self.shared.close()
        # 先停整理任务：否则插件重载后旧实例的后台任务还会继续跑，
        # 写同一份 tidy/<作用域>.task.json，把新实例的方案覆盖掉
        await self.dashboard.stop_background()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await runtime.flush_registry(self)
