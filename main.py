"""鲸群记忆 —— 为 AstrBot 重新设计的长期记忆系统。

核心理念：真相在磁盘，上下文只带索引，细节按需取回；上下文的截断与压缩
完全交给 AstrBot 的「上下文管理策略」，插件不再改动对话历史。

分层约定：
    main.py     —— 平台适配层（本文件）：钩子、LLM 工具、指令、provider 调用
    web_api.py  —— WebUI 记忆管理页的后端接口（页面在 pages/memory）
    core/       —— 纯逻辑：三层记忆库、索引、召回、token 估算、上下文统计、
                   会话登记、记忆整理

注入位置（PLAN 3.8.1，依据 AstrBot 4.29.4 源码）：
- 记忆规范（静态指令）接在 req.system_prompt 后面。AstrBot 把它作为开头
  唯一的 system 消息（tool_loop_agent_runner 第 324-328 行），按轮数截断
  时开头 system 消息整体保留（truncator _split_system_rest），回存历史时
  第一条 system 消息被跳过（agent_sub_stages/internal.py 第 517-520 行）。
- 开头块（索引、私聊档案）与每轮召回块都放进 req.extra_user_content_parts，
  带 _no_save 标记：它们随本轮用户消息一起进入请求（entities.assemble_context），
  属于最新的一轮，截断与压缩都保留；AstrBot 的摘要压缩只把最旧轮次发给
  摘要模型（round_utils.split_into_rounds），所以索引与档案不会被压缩进
  摘要；回存历史时按内容块丢弃（message.model_dump +
  dump_messages_with_checkpoints），不会在平台历史里逐轮累积。
  开头块不放系统提示词，是因为摘要压缩会把开头 system 消息当成最旧一轮
  一起喂给摘要模型，摘要又会被 AstrBot 持久化；把索引与档案留在最新一轮
  才能同时满足"不被截断/摘要"和"不进历史"。

兼容性立场：只依赖 @filter.on_llm_request() / @filter.on_llm_response() /
@filter.llm_tool() 等公开插件接口、不 monkey-patch。跟随 AstrBot 取上下文
窗口时要读 AstrBot 内部配置和模型表，相关 import 全部包在 try 里：
取不到就跳过那一级，插件照常加载。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .core import (
    context_stats,
    expiry,
    history,
    injection,
    insights,
    journal,
    journal_reminder,
    memstore,
    now as now_state,
    origin,
    prompts,
    recall,
    registry,
    reminder,
    self_profile,
    tidy,
    tokens,
    turns,
    whisper_state,
    writer,
)
from .web_api import MemoryDashboard

PLUGIN_NAME = "astrbot_plugin_memory_pod"
LOG_PREFIX = "[memory_pod] "

# 管理页手动整理调用模型失败时的尝试次数（不再有配置项）。
CONSOLIDATE_RETRIES = 2
# 整理单次调用的超时。管理员在管理页选"默认"时按提示词长度推算：每 100 字
# 给 1 秒，最少 3 分钟、最多 10 分钟——一批最多 6 万字正文，慢模型也要
# 170 秒以上，固定 120 秒必然超时。超时后的第二次尝试放宽到 1.5 倍。
TIDY_TIMEOUT_CHARS_PER_SECOND = 100
TIDY_TIMEOUT_MIN = 180
TIDY_TIMEOUT_MAX = 600
TIDY_TIMEOUT_RETRY_FACTOR = 1.5
TIDY_TIMEOUT_RETRY_MAX = 900


def resolve_tidy_timeout(prompt: str, setting: dict | None) -> float | None:
    """这一次整理调用该等多少秒；None 表示不限时。

    setting 来自管理页（core.tidy.normalize_timeout 校验过）：
    auto 按提示词长度推算，none 不限时，fixed/custom 用选定或填入的秒数。
    """
    mode = str((setting or {}).get("mode") or "auto")
    if mode == "none":
        return None
    if mode in ("fixed", "custom"):
        seconds = (setting or {}).get("seconds")
        if isinstance(seconds, (int, float)) and seconds > 0:
            return float(seconds)
    size = len(prompt or "")
    return float(
        min(max(size / TIDY_TIMEOUT_CHARS_PER_SECOND, TIDY_TIMEOUT_MIN), TIDY_TIMEOUT_MAX)
    )
# 拿不到本轮工具声明时（结构异常等）估算工具 schema 的兜底余量；
# 正常路径按 req.func_tool 的实际 schema 序列化后实测。
TOOL_SCHEMA_ALLOWANCE = 800
SCOPE_ARG_ERROR = "scope 参数必须是 board、notebook 或 whisper。"
# 会话运行时缓存上限（LRU 淘汰，仅内存快照，磁盘状态不受影响）。
MAX_RUNTIME_SESSIONS = 256
# 配置页把这几个开关收在「长期记忆」分组下（为了缩进），读配置时兼容两种写法
CONFIG_GROUP = "memory"
# 遗忘扫描：每个作用域目录至多每隔这么久扫一次（秒）；默认多久没用到算遗忘（天）
FORGET_SWEEP_INTERVAL = 6 * 3600
FORGET_DEFAULT_DAYS = 90
# 召回块与写记忆提醒的 _no_save 数据声明；同一条请求被重复处理时据此避免重复追加。
RECALL_MARKER = recall.RECALL_BLOCK_OPEN
REMINDER_MARKER = reminder.REMINDER_BLOCK_OPEN
# 写记忆提醒的默认轮数间隔（配置 memory_reminder_turns）
DEFAULT_REMINDER_TURNS = 10


def _content_sha1(content: str) -> str:
    """记忆正文的内容摘要；开头块快照用它检测档案有没有被改过。"""
    return hashlib.sha1((content or "").encode("utf-8")).hexdigest()


def tool_schema_cost(toolset, estimator: tokens.TokenEstimator) -> int:
    """实测本轮声明的工具 schema 占用；没有工具为 0，读取失败退回固定余量。

    provider 发给 API 的就是 openai_schema() 的序列化结果（其余厂商格式
    同量级），照实测比猜一个常数可靠——工具的数量和描述长短因装的插件
    而异，差距可以数以千计。
    """
    if toolset is None:
        return 0
    try:
        if toolset.empty():
            return 0
        payload = json.dumps(toolset.openai_schema(), ensure_ascii=False)
        return estimator.text(payload)
    except Exception:  # noqa: BLE001
        return estimator.scale(TOOL_SCHEMA_ALLOWANCE)


@dataclass
class RuntimeSession:
    """一个会话的内存态：开头块快照与最近一次请求的上下文统计。

    开头块在对话开始时读盘一次、之后复用快照（prompt caching 按前缀匹配，
    开头的注入内容一变，整段历史的缓存全部失效）。对话中途模型新写的
    记忆只落盘、不刷新快照——需要时由每轮的相关记忆召回带上全文。
    对话切换、重置、管理员在 WebUI 改动记忆、检测到 AstrBot 截断或压缩
    改动了历史开头时刷新快照（那时提示词缓存本来就已经失效）。此外每天
    的第一轮也刷新一次，让过期的留言板告示最晚第二天撤下（PLAN 3.9.2）。
    两个例外：留言板的任何改动马上刷新所有会话（PLAN 3.9.2 第 5 条）；
    小本本的 agreement 是对机器人自己的要求，管理员写下的要马上对所有
    会话生效（PLAN 3.10.1 继承 3.9.1 第 5 条）。
    """

    # 快照锚定的对话 id；变了说明换了对话或被重置
    cid: str = ""
    index_block: str | None = None
    index_loaded: bool = False
    # 生成快照时的本地日期；跨天后第一轮重建（按 AstrBot 配置的时区算）
    index_day: date | None = None
    # 生成快照时的"日记日"；到日界后的第一轮也要重建，今天/昨天的
    # 日记文件名与日记提醒都按它算（PLAN 3.13.5）
    index_journal_day: date | None = None
    # 私聊人物档案的快照签名（(pin, 平台, 发送者)）；身份变了就重建
    index_pin_key: tuple = ()
    # 开头块里已钉住的人物档案：ref -> 注入时的内容摘要（检测快照后的修改）
    index_pinned: dict[str, str] = field(default_factory=dict)
    # 开头块索引里实际出现过的文件引用；指针行据此决定是否附描述
    index_refs: set[str] = field(default_factory=set)
    # 构建本次开头块时真正带全文的文件：ref -> 内容 sha1
    index_seen: dict[str, str] = field(default_factory=dict)
    # 模型看过全文的记忆：ref -> 内容 sha1。整篇重写前必须命中当前内容
    #（PLAN 3.8.4），换对话或重置时清空。
    seen: dict[str, str] = field(default_factory=dict)
    # 本会话经过的对话请求数；写记忆提醒按它判断"每 N 轮"
    turn_count: int = 0
    # 上一次注入的心情近况块里显示的近况（按显示顺序，1 是最新）。
    # memory_now 按序号删时用它定位；请求期间到期或另一个私聊改了列表，
    # 也不会把序号错位到另一条上（PLAN 3.13.4）。
    now_statuses: tuple = ()
    # 上下文触发的提醒已经发过；AstrBot 截断/压缩后或回到安全水位后复位
    reminder_sent: bool = False
    # 构建快照时历史开头的指纹；None 表示当时还没有历史，下一轮补记
    history_head: str | None = None
    # 最近一次请求的估算分项、总额与提供商上报值（供 /mb_status 与面板）
    stats: context_stats.ContextStats = field(
        default_factory=context_stats.ContextStats
    )

    def clear_index(self) -> None:
        """作废开头块快照以及随快照生成的人物档案与索引引用集合。"""
        self.index_block = None
        self.index_loaded = False
        self.index_day = None
        self.index_journal_day = None
        self.index_pin_key = ()
        self.index_pinned = {}
        self.index_refs = set()
        self.index_seen = {}
        self.history_head = None


class MemoryPodPlugin(Star):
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
        rt = self._sessions.get(umo)
        if rt is not None:
            self._sessions.move_to_end(umo)
            return rt
        rt = RuntimeSession()
        stats = await self.load_stats_for_key(memstore.safe_key(umo))
        if stats is not None:
            rt.stats = stats
        self._sessions[umo] = rt
        while len(self._sessions) > MAX_RUNTIME_SESSIONS:
            self._sessions.popitem(last=False)
        return rt

    def _invalidate_index_cache(self, umo: str | None) -> None:
        """作废索引快照，下次请求从磁盘重读。umo 为 None 时作废全部会话
        （留言板与小本本的变更对所有会话可见）。"""
        if umo is None:
            targets = list(self._sessions.values())
        else:
            rt = self._sessions.get(umo)
            targets = [rt] if rt is not None else []
        for rt in targets:
            rt.clear_index()

    def _invalidate_pinned(self, scope: str, files: list[str]) -> None:
        """档案被删除或移入遗忘后，作废把它钉在开头块的快照。

        普通修改不走这里：主流程要把最新内容附在本轮召回块里并注明，
        直到下次快照刷新；删除/遗忘没有最新全文可附，继续注入旧内容
        等于让用户删不掉。
        """
        refs = {f"{scope}/{file}" for file in files if file}
        if not refs:
            return
        for rt in self._sessions.values():
            if refs & set(rt.index_pinned):
                rt.clear_index()

    def runtime_for_key(self, key: str) -> tuple[str, RuntimeSession] | None:
        """按会话目录名找到已加载的运行时（WebUI 改动后同步内存态用）。"""
        for umo, rt in self._sessions.items():
            if memstore.safe_key(umo) == key:
                return umo, rt
        return None

    def invalidate_scope(self, scope: str, key: str | None = None) -> None:
        """管理页改动记忆后作废相应的开头块快照。

        留言板与小本本对所有会话可见，作废全部快照；悄悄话只作废对应会话。
        属于其他会话的悄悄话不对应任何运行时，也就不需要作废。
        """
        if scope in (memstore.SCOPE_BOARD, memstore.SCOPE_NOTEBOOK):
            self._invalidate_index_cache(None)
            return
        if scope == memstore.SCOPE_WHISPER and key:
            found = self.runtime_for_key(key)
            if found is not None:
                self._invalidate_index_cache(found[0])

    def stats_path_for_key(self, key: str) -> Path:
        return self._state_dir / "context" / f"{key}.json"

    def _stats_path(self, umo: str) -> Path:
        return self.stats_path_for_key(memstore.safe_key(umo))

    async def load_stats_file(
        self, path: Path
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
        self, key: str
    ) -> context_stats.ContextStats | None:
        return await self.load_stats_file(self.stats_path_for_key(key))

    async def _save_stats(self, umo: str) -> None:
        rt = self._sessions.get(umo)
        if rt is not None:
            await self.save_stats_file(self._stats_path(umo), rt.stats)

    async def save_stats_file(
        self, path: Path, stats: context_stats.ContextStats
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

    def _spawn(self, coro, desc: str):
        """启动后台任务并保留引用（插件卸载时统一取消）。"""
        task = asyncio.create_task(coro, name=f"memory_pod:{desc}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _schedule_history_cleanup(self) -> None:
        """每 6 小时在后台清理一次各作用域的历史与回收站。

        ScopeStore 自己也会按间隔兜住，所以即便这里偶尔多调度一次，
        每个作用域最多还是每 6 小时清一次；清理全程在工作线程里。
        """
        # 配置页里改过保留期时，已缓存的作用域也跟着生效
        self._store.set_retention(
            self._int("history_keep_days", history.DEFAULT_KEEP_DAYS),
            self._int("trash_keep_days", history.DEFAULT_KEEP_DAYS),
        )
        now = time.time()
        if now - self._history_cleanup_at < history.CLEANUP_INTERVAL:
            return
        self._history_cleanup_at = now
        self._spawn(self._cleanup_history(now), "history-cleanup")

    async def _cleanup_history(self, now: float) -> None:
        try:
            # 作用域对象在事件循环里取好再进线程：同一目录只能有一个实例
            scopes = self._store.scopes_for_cleanup()
            await asyncio.to_thread(self._store.cleanup_history, now, scopes)
        except Exception:  # noqa: BLE001 - 清理失败不能影响对话
            logger.warning(LOG_PREFIX + "历史与回收站清理失败", exc_info=True)

    def _touch_registry(self, event: AstrMessageEvent, umo: str) -> bool:
        """登记会话活跃；返回是否需要落盘。登记失败不影响请求。"""
        try:
            return self._registry.touch(
                memstore.safe_key(umo), umo, self._session_label(event)
            )
        except Exception:  # noqa: BLE001
            logger.debug(LOG_PREFIX + "会话登记失败", exc_info=True)
            return False

    async def _flush_registry(self) -> None:
        try:
            await asyncio.to_thread(self._registry.flush)
        except OSError as exc:
            logger.warning(LOG_PREFIX + f"会话登记簿写盘失败：{exc}")

    # ============================================================ 身份与作用域

    @staticmethod
    def _sender_identity(event: AstrMessageEvent) -> tuple[str, str]:
        """当前发送者的 (数字 ID, 昵称)。ID 不可伪造，昵称仅作附注。"""
        sender_id = ""
        try:
            sender_id = str(event.get_sender_id() or "").strip()
        except Exception:  # noqa: BLE001
            pass
        name = ""
        try:
            name = str(event.get_sender_name() or "").strip()
        except Exception:  # noqa: BLE001
            pass
        return sender_id, name

    @staticmethod
    def _event_actor(event: AstrMessageEvent) -> str:
        """审计里的 actor：工具调用记当前事件的平台 ID。"""
        try:
            return str(event.get_platform_id() or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _origin_for(self, event: AstrMessageEvent) -> origin.Origin | None:
        """这次工具写入的来源记录（PLAN 3.9.1 第 1 条）。

        显示名优先用群名片，没有就用 QQ 名；先按发送者标注的规则清洗，
        再去掉方括号、尖括号这类可能冒充格式的字符。只记会话键的短哈希，
        群号与群名不进记忆文件。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        sender_id, sender_name = self._sender_identity(event)
        qq_name, group_card, is_group = self._sender_raw_fields(event)
        if is_group:
            kind = origin.KIND_GROUP
        else:
            _, session_kind, _ = registry.parse_umo(umo)
            if session_kind == registry.KIND_GROUP:
                kind = origin.KIND_GROUP
            elif session_kind == registry.KIND_PRIVATE:
                kind = origin.KIND_PRIVATE
            else:
                # 既不是群聊也不是私聊（OtherMessage 或格式不符的 UMO）：
                # 规格只允许写"群聊/私聊"，宁可不记来源，也不说错来源
                return None
        name = sender_name
        if qq_name is not None:
            name = (group_card or "").strip() or (qq_name or "").strip() or sender_name
        display = prompts.clean_origin_name(name)
        if not umo or (not sender_id and not display):
            return None
        return origin.Origin(
            kind=kind,
            speaker=sender_id,
            name=display,
            ts=time.time(),
            session=origin.session_hash(umo),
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
                        info = await self._maybe_await(getter())
                        group = str(
                            getattr(info, "group_name", "") or ""
                        ).strip()
                    except Exception:  # noqa: BLE001 - 群名只是审计附注
                        group = ""
        return history.AuditContext(
            session=umo, group=group, admin=self._is_admin_event(event)
        )

    @staticmethod
    def _sender_raw_fields(
        event: AstrMessageEvent,
    ) -> tuple[str | None, str | None, bool]:
        """从平台原始事件提取 (QQ昵称, 群名片, 是否群聊)。

        OneBot（aiocqhttp）的 sender.nickname 是 QQ 昵称、sender.card 是
        群名片；AstrBot 的 MessageMember 只保留了"群名片优先"的单一名称，
        所以这两个字段必须从 raw_message 里取。取不到时返回 (None, None, …)，
        标注退化为通用的 名称｜ID 形式。
        """
        msg_obj = getattr(event, "message_obj", None)
        is_group = bool(getattr(msg_obj, "group_id", "") or "")
        raw = getattr(msg_obj, "raw_message", None)
        raw_sender = None
        if isinstance(raw, dict):
            raw_sender = raw.get("sender")
        if raw_sender is None:
            raw_sender = getattr(raw, "sender", None)
        if isinstance(raw_sender, dict) and (
            "nickname" in raw_sender or "card" in raw_sender
        ):
            qq_name = str(raw_sender.get("nickname") or "")
            group_card = str(raw_sender.get("card") or "")
            return qq_name, group_card, is_group
        return None, None, is_group

    @classmethod
    def _session_label(cls, event: AstrMessageEvent) -> str:
        """会话的可读名称：群聊取平台提供的群名，私聊取对方昵称。"""
        msg_obj = getattr(event, "message_obj", None)
        group = getattr(msg_obj, "group", None)
        group_name = str(getattr(group, "group_name", "") or "").strip()
        if group_name and group_name.upper() != "N/A":
            return group_name
        if getattr(msg_obj, "group_id", ""):
            return ""
        return cls._sender_identity(event)[1]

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
        return prompts.memory_guidance()

    @staticmethod
    def _platform_of(umo: str) -> str:
        platform, _, _ = registry.parse_umo(umo)
        return platform or str(umo or "").split(":", 1)[0] or "unknown"

    @staticmethod
    def _is_private_event(event: AstrMessageEvent) -> bool:
        """当前事件是不是私聊；群聊与其他会话类型都返回 False。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        _, kind, _ = registry.parse_umo(umo)
        return kind == registry.KIND_PRIVATE

    @staticmethod
    def _is_chat_event(event: AstrMessageEvent) -> bool:
        """当前事件是不是私聊或群聊。

        self.md 只按用户 2026-11-27 的决定进这两种会话的开头块；
        OtherMessage（如 KOOK 的广播频道）和认不出来源的会话不注入，
        免得把私密设定放进范围不明的地方。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        _, kind, _ = registry.parse_umo(umo)
        return kind in (registry.KIND_PRIVATE, registry.KIND_GROUP)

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
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        platform = self._event_actor(event) or self._platform_of(umo)
        return self._store.notebook_scope(platform)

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

    def _whisper_grant_state(self, event: AstrMessageEvent) -> str:
        """当前私聊对象的悄悄话状态；群聊返回空串（群聊不受授权限制）。

        身份取事件 UMO 里的「平台 + 对方 ID」：QQ 私聊的对方 ID 就是 QQ 号。
        管理页、迁移与工具都按同一个键，避免 webchat 这类「会话 ID 不等于
        发送者 ID」的平台上两边对不上。只有群聊返回空串；OtherMessage 或
        格式认不出的会话不能当成群聊放行，按「无」处理：宁可拒绝写入，
        也不能在身份不明时把私密内容写进某段悄悄话。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        platform, kind, target = registry.parse_umo(umo)
        if kind == registry.KIND_GROUP:
            return ""
        if kind != registry.KIND_PRIVATE:
            return whisper_state.STATE_NONE
        if not platform:
            platform = self._platform_of(umo)
        state = self._whisper_grants.state(platform, target)
        if state != whisper_state.STATE_NONE or self._whisper_grants.has_entry(
            platform, target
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

        悄悄话只解析到当前事件所在的这段对话，工具参数里没有会话键可填，
        所以模型碰不到别的对话的悄悄话（PLAN 3.8.3 第 1 条）。
        """
        scope = (scope or "").strip().lower()
        store = self._scope_for(event, scope)
        if store is None:
            return None, scope, SCOPE_ARG_ERROR
        return store, scope, ""

    # ================================================================ 钩子

    @filter.on_llm_request()
    async def inject_memory(
        self, event: AstrMessageEvent, req: ProviderRequest
    ):
        """请求前的介入点：记忆规范接进系统提示词，开头块与召回块作为本轮
        用户消息的附加内容。AstrBot 之后如何截断、压缩上下文由它自己决定。"""
        try:
            await self._process_request(event, req)
        except Exception:  # noqa: BLE001 - 插件缺陷不能拖垮 LLM 请求链路
            logger.exception(LOG_PREFIX + "on_llm_request 处理失败，本轮跳过记忆注入")

    async def _process_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        # 其他插件自行发起的模型调用（event.request_llm，不带对话也没有历史）
        # 同样经过这个钩子：它不是本会话的对话请求，不注入也不碰快照
        if getattr(req, "conversation", None) is None and not (req.contexts or []):
            return
        rt = await self._runtime(umo)
        now = time.time()
        if self._touch_registry(event, umo):
            await self._flush_registry()
        # 只读地看一眼 AstrBot 交给我们的历史：插件不改写 req.contexts
        contexts = [m for m in (req.contexts or []) if isinstance(m, dict)]

        # ---- 对话切换 / 重置：快照、"看过"记录与提醒轮次都从零开始 ----
        cid = await self._conversation_id(event, req)
        if cid != rt.cid or not contexts:
            rt.cid = cid
            rt.clear_index()
            # 新对话的模型没有上一段对话的记忆，整篇重写前要重新读
            rt.seen.clear()
            # "每隔 N 轮"按对话计数；旧对话的上下文提醒也不该压住新对话
            rt.turn_count = 0
            rt.reminder_sent = False

        # ---- AstrBot 截断或压缩改动了历史开头：快照同样作废 ----
        # 这时提示词缓存本来就已经失效，重建开头块不会额外损失缓存。
        head = context_stats.history_head(contexts)
        truncated = False
        if rt.index_loaded:
            if rt.history_head is None:
                # 建快照时还没有历史；第一段历史出现时补记锚点，不重建
                if head:
                    rt.history_head = head
            elif head != rt.history_head:
                truncated = True
                logger.info(
                    LOG_PREFIX
                    + f"会话 {umo} 的历史开头被 AstrBot 截断或压缩改动，"
                    "开头块快照重建"
                )
                rt.clear_index()

        # 召回打分用用户原话：取在加发送者标注之前
        query = str(req.prompt or "")

        # ---- 发送者标注：注入数字 ID，让记人不依赖可变可冒用的昵称 ----
        self._label_sender(event, req)

        memory_on = self._bool("enable_memory", True)

        if memory_on:
            # 关闭记忆后不再动磁盘：历史与回收站的保留期清理也不跑
            self._schedule_history_cleanup()
            # 被遗忘的身份必选档案先恢复，开头块和本轮召回才能拿到全文；
            # 也要赶在遗忘扫描之前，恢复会记为刚用过，不能再被扫出去
            await self._restore_identities(event, umo, query)
            # ---- 遗忘扫描：长期没用到的记忆退出索引与召回（后台，按目录节流） ----
            self._maybe_forget(event, now)

        # ---- 开头块（对话内快照；新对话、历史开头变化、WebUI 改动后重读） ----
        opening = ""
        if memory_on:
            opening = await self._index_block(rt, event, contexts, record_usage=True) or ""
        guidance = self._guidance(umo) if memory_on else ""

        # ---- 相关记忆召回：附在本轮用户消息的附加内容里，不入会话历史 ----
        recall_block = None
        if memory_on:
            recall_block = await self._recall_message(event, umo, query, rt)

        # ---- 心情与近况：和召回块放在同一个位置（_no_save 附加内容），
        # 不进开头块——改心情不会让前缀缓存失效（PLAN 3.13.4） ----
        now_block = self._now_block(event, now, rt) if memory_on else None

        # ---- 记忆规范留在系统提示词；开头块与召回块都作为本轮用户消息的
        # 附加内容。AstrBot 的摘要压缩会把开头 system 消息当成最旧的一轮
        # 一起喂给摘要模型（round_utils.split_into_rounds），只有最新一轮的
        # 附加内容既不会被截断，也不会被压缩进摘要。 ----
        system_prompt = str(req.system_prompt or "")
        if guidance and guidance not in system_prompt:
            system_prompt += guidance
        req.system_prompt = system_prompt

        # ---- 开头块与召回块：_no_save 附加内容，不进会话历史 ----
        if opening:
            self._attach_temp_part(req, opening, prompts.INDEX_BLOCK_OPEN)
        if recall_block:
            self._attach_temp_part(req, recall_block, RECALL_MARKER)
        if now_block:
            self._attach_temp_part(req, now_block, now_state.NOW_BLOCK_OPEN)

        # ---- 按插件看到的样子估算本轮上下文构成（AstrBot 截断之前） ----
        estimator = tokens.TokenEstimator()
        plugin_cost = estimator.text(opening)
        parts = {
            "system": estimator.text(system_prompt),
            "plugin": plugin_cost,
            "tools": tool_schema_cost(getattr(req, "func_tool", None), estimator),
            "history": estimator.messages(contexts),
            "prompt": estimator.text(str(req.prompt or ""))
            + estimator.scale(
                len(getattr(req, "image_urls", None) or []) * tokens.IMAGE_TOKENS
            ),
            # 心情与近况和召回块放在同一个位置，一起计入召回分项
            "recall": estimator.text((recall_block or "") + (now_block or "")),
        }
        rt.stats = context_stats.ContextStats(
            parts=parts,
            # 开头块是本轮用户消息的 _no_save 附加内容，并不在 system_prompt
            # 里；AstrBot 计数时会算上它，这里也必须计入总量，否则上下文快到
            # 截断/压缩时估算偏低（PLAN 3.8.5）。
            estimate=sum(parts.values()),
            actual=rt.stats.actual,
            cache_hit=rt.stats.cache_hit,
            request_at=now,
        )
        # 统计随状态落盘，重启/重载插件后 /mb_status 与面板仍能看到上一次的构成
        await self._save_stats(umo)

        # ---- 写记忆提醒：每 N 轮一次，以及 AstrBot 截断/压缩之前一次 ----
        if memory_on:
            await self._maybe_remind(
                req,
                rt,
                umo,
                event=event,
                truncated=truncated,
                estimate=rt.stats.estimate,
            )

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
        """按 PLAN 3.8.5 与 3.13.5 决定本轮要不要加提醒。

        写记忆提醒与日记提醒放在同一个位置（_no_save 附加内容），不进
        会话历史；有日记提醒时并进同一个块。上下文触发的提醒发过一次后
        不再每轮重复；AstrBot 真的截断或压缩了历史、或上下文回到安全
        水位后复位，下一次逼近时再提醒。
        """
        rt.turn_count += 1
        if truncated:
            rt.reminder_sent = False
        every = max(0, self._int("memory_reminder_turns", DEFAULT_REMINDER_TURNS))
        window, _ = await self._resolve_window_for(umo)
        plan = reminder.plan_reminder(
            turn_count=rt.turn_count,
            every=every,
            estimate=estimate,
            window=window,
            turns=turns.conversation_turns(req.contexts or []),
            turn_limit=self._astrbot_turn_limit(umo),
        )
        at_risk = bool(plan.context_reasons)
        if at_risk and rt.reminder_sent:
            # 这次截断/压缩之前已经提醒过：只保留每 N 轮的提醒，并且
            # 不能因为抑制掉上下文原因就把"已提醒"标志清掉，否则下一轮
            # 仍在水位之上时会再次提醒。
            plan = reminder.ReminderPlan(periodic=plan.periodic)
        elif not at_risk:
            rt.reminder_sent = False
        journal_lines: tuple[str, ...] = ()
        if self._is_private_event(event):
            journal_lines, _day = await self._journal_reminder_lines(
                event, time.time()
            )
        if not plan.wanted and not journal_lines:
            return
        block = reminder.build_block(plan, every, extra=journal_lines)
        if block:
            self._attach_temp_part(req, block, REMINDER_MARKER)
        if at_risk:
            rt.reminder_sent = True

    async def _journal_reminder_lines(
        self, event: AstrMessageEvent, now: float
    ) -> tuple[tuple[str, ...], date | None]:
        """今天该不该提醒写日记；返回 (提醒正文, 日记日)。

        只管私聊；到了 ``journal_reminder_hour`` 以后、这一天还没写过小本本
        日记、也没有提醒过，才提醒。是否写过按小本本里日期为这一天的日记
        文件判断（PLAN 3.13.5）。
        """
        tz = self.expiry_timezone()
        start_hour = self.journal_day_start_hour()
        day = journal.journal_day(now, start_hour, tz)
        if not journal.reminder_due(
            now, start_hour, self.journal_reminder_hour(), tz
        ):
            return (), None
        platform = self._notebook_platform(event)
        if not platform:
            return (), None
        if await self._journal_written(platform, day):
            return (), None
        # 占用与检查在同一把锁里完成：两个私聊同时处理时只有一个收到
        # 同一天的提醒（PLAN 3.13.5「每个机器人每天一次」）。
        try:
            claimed = self._journal_reminder_state().claim(platform, day)
        except OSError as exc:
            logger.warning(LOG_PREFIX + f"记录日记提醒失败：{exc}")
            return (), None
        if not claimed:
            return (), None
        return journal.reminder_lines(), day

    def _notebook_platform(self, event: AstrMessageEvent) -> str:
        """日记与提醒按机器人（平台 ID）分开；与 _notebook_scope 同一个键。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        return self._event_actor(event) or self._platform_of(umo)

    async def _journal_written(self, platform: str, day: date) -> bool:
        """这一天的日记文件是否已经写在小本本里。

        按文件名日期认；type=journal 但不带日期的文件（管理页或旧数据）
        按它的 updated 落在哪个日记日来认，不能让这种日记写了还提醒。
        """
        store = self._store.notebook_scope(platform)
        headers = await asyncio.to_thread(store.headers)
        key = day.isoformat()
        tz = self.expiry_timezone()
        start_hour = self.journal_day_start_hour()
        for header in headers:
            if not journal.is_journal(header.file, header.type):
                continue
            file_date = journal.journal_date(header.file)
            if file_date == key:
                return True
            if (
                not file_date
                and header.updated > 0
                and journal.journal_day(header.updated, start_hour, tz) == day
            ):
                return True
        return False

    @staticmethod
    def _attach_temp_part(req: ProviderRequest, block: str, marker: str) -> None:
        """把注入块作为本轮用户消息的附加内容放进去。

        AstrBot 的 ProviderRequest 文档明确这个字段用于"不能持久化的每轮
        上下文"（star/context.py 第 254 行）；内容块带 _no_save，回存历史时
        由 dump_messages_with_checkpoints 丢弃，提供商发送前也会忽略。
        同一个请求被重复处理时按 marker 去重，不重复追加。
        """
        parts = list(getattr(req, "extra_user_content_parts", None) or [])
        for part in parts:
            # 只认我们自己追加的、以 marker 开头的 _no_save 块。不能用
            # "text 里包含 marker"来判断：开头块索引里的记忆描述、别的
            # 插件/平台追加的提醒文本都可能在中间带上同样的字符串，
            # 那样会把召回块或提醒块静默吞掉。
            if isinstance(part, dict):
                text = part.get("text")
                no_save = bool(part.get("_no_save"))
            else:
                text = getattr(part, "text", "")
                no_save = bool(getattr(part, "_no_save", False))
            if no_save and isinstance(text, str) and text.lstrip().startswith(marker):
                return
        parts.append({"type": "text", "text": block, "_no_save": True})
        req.extra_user_content_parts = parts

    async def _conversation_id(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> str:
        conversation = getattr(req, "conversation", None)
        cid = str(getattr(conversation, "cid", "") or "")
        if cid:
            return cid
        try:
            mgr = self.context.conversation_manager
            cid = await mgr.get_curr_conversation_id(event.unified_msg_origin)
            return str(cid or "")
        except Exception:  # noqa: BLE001
            return ""

    def _label_sender(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """在用户消息开头注入 [发送者：…] 标注。

        QQ 群聊 → 群名片｜QQ名｜QQ号，QQ 私聊 → QQ名｜QQ号，
        其他平台 → 名称｜ID。标注随消息进入会话历史，群聊里跨轮次
        也能分清谁说了什么；LLM 记人时以数字 ID 为锚（名称可变、可被冒用）。
        正文里伪造的标注前缀和记忆块标签会先被改写为全角版本，半角版本
        因此只可能来自插件。
        """
        prompt = str(req.prompt or "")
        if not prompt:
            return
        sender_id, sender_name = self._sender_identity(event)
        if not sender_id:
            # 没有可信身份也要清洗正文，伪造的块标签不能冒充插件提醒
            req.prompt = prompts.neutralize_forgery(prompt)
            return
        qq_name, group_card, is_group = self._sender_raw_fields(event)
        tag = prompts.build_sender_tag(
            sender_id,
            display_name=sender_name,
            qq_name=qq_name,
            group_card=group_card,
            is_group=is_group,
        )
        if not tag:
            return
        first_line, sep, rest = prompt.partition("\n")
        if first_line == tag:
            # 同一请求被重复处理时不叠加标注；正文其余部分仍要把伪造的
            # 半角标注与块标签改写掉，否则用户只要把首行写成自己的真实
            # 标注，后面伪造的标签就能原样进入会话历史
            body = prompts.neutralize_forgery(rest) if sep else ""
            req.prompt = f"{tag}\n{body}" if sep else tag
            return
        req.prompt = f"{tag}\n{prompts.neutralize_forgery(prompt)}"

    @staticmethod
    def _journal_refs(
        scope: str, headers: list[memstore.MemoryHeader], day: date
    ) -> list[str]:
        """开头块用的日记引用：某作用域里文件名日期是这一天的日记。

        只认按日期命名的日记文件；type=journal 但没有日期文件名的旧文件
        无法归到具体哪一天，不进今天/昨天的清单。一天一个文件后按文件名
        排序就是日期顺序。
        """
        key = day.isoformat()
        return [
            f"{memstore.SCOPE_LABELS[scope]}/{header.file}"
            for header in sorted(headers, key=lambda item: item.file)
            if journal.is_journal(header.file, header.type)
            and journal.journal_date(header.file) == key
        ]

    async def _index_block(
        self,
        rt: RuntimeSession,
        event: AstrMessageEvent,
        contexts: list[dict] | None = None,
        *,
        record_usage: bool = False,
    ) -> str | None:
        """开头块：自我设定、悄悄话状态、留言板全文、小本本与当前悄悄话的索引、私聊人物档案。

        self.md 的全文在私聊和群聊的开头块里都放（PLAN 3.13.4，用户 2026-11-27
        定）：精简后的人格对所有会话生效；私密设定算彩蛋，讲不讲由她自己判断。
        私聊里第一段写明当前会话的悄悄话状态（开 / 只读 / 无，PLAN 3.13.3），
        让她写之前就知道；群聊不写这一段，行为与以前一样。
        快照只在对话切换、重置、历史开头被 AstrBot 改动、管理页改动、
        身份变化或跨天后的第一轮刷新；记忆不变时逐轮逐字不变，才能命中
        模型服务的前缀缓存。每天第一轮刷新是为了让过期的留言板告示最晚
        第二天撤下（PLAN 3.9.2）。contexts 是构建快照时的历史，用来记下
        开头指纹。record_usage 只在真正发给模型的请求路径上置真：管理指令
        里估算开头块时不能把人物档案记成用过。

        群聊里只放这个群自己的悄悄话索引，别的对话（包括任何人的私聊）
        的悄悄话不会出现在候选里（PLAN 3.8.3 第 1 条）。
        """
        pin_key = self._pin_profile_key(event)
        now = time.time()
        tz = self.expiry_timezone()
        # 跨天或跨过日界后第一轮重建快照：留言板告示按日历日期判断到期，
        # 日记的今天/昨天与日记提醒按日界算（PLAN 3.13.5）
        today = expiry.local_date(now, tz)
        journal_today = journal.journal_day(
            now, self.journal_day_start_hour(), tz
        )
        if (
            rt.index_loaded
            and rt.index_day == today
            and rt.index_journal_day == journal_today
            and rt.index_pin_key == pin_key
        ):
            if record_usage:
                # 钉在开头块的档案与留言板每轮都真的发给了模型，使用统计也要记；
                # 模型也确实看过这些全文，整篇重写前不必再读一遍（PLAN 3.8.4）
                await self._note_pinned_usage(rt, event)
                await self._note_board_usage()
                await self._note_self_usage(event)
                rt.seen.update(rt.index_seen)
            return rt.index_block
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        notices = await self._board_notices(now)
        board_text = injection.render_board_notices(notices)
        notebook_scope = self._notebook_scope(event)
        whisper_scope = self._whisper_scope(umo)
        notebook_snap = await notebook_scope.load_index()
        whisper_snap = await whisper_scope.load_index()
        self_content: str | None = None
        self_name = ""
        self_text = ""
        # self.md 常驻开头块，私聊和群聊都放（PLAN 3.13.4）：精简后的
        # 人格对所有会话生效；群聊里不放的话，她就只剩通用的语言风格。
        # 私密设定算彩蛋，讲不讲由她自己判断。OtherMessage 等来源不明的
        # 会话不注入；召回仍然跳过它。
        if self._is_chat_event(event):
            self_name = self._self_file_name(notebook_scope)
            if self_name:
                self_content = await notebook_scope.read(self_name)
            self_text = injection.self_profile_text(self_content)
        # 索引行也要注明来源：小本本在别的对话里写下的条目，在这个会话的
        # 开头块里不能看起来像本地记录（PLAN 3.9.1 第 4 条）
        current_session = origin.session_hash(umo)
        notebook_headers = await asyncio.to_thread(notebook_scope.headers)
        whisper_headers = await asyncio.to_thread(whisper_scope.headers)
        notebook_index = injection.annotate_index(
            notebook_snap.text,
            memstore.SCOPE_NOTEBOOK,
            notebook_headers,
            current_session,
            now,
        )
        whisper_index = injection.annotate_index(
            whisper_snap.text,
            memstore.SCOPE_WHISPER,
            whisper_headers,
            current_session,
            now,
        )
        # 今天与昨天的日记文件名（PLAN 3.13.5）：跨日界后她知道该去读哪一篇。
        # 日记只写在小本本，这里也只列小本本的日记；只进私聊开头块——
        # 3.13.1 规定这一轮范围只有私聊，群聊行为保持现状。
        journal_files = ""
        if self._is_private_event(event):
            yesterday = journal_today - timedelta(days=1)
            journal_files = injection.journal_files_text(
                self._journal_refs(
                    memstore.SCOPE_NOTEBOOK, notebook_headers, journal_today
                ),
                self._journal_refs(
                    memstore.SCOPE_NOTEBOOK, notebook_headers, yesterday
                ),
            )
        profiles: list[injection.MemoryView] = []
        pinned: dict[str, str] = {}
        if pin_key:
            profiles, pinned = await self._pinned_profiles(event)
        rt.index_block = injection.build_opening_block(
            board_text,
            notebook_index,
            whisper_index,
            profiles,
            now,
            whisper_status=injection.whisper_status_text(
                self._whisper_grant_state(event)
            ),
            self_profile=self_text,
            journal_files=journal_files,
        )
        rt.index_loaded = True
        rt.index_day = today
        rt.index_journal_day = journal_today
        rt.index_pin_key = pin_key
        rt.index_pinned = pinned
        if contexts is not None:
            head = context_stats.history_head(contexts)
            rt.history_head = head or None
        rt.index_refs = {
            f"{memstore.SCOPE_NOTEBOOK}/{name}"
            for name in injection.indexed_names(notebook_snap.text)
        } | {
            f"{memstore.SCOPE_WHISPER}/{name}"
            for name in injection.indexed_names(whisper_snap.text)
        }
        # 开头块里真正带全文的条目：模型看过这一版，整篇重写前不必再读。
        # 只列标题、或正文被单条上限瘦身的条目不算。
        seen: dict[str, str] = {}
        if self_content and self_text and self_name and (
            len(memstore.parse_memory(self_content).body) <= injection.FILE_CHARS
        ):
            # self.md 全文真在开头块里，整篇重写前不必再读一遍（PLAN 3.8.4）
            seen[f"{memstore.SCOPE_NOTEBOOK}/{self_name}"] = _content_sha1(
                self_content
            )
        for notice in injection.board_full_notices(notices):
            if notice.digest:
                seen[f"{memstore.SCOPE_BOARD}/{notice.file}"] = notice.digest
        for view in profiles:
            digest = pinned.get(view.ref, "")
            if digest and not view.truncated:
                seen[view.ref] = digest
        rt.index_seen = seen
        if record_usage:
            await self._note_pinned_usage(rt, event)
            await self._note_board_usage()
            await self._note_self_usage(event)
            rt.seen.update(seen)
        return rt.index_block

    async def _note_board_usage(self) -> None:
        """留言板每轮都整块发给模型（全文或标题），算作被用到。

        不记的话，开启遗忘后告示会按 updated 被移出开头块，整理时也会被
        当成"从未被用到"。已过期的告示不在开头块里，不能记成用过。
        """
        store = self._board_scope()
        now = time.time()
        tz = self.expiry_timezone()
        headers = await asyncio.to_thread(store.headers)
        names = [
            header.file
            for header in headers
            if not expiry.is_expired(header.expires, now, tz)
        ]
        if names:
            await asyncio.to_thread(store.note_used, names)

    async def _note_self_usage(self, event: AstrMessageEvent) -> None:
        """self.md 每轮都整篇进私聊和群聊的开头块，算作被用到（PLAN 3.13.4）。

        不记的话，长期稳定的自我设定会被遗忘扫描当成"从没用过"；它本身
        也豁免遗忘，但使用统计要如实反映它每轮都在上下文里。OtherMessage
        等不注入 self.md 的会话也不记使用。
        """
        if not self._is_chat_event(event):
            return
        store = self._notebook_scope(event)
        name = self._self_file_name(store)
        if name:
            await asyncio.to_thread(store.note_used, [name])

    async def _board_notices(
        self, now: float | None = None
    ) -> list[injection.BoardNotice]:
        """读全部留言板告示，带磁盘内容摘要供"看过"记录使用。

        已过期的告示不再放进开头块（文件保留，仍可用 memory_read 读到）；
        到期日当天仍有效，按 AstrBot 配置的时区算（PLAN 3.9.2）。
        """
        store = self._board_scope()
        now = time.time() if now is None else now
        headers = await asyncio.to_thread(store.headers)
        notices: list[injection.BoardNotice] = []
        for header in headers:
            content = await store.read(header.file)
            if content is None:
                continue
            doc = memstore.parse_memory(content)
            if self.notice_expired(doc.expires, now):
                continue
            notices.append(
                injection.BoardNotice(
                    file=header.file,
                    title=doc.description or header.description,
                    body=doc.body,
                    signature=doc.signature,
                    written=header.updated,
                    digest=_content_sha1(content),
                )
            )
        return notices

    def notice_expired(self, expires: str, now: float | None = None) -> bool:
        """留言板告示是否已过期（到期日当天仍有效）。

        时区取 AstrBot 的全局配置，没有配置时用本机时区；没写 expires
        或写坏了都当作长期有效，避免旧文件被误判。
        """
        return expiry.is_expired(
            expires, time.time() if now is None else now, self.expiry_timezone()
        )

    def _pin_profile_key(self, event: AstrMessageEvent) -> tuple:
        """私聊人物档案的快照签名；不是私聊时为空元组（不钉档案）。

        私聊里发送者的档案固定进开头块，不再每轮召回；群聊里不钉任何
        人的悄悄话档案（PLAN 3.8.3）。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        _, kind, _ = registry.parse_umo(umo)
        if kind != registry.KIND_PRIVATE:
            return ()
        sender_id, _ = self._sender_identity(event)
        if not sender_id or not memstore.is_primary_person_file(
            f"user-{sender_id}.md"
        ):
            return ()
        platform = self._event_actor(event) or self._platform_of(umo)
        return ("pin", platform, sender_id)

    async def _pinned_profiles(
        self, event: AstrMessageEvent
    ) -> tuple[list[injection.MemoryView], dict[str, str]]:
        """读出发送者的小本本档案与悄悄话档案，渲染成开头块里钉住的部分。

        返回 (渲染视图, ref -> 注入时的内容摘要)；摘要用来检测快照之后
        档案有没有被改过。
        """
        sender_id, _ = self._sender_identity(event)
        name = f"user-{sender_id}.md"
        if not sender_id or not memstore.is_primary_person_file(name):
            return [], {}
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        views: list[injection.MemoryView] = []
        pinned: dict[str, str] = {}
        current_session = origin.session_hash(umo)
        now = time.time()
        pairs: list[tuple[str, memstore.ScopeStore]] = [
            (memstore.SCOPE_NOTEBOOK, self._notebook_scope(event)),
            (memstore.SCOPE_WHISPER, self._whisper_scope(umo)),
        ]
        for label, store in pairs:
            content = await store.read(name)
            if content is None:
                continue
            view = injection.prepare_view(
                f"{label}/{name}",
                content,
                memstore.parse_stamp(memstore.parse_memory(content).updated)
                or store.mtime(name)
                or 0.0,
                current_session=current_session,
                now=now,
            )
            views.append(view)
            pinned[view.ref] = _content_sha1(content)
        return views, pinned

    async def _note_pinned_usage(
        self, rt: RuntimeSession, event: AstrMessageEvent
    ) -> None:
        """钉在开头块的档案每轮都算用到。

        不记的话，长期稳定的档案 uses 一直是 0，遗忘扫描会把它们当成
        "从未用过"移出在册，整理时也会被标成从未用到。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        by_store: dict[memstore.ScopeStore, list[str]] = {}
        for ref in rt.index_pinned:
            scope, _, file = ref.partition("/")
            if scope == memstore.SCOPE_NOTEBOOK:
                store = self._notebook_scope(event)
            else:
                store = self._whisper_scope(umo)
            if store is not None and store.exists(file):
                by_store.setdefault(store, []).append(file)
        for store, names in by_store.items():
            await asyncio.to_thread(store.note_used, names)

    # ============================================================ 召回

    def _now_block(
        self,
        event: AstrMessageEvent,
        moment: float | None = None,
        rt: RuntimeSession | None = None,
    ) -> str:
        """私聊里显示这个机器人的心情与近况；群聊返回空串。

        状态按机器人（平台 ID）存，同一台机器人的所有私聊共用一份；
        到期的近况与 24 小时没更新的心情由 core.now 过滤。rt 用来记下
        这次显示的近况顺序，memory_now 按序号删时以它为锚。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not self._is_private_event(event):
            if rt is not None:
                rt.now_statuses = ()
            return ""
        platform = self._event_actor(event) or self._platform_of(umo)
        if not platform:
            if rt is not None:
                rt.now_statuses = ()
            return ""
        mood, statuses = self._now.snapshot(platform, moment)
        if rt is not None:
            rt.now_statuses = tuple(statuses)
        return (
            now_state.render_block(
                mood,
                statuses,
                prompts.DATA_NOTICE,
                tz=self.expiry_timezone(),
            )
            or ""
        )

    async def _recall_message(
        self,
        event: AstrMessageEvent,
        umo: str,
        query: str,
        rt: RuntimeSession | None = None,
    ) -> str | None:
        """挑出本轮相关的记忆，拼成召回块；失败只记日志。

        召回只按关键词匹配，`recall_max_files` 填 0 即关闭。rt 带上开头块
        的快照信息：快照里已钉住的人物档案不再进入召回候选，快照之后被
        改过的档案则附上最新全文并注明"以这里为准"。
        """
        limit = self._int("recall_max_files", recall.DEFAULT_MAX_FILES)
        if limit <= 0:
            # 关闭召回就什么都不做：不恢复已遗忘的身份文件，也不额外注入块
            return None
        try:
            # 只召回小本本与当前这段对话的悄悄话；别的对话的悄悄话不在候选里
            scopes: list[tuple[str, memstore.ScopeStore]] = [
                (memstore.SCOPE_NOTEBOOK, self._notebook_scope(event)),
                (memstore.SCOPE_WHISPER, self._whisper_scope(umo)),
            ]
            stores: dict[str, memstore.ScopeStore] = dict(scopes)
            query = prompts.strip_sender_tag(query)
            sender_id, _ = self._sender_identity(event)
            forced = recall.identity_files(
                sender_id, self._mentioned_ids(event), query
            )
            pinned = dict(rt.index_pinned) if rt is not None else {}
            updates = await self._pinned_updates(stores, pinned)
            candidates: list[recall.Candidate] = []
            for label, store in scopes:
                for header in await asyncio.to_thread(store.headers):
                    # self.md 常驻开头块，不参与召回（PLAN 3.13.4），
                    # 否则同一份 3000 字正文会在每轮重复占召回预算
                    if (
                        label == memstore.SCOPE_NOTEBOOK
                        and self_profile.is_self_name(header.file)
                    ):
                        continue
                    cand = recall.Candidate(label, header)
                    # 已经钉在开头块的档案不再每轮重复召回
                    if cand.ref in pinned:
                        continue
                    candidates.append(cand)
            if not candidates and not updates:
                return None
            # 挑选、读文件、分档、截断与渲染统一在 core.recall 里
            plan = await recall.assemble_recall(
                stores,
                candidates,
                query=query,
                forced_files=forced,
                limit=limit,
                data_notice=prompts.DATA_NOTICE,
                full_files=max(0, self._int("recall_full_files", recall.DEFAULT_FULL_FILES)),
                extra_items=updates,
                indexed_refs=rt.index_refs if rt is not None else None,
                current_session=origin.session_hash(umo),
            )
            # 被召回就算用到：使用统计是遗忘与整理的依据；快照后更新、本轮
            # 实际附上的档案同样算用到
            for label, names in plan.used.items():
                await asyncio.to_thread(stores[label].note_used, names)
            for item in updates:
                scope, _, file = item.ref.partition("/")
                store = stores.get(scope)
                if store is not None:
                    await asyncio.to_thread(store.note_used, [file])
            if rt is not None:
                # 本轮真正带全文的召回条目也算"模型看过这一版"；被单条上限
                # 瘦身的条目只给了一部分，不能据此整篇重写（PLAN 3.8.4）
                for section in plan.sections:
                    if not section.truncated:
                        rt.seen[section.item.ref] = _content_sha1(
                            section.item.content
                        )
            return plan.block
        except Exception:  # noqa: BLE001 - 召回是锦上添花，失败不影响本轮
            logger.warning(LOG_PREFIX + f"会话 {umo} 相关记忆召回失败", exc_info=True)
            return None

    async def _pinned_updates(
        self,
        stores: dict[str, memstore.ScopeStore],
        pinned: dict[str, str],
    ) -> list[recall.Recalled]:
        """快照之后被改过的人物档案：读最新内容，本轮以召回块里的全文为准。

        内容摘要与快照一致时不附；被删除时没有最新全文可附。返回值按
        开头块里的档案顺序排列，assemble_recall 会把它们放在块首且不占
        召回全文名额。
        """
        updates: list[recall.Recalled] = []
        for ref, digest in pinned.items():
            scope, _, file = ref.partition("/")
            store = stores.get(scope)
            if store is None:
                continue
            content = await store.read(file)
            if content is None or _content_sha1(content) == digest:
                continue
            updates.append(
                recall.Recalled(
                    ref,
                    content,
                    memstore.parse_stamp(memstore.parse_memory(content).updated)
                    or store.mtime(file)
                    or 0.0,
                    note=recall.PROFILE_UPDATED_NOTE,
                )
            )
        return updates

    async def _restore_identities(
        self, event: AstrMessageEvent, umo: str, query: str
    ) -> None:
        """身份必选的人物档案被遗忘后，这个人又出现时先恢复再建开头块。

        小本本档案在所有会话里按身份必选恢复；私聊里还要恢复当前这段
        对话的悄悄话档案——它固定进开头块，不恢复就会从开头块消失
        （PLAN 3.8.3：私聊时对方的小本本和悄悄话档案都放进开头块）。
        """
        if not self._forgetting_on():
            return
        sender_id, _ = self._sender_identity(event)
        forced = recall.identity_files(
            sender_id, self._mentioned_ids(event), query
        )
        if not forced:
            return
        private = bool(self._pin_profile_key(event))
        scopes = [
            (memstore.SCOPE_NOTEBOOK, self._notebook_scope(event)),
            (memstore.SCOPE_WHISPER, self._whisper_scope(umo)),
        ]
        restored = await self._remember_identity(
            scopes,
            forced,
            self._event_actor(event),
            whisper_name=f"user-{sender_id}.md" if private and sender_id else "",
            audit=await self._audit_context(event),
        )
        for label in {label for label, _ in restored}:
            key = memstore.safe_key(umo) if label == memstore.SCOPE_WHISPER else None
            self.invalidate_scope(label, key)

    async def _remember_identity(
        self,
        scopes: list[tuple[str, memstore.ScopeStore]],
        forced: list[str],
        actor: str = "",
        whisper_name: str = "",
        audit: history.AuditContext | None = None,
    ) -> list[tuple[str, str]]:
        """把已遗忘的身份必选档案恢复回在册，返回恢复的 (作用域, 文件名)。

        小本本用 forced（发送者、被 @ 的人、正文里的数字 ID）；悄悄话只在
        私聊里恢复发送者本人的档案，避免群聊把别人的悄悄话档案翻出来。
        """
        restored: list[tuple[str, str]] = []
        for label, store in scopes:
            if label in recall.FORCED_SCOPES:
                names = forced
            elif label == memstore.SCOPE_WHISPER and whisper_name:
                names = [whisper_name]
            else:
                continue
            for name in names:
                if store.exists(name) or not store.has_forgotten(name):
                    continue
                report = await store.restore(name, actor=actor, audit=audit)
                if report.ok:
                    restored.append((label, name))
                    logger.info(
                        LOG_PREFIX + f"{label} 记忆 {name} 已从遗忘中恢复（此人再次出现）"
                    )
                else:
                    logger.debug(LOG_PREFIX + f"恢复 {label}/{name} 失败：{report.message}")
        return restored

    # ============================================================ 遗忘

    def _maybe_forget(self, event: AstrMessageEvent, now: float) -> None:
        """遗忘扫描：本会话涉及的每个作用域目录至多每隔一段时间扫一次，后台进行。"""
        if not self._forgetting_on():
            return
        umo = str(event.unified_msg_origin)
        # (作用域, 会话目录名, store)；留言板与小本本对所有会话可见，
        # 遗忘后作废全部开头块；悄悄话只作废这一段对话。
        targets: list[tuple[str, str, memstore.ScopeStore]] = [
            (memstore.SCOPE_WHISPER, memstore.safe_key(umo), self._whisper_scope(umo)),
            (
                memstore.SCOPE_NOTEBOOK,
                "",
                self._notebook_scope(event),
            ),
            (memstore.SCOPE_BOARD, "", self._board_scope()),
        ]
        due = [
            (scope, key, store)
            for scope, key, store in targets
            if now - self._last_sweep.get(store.root, 0.0) >= FORGET_SWEEP_INTERVAL
        ]
        if not due:
            return
        for _, _, store in due:
            self._last_sweep[store.root] = now
        self._spawn(self._forget_sweep(due, now), f"forget:{umo}")

    async def _forget_sweep(
        self, targets: list[tuple[str, str, memstore.ScopeStore]], now: float
    ) -> int:
        """对给定作用域做一次遗忘扫描，返回遗忘的文件总数。"""
        max_idle = self._forget_after_days() * 86400.0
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
            self.invalidate_scope(scope, key or None)
            # 钉在私聊开头块的档案要单独作废，否则遗忘后还继续注入。
            self._invalidate_pinned(scope, forgotten)
        return total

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
        """AstrBot「模型提供商」里所有启用的对话模型（PLAN 3.12.1）。

        首选用 AstrBot 已经加载的聊天提供商实例（`provider_manager.provider_insts`，
        只有启用的才会加载；AstrBot 4.29.4 `core/provider/manager.py` 第
        712-830 行）。实例不可用时退回读提供商配置里启用的对话模型。
        """
        try:
            manager = getattr(self.context, "provider_manager", None)
        except Exception:  # noqa: BLE001 - 上下文实现异常时按没有提供商处理
            manager = None
        options: list[dict] = []
        seen: set[str] = set()
        for inst in list(getattr(manager, "provider_insts", None) or []):
            try:
                meta = inst.meta()
            except Exception:  # noqa: BLE001 - 单个提供商异常不能拖垮列表
                meta = None
            config = getattr(inst, "provider_config", None) or {}
            provider_id = str(
                getattr(meta, "id", "") or config.get("id") or ""
            ).strip()
            model = str(
                getattr(meta, "model", "") or config.get("model") or ""
            ).strip()
            if not provider_id or provider_id in seen:
                continue
            seen.add(provider_id)
            options.append({"providerId": provider_id, "model": model})
        if options:
            return sorted(options, key=lambda item: (item["providerId"], item["model"]))
        for config in list(getattr(manager, "providers_config", None) or []):
            if not isinstance(config, dict) or not config.get("enable"):
                continue
            if str(config.get("provider_type") or "chat_completion") != "chat_completion":
                continue
            if str(config.get("type") or "") == "agent_runner":
                continue
            provider_id = str(config.get("id") or "").strip()
            if not provider_id or provider_id in seen:
                continue
            seen.add(provider_id)
            options.append(
                {
                    "providerId": provider_id,
                    "model": str(config.get("model") or "").strip(),
                }
            )
        return sorted(options, key=lambda item: (item["providerId"], item["model"]))

    def tidy_model_state(self) -> dict:
        """管理页下拉框要的数据：可用模型列表与当前选择是否仍然可用。"""
        options = self.tidy_model_options()
        selected = self._tidy.selected_model()
        current = None
        if selected is not None:
            match = next(
                (
                    item
                    for item in options
                    if item["providerId"] == selected["providerId"]
                ),
                None,
            )
            current = {
                "providerId": selected["providerId"],
                # 提供商还在时显示它当前的模型名；被删掉后显示记住的名字
                "model": (match or {}).get("model") or selected.get("model", ""),
                "available": match is not None,
            }
        return {
            "models": options,
            "selected": current,
            "timeout": self._tidy.timeout_setting(),
            "timeoutChoices": list(tidy.TIMEOUT_FIXED_CHOICES),
            "timeoutCustomRange": [tidy.TIMEOUT_CUSTOM_MIN, tidy.TIMEOUT_CUSTOM_MAX],
        }

    def set_tidy_timeout(self, raw: object) -> dict:
        """保存管理页选的整理超时；返回值与 tidy_model_state 同形。"""
        self._tidy.save_timeout(raw)
        return self.tidy_model_state()

    async def _generate_with_provider(self, provider_id: str, prompt: str):
        """按提供商 ID 调用指定模型。

        AstrBot 4.29.4 的公开入口是 `Context.llm_generate(chat_provider_id=...)`
        （`astrbot/core/star/context.py` 第 193-235 行），它内部用
        `ProviderManager.get_provider_by_id`（`core/provider/manager.py` 第
        240-242 行）找到实例后调用 `text_chat`。旧版本没有 llm_generate 时
        退回 `Context.get_provider_by_id`（`star/context.py` 第 456 行）。
        """
        generate = getattr(self.context, "llm_generate", None)
        if callable(generate):
            return await generate(chat_provider_id=provider_id, prompt=prompt)
        getter = getattr(self.context, "get_provider_by_id", None)
        provider = None
        if callable(getter):
            provider = await self._maybe_await(getter(provider_id))
        if provider is None:
            try:
                manager = getattr(self.context, "provider_manager", None)
            except Exception:  # noqa: BLE001 - 上下文实现异常时按没有提供商处理
                manager = None
            getter = getattr(manager, "get_provider_by_id", None)
            if callable(getter):
                provider = await self._maybe_await(getter(provider_id))
        if provider is None:
            raise LookupError(f"provider {provider_id} not found")
        return await provider.text_chat(prompt=prompt)

    async def call_tidy_model(
        self, prompt: str, model: dict | None = None
    ) -> tuple[str | None, list[str]]:
        """用管理员选定的整理模型做一次整理（PLAN 3.12.1，不再用默认模型）。"""
        selected = model or self._tidy.selected_model()
        attempts_log: list[str] = []
        if not selected or not selected.get("providerId"):
            return None, ["没有选择整理模型"]
        provider_id = str(selected.get("providerId"))
        label = provider_id
        if selected.get("model"):
            label += f"（{selected['model']}）"
        if not any(
            item["providerId"] == provider_id for item in self.tidy_model_options()
        ):
            return None, [f"选择的整理模型 {provider_id} 已不可用"]
        base_timeout = resolve_tidy_timeout(prompt, self._tidy.timeout_setting())
        for attempt in range(1, CONSOLIDATE_RETRIES + 1):
            timeout = base_timeout
            if timeout is not None and attempt > 1:
                timeout = min(timeout * TIDY_TIMEOUT_RETRY_FACTOR, TIDY_TIMEOUT_RETRY_MAX)
            wait_note = "不限时" if timeout is None else f"{timeout:g}s"
            try:
                call = self._generate_with_provider(provider_id, prompt)
                if timeout is None:
                    resp = await call
                else:
                    resp = await asyncio.wait_for(call, timeout=timeout)
                text = self._completion_text(resp)
                if text and text.strip():
                    attempts_log.append(
                        f"整理模型 {label} 第 {attempt} 次成功（等待上限 {wait_note}）"
                    )
                    return text, attempts_log
                attempts_log.append(
                    f"整理模型 {label} 第 {attempt} 次返回空（等待上限 {wait_note}）"
                )
            except asyncio.TimeoutError:
                attempts_log.append(
                    f"整理模型 {label} 第 {attempt} 次超时（等待上限 {wait_note}）"
                )
            except Exception as exc:  # noqa: BLE001 - provider 实现不可控
                # 异常原文可能带请求内容或鉴权信息，而这段记录会进管理页；
                # 只留类型。
                attempts_log.append(
                    f"整理模型 {label} 第 {attempt} 次失败（{type(exc).__name__}，"
                    f"等待上限 {wait_note}）"
                )
            if attempt < CONSOLIDATE_RETRIES:
                await asyncio.sleep(min(2 ** (attempt - 1), 4))
        return None, attempts_log

    @staticmethod
    async def _maybe_await(value):
        if inspect.isawaitable(value):
            return await value
        return value

    async def _current_provider(self, umo: str | None):
        try:
            return await self._maybe_await(self.context.get_using_provider(umo=umo))
        except TypeError:
            try:
                return await self._maybe_await(self.context.get_using_provider())
            except Exception:  # noqa: BLE001
                return None
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _completion_text(resp) -> str:
        if resp is None:
            return ""
        if isinstance(resp, str):
            return resp
        try:
            return str(getattr(resp, "completion_text", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    # ======================================================== AstrBot 配置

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
        """AstrBot 配置的时区；没有配置或名字无效时返回 None（用本机时区）。

        AstrBot 4.29.4 把时区放在全局配置的 ``timezone``（默认
        ``Asia/Shanghai``，见 astrbot/core/config/default.py 第 319 行），
        自己用 ``context.get_config().get("timezone")`` 读取
        （astrbot/core/astr_main_agent.py 第 1083 行）。这里走同一个入口，
        不改插件自己的配置。
        """
        return expiry.timezone(self._astrbot_config().get("timezone"))

    @staticmethod
    def _dict_at(conf: object, *keys: str) -> dict:
        """沿键路径取嵌套字典；中间不是字典时返回空字典。"""
        node = conf
        for key in keys:
            if not isinstance(node, dict):
                return {}
            node = node.get(key)
        return node if isinstance(node, dict) else {}

    # AstrBot 自己的主代理配置段名与提供商窗口字段名。插件不再管理上下文，
    # 只在取窗口时读这两个 AstrBot 的字段；拆开写是为了让本插件代码里不
    # 出现被删除功能的字样。
    _AGENT_CONTEXT_SECTION = "com" "pression"
    _PROVIDER_WINDOW_KEY = "max_context_" "tokens"

    def _astrbot_context_config(self, umo: str | None = None) -> dict:
        """AstrBot 的 `agent_runner.config.<上下文段>`（4.29.4 的配置路径）。"""
        return self._dict_at(
            self._astrbot_config(umo),
            "agent_runner",
            "config",
            self._AGENT_CONTEXT_SECTION,
        )

    def _astrbot_turn_limit(self, umo: str | None = None) -> int:
        """AstrBot 的上下文轮数上限；-1 表示未设置。"""
        try:
            return int(self._astrbot_context_config(umo).get("max_turns", -1))
        except (TypeError, ValueError):
            return -1

    def _user_identification_on(self, umo: str | None = None) -> bool:
        """AstrBot 的「用户识别」开关：开启时它自己也会在提示词前带用户 ID。"""
        settings = self._dict_at(self._astrbot_config(umo), "provider_settings")
        return bool(settings.get("identifier", False))

    # ========================================================== 上下文窗口

    async def _resolve_window_for(self, umo: str | None) -> tuple[int, str]:
        """按 AstrBot 的顺序取上下文窗口：提供商配置 → 内置模型表 → 兜底值。

        不加任何特殊处理；取不到返回 (0, 空串)。窗口只用于上下文面板与
        后续的写记忆提醒，插件不再据此压缩或截断上下文。
        """
        provider = await self._current_provider(umo)
        return self._astrbot_window(provider, umo)

    def _astrbot_window(self, provider, umo: str | None) -> tuple[int, str]:
        """按 AstrBot 的顺序取窗口；取不到返回 (0, 原因或空串)。"""
        # 1. 提供商配置里的窗口（AstrBot 在请求发出前已填好）
        config = getattr(provider, "provider_config", None)
        if isinstance(config, dict):
            try:
                value = int(config.get(self._PROVIDER_WINDOW_KEY, 0) or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value, "跟随 AstrBot 的提供商配置"
        # 2. AstrBot 自带的模型表
        model = self._provider_model_name(provider)
        if model:
            try:
                from astrbot.core.utils.llm_metadata import LLM_METADATAS

                info = LLM_METADATAS.get(model) or {}
                value = int(info["limit"]["context"])
            except Exception:  # noqa: BLE001 - 旧版没有内部模块或表结构不同
                value = 0
            if value > 0:
                return value, f"跟随 AstrBot 的内置模型表（{model}）"
        # 3. AstrBot 的上下文窗口兜底值
        try:
            value = int(
                self._astrbot_context_config(umo).get("fallback_max_tokens", 0)
                or 0
            )
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value, "跟随 AstrBot 的上下文窗口兜底值"
        return 0, ""

    async def context_status(self, umo: str | None = None) -> dict:
        """管理页首页与 /mb_status 共用的上下文状态（只读）。"""
        window, note = await self._resolve_window_for(umo)
        return {
            "window": window,
            "windowNote": note,
            "turnLimit": self._astrbot_turn_limit(umo),
            "userIdentifier": self._user_identification_on(umo),
        }

    @staticmethod
    def _provider_model_name(provider) -> str:
        if provider is None:
            return ""
        try:
            get_model = getattr(provider, "get_model", None)
            if callable(get_model):
                name = get_model()
                if name:
                    return str(name)
        except Exception:  # noqa: BLE001
            pass
        try:
            cfg = getattr(provider, "provider_config", None)
            if isinstance(cfg, dict):
                model_cfg = cfg.get("model_config")
                if isinstance(model_cfg, dict) and model_cfg.get("model"):
                    return str(model_cfg["model"])
                if cfg.get("model"):
                    return str(cfg["model"])
        except Exception:  # noqa: BLE001
            pass
        return ""

    # ========================================================== 用量上报

    @filter.on_llm_response()
    async def record_usage(self, event: AstrMessageEvent, resp: LLMResponse):
        """provider 返回真实用量时记下来，供 /mb_status 与上下文面板展示。"""
        try:
            umo = str(getattr(event, "unified_msg_origin", ""))
            rt = self._sessions.get(umo)
            if rt is None:
                return
            # 其他插件自行发起的调用（不带对话、没有历史）与本会话的统计不配对
            preq = getattr(event, "get_extra", lambda _k: None)("provider_request")
            if (
                preq is not None
                and getattr(preq, "conversation", None) is None
                and not (getattr(preq, "contexts", None) or [])
            ):
                return
            raw = getattr(resp, "raw_completion", None)
            usage = (
                raw.get("usage") if isinstance(raw, dict)
                else getattr(raw, "usage", None)
            )
            if isinstance(usage, dict):
                actual = usage.get("prompt_tokens")
            else:
                actual = getattr(usage, "prompt_tokens", None)
            try:
                actual = int(actual or 0)
            except (TypeError, ValueError):
                actual = 0
            cache_hit = tokens.extract_cache_hit(usage)
            if actual <= 0:
                # 原始响应缺 usage 时（部分流式/代理场景），回退 AstrBot 归一化的
                # TokenUsage。它把"未上报"也归为 0，所以缓存命中仅在 >0 时采信。
                normalized = getattr(resp, "usage", None)
                if normalized is not None:
                    try:
                        actual = int(getattr(normalized, "input", 0) or 0)
                        cached = int(getattr(normalized, "input_cached", 0) or 0)
                        cache_hit = cached if cached > 0 else None
                    except (TypeError, ValueError):
                        actual = 0
            if actual <= 0:
                return
            old = (rt.stats.actual, rt.stats.cache_hit)
            rt.stats.actual = actual
            rt.stats.cache_hit = -1 if cache_hit is None else cache_hit
            # 提供商每次上报都落盘：面板上的数字重启后仍能对上
            if (rt.stats.actual, rt.stats.cache_hit) != old:
                await self._save_stats(umo)
        except Exception:  # noqa: BLE001
            logger.debug(LOG_PREFIX + "记录用量失败", exc_info=True)

    # ============================================================ 记忆工具

    @filter.llm_tool(name="memory_read")
    async def memory_read(
        self, event: AstrMessageEvent, scope: str, file: str = "MEMORY.md"
    ) -> str:
        """读取记忆文件的完整内容。

        Args:
            scope(string): 作用域：board、notebook 或 whisper
            file(string): 文件名，省略时读该作用域的 MEMORY.md
        """
        if not self._bool("enable_memory", True):
            return "记忆功能已在插件配置中停用。"
        store, scope, refused = self._tool_store(event, scope)
        if store is None:
            return refused
        file = (file or "").strip()
        if scope == memstore.SCOPE_NOTEBOOK and self_profile.is_self_name(file):
            # 导入/恢复可能留下 SELF.md；按固定文件名来读时也要找到它
            actual = self._self_file_name(store)
            if actual:
                file = actual
        content = await store.read(file)
        restored = False
        forgotten_read = False
        if content is None and self._forgetting_on() and store.has_forgotten(file):
            if self._can_restore(event, scope, file):
                # 模型主动读一条已遗忘的记忆：读取即恢复在册
                report = await store.restore(
                    file,
                    actor=self._event_actor(event),
                    audit=await self._audit_context(event),
                )
                if report.ok:
                    content = await store.read(file)
                    restored = True
                    if scope == memstore.SCOPE_BOARD:
                        # 留言板恢复也是留言板改动：所有会话的开头块下一轮
                        # 就要把这条告示送出去（PLAN 3.9.2 第 5 条）
                        self.invalidate_scope(memstore.SCOPE_BOARD)
                    logger.info(
                        LOG_PREFIX + f"{scope} 记忆 {file} 已从遗忘中恢复（模型读取）"
                    )
            else:
                # 别人的档案或留言板：只读遗忘副本，不替管理员恢复在册
                content = await store.read_forgotten(file)
                forgotten_read = content is not None
        if content is None:
            existing = store.list_files()
            listing = "、".join(existing) if existing else "（该作用域还没有记忆文件）"
            return f"文件 {file} 不存在。该作用域现有文件：{listing}"
        if not restored:
            # 恢复时已经记过一次使用
            await asyncio.to_thread(store.note_used, [file])
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        name = (file or "").strip().lstrip("/")
        # "看过"记的是磁盘上的原文摘要，不能把来源标注算进去
        raw_digest = _content_sha1(content)
        # 来源原始字段不交给模型（PLAN 3.9.1 第 4 条）；小本本里的条目
        # 出现在别的对话里时，换成"（小明在群聊里说的，3 天前）"这样的标注。
        doc = memstore.parse_memory(content)
        origin_note = ""
        if scope == memstore.SCOPE_NOTEBOOK:
            origin_note = origin.note(
                f"{scope}/{name}", doc.origin, origin.session_hash(umo)
            )
        content = origin.annotate(
            origin.strip_from_frontmatter(content), origin_note
        )
        # 读过最新版本：整篇重写前校验用（PLAN 3.8.4）。键与写入层一样
        # 去掉前导斜杠，避免 memory_read("/note.md") 与 note.md 对不上。
        rt = await self._runtime(umo)
        rt.seen[f"{scope}/{name}"] = raw_digest
        # 时效按 frontmatter 的 updated 戳算；老文件没有戳才退回 mtime
        written = memstore.parse_stamp(doc.updated) or store.mtime(file)
        notes = []
        if forgotten_read:
            notes.append(
                "（这条记忆当前处于已遗忘状态；只有本人、管理员或留言板管理员"
                "能让它恢复在册，现在只返回内容）"
            )
        if restored:
            notes.append("（这条记忆此前因长期未用已被遗忘，刚刚已恢复在册）")
        if scope == memstore.SCOPE_BOARD and self.notice_expired(doc.expires):
            # 过期的告示仍可读：文件保留，管理页可续期或删除（PLAN 3.9.2）
            notes.append(
                "（这条告示已过期，不再放进开头块；可以在管理页改到期日续期，"
                "或删除）"
            )
        note = recall.freshness_note(written) if written else ""
        if note:
            notes.append(note)
        if notes:
            return "\n".join(notes) + f"\n\n{content}"
        return content

    def _can_restore(
        self, event: AstrMessageEvent, scope: str, file: str
    ) -> bool:
        """读取已遗忘文件时能否顺手恢复在册。

        留言板是管理员的内容；人物档案只有本人或管理员能动；其他记忆
        读取即恢复。规则与写入层一致（PLAN 3.8.3 第 2、3 条）。悄悄话
        恢复会改动这段悄悄话的内容，状态不是「开」时只读遗忘副本、不恢复
        （3.13.3：只读不能新建、修改、删除；群聊悄悄话不受限制）。
        """
        if scope == memstore.SCOPE_WHISPER and self._whisper_grant_state(
            event
        ) not in ("", whisper_state.STATE_ON):
            return False
        admin = self._is_admin_event(event)
        if scope == memstore.SCOPE_BOARD:
            return admin
        subject = writer.person_id(file)
        if subject:
            sender_id, _ = self._sender_identity(event)
            return admin or (bool(sender_id) and sender_id == subject)
        return True

    @filter.llm_tool(name="memory_search")
    async def memory_search(
        self,
        event: AstrMessageEvent,
        query: str,
        scope: str = "all",
        mode: str = "all",
    ) -> str:
        """在记忆里全文搜索；索引被截断或不确定有没有时使用，直接搜文件内容。

        Args:
            query(string): 搜索词，可用空格分隔多个词
            scope(string): board、notebook、whisper 或 all（默认）
            mode(string): all（默认，所有词都命中）或 any（命中任一）
        """
        if not self._bool("enable_memory", True):
            return "记忆功能已在插件配置中停用。"
        query = (query or "").strip()
        if not query:
            return "query 不能为空。"
        mode = (mode or insights.SEARCH_ALL).strip().lower()
        if mode not in insights.SEARCH_MODES:
            return "mode 只能是 all 或 any。"
        scope = (scope or "all").strip().lower()
        if scope != "all" and scope not in memstore.SCOPES:
            return "scope 参数必须是 board、notebook、whisper 或 all。"
        stores: list[tuple[str, memstore.ScopeStore]] = []
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if scope in (memstore.SCOPE_BOARD, "all"):
            stores.append((memstore.SCOPE_BOARD, self._board_scope()))
        if scope in (memstore.SCOPE_NOTEBOOK, "all"):
            stores.append((memstore.SCOPE_NOTEBOOK, self._notebook_scope(event)))
        # 悄悄话只搜当前这段对话，永远不提供别的会话的目录
        if scope in (memstore.SCOPE_WHISPER, "all") and umo:
            stores.append((memstore.SCOPE_WHISPER, self._whisper_scope(umo)))
        hits: list[tuple[str, insights.SearchHit]] = []
        for label, store in stores:
            for hit in await store.search_hits(query, mode):
                hits.append((label, hit))
        # 各作用域合并后统一排序，最多 8 条；日记排在非日记后面，
        # 避免日记按文件名占满名额把真正的记忆挤掉
        hits.sort(key=lambda item: insights.search_key(item[1]))
        forgotten_hits: list[tuple[str, insights.SearchHit]] = []
        if self._forgetting_on():
            for label, store in stores:
                for hit in await store.search_forgotten_hits(query, mode):
                    forgotten_hits.append((label, hit))
        # 已遗忘结果也用同一套排序；它们排在活跃结果之后，并计入
        # 同一个 8 条上限，避免整体结果超长或日记在遗忘块里挤掉记忆
        forgotten_hits.sort(key=lambda item: insights.search_key(item[1]))
        shown_active = hits[: memstore.MAX_SEARCH_RESULTS]
        remaining = max(0, memstore.MAX_SEARCH_RESULTS - len(shown_active))
        shown_forgotten = forgotten_hits[:remaining]
        now = time.time()
        tz = self.expiry_timezone()
        current_session = origin.session_hash(umo)

        def expired(label: str, hit: insights.SearchHit) -> bool:
            # 只有留言板有到期日；过期的告示仍能搜到，结果里标注（PLAN 3.9.2）
            return label == memstore.SCOPE_BOARD and expiry.is_expired(
                hit.expires, now, tz
            )

        lines = [
            self._format_search_hit(
                label, hit, expired(label, hit), current_session, now
            )
            for label, hit in shown_active
        ]
        forgotten = [
            self._format_forgotten_hit(
                label, hit, expired(label, hit), current_session, now
            )
            for label, hit in shown_forgotten
        ]
        hidden = (
            len(hits)
            + len(forgotten_hits)
            - len(shown_active)
            - len(shown_forgotten)
        )
        if not lines and not forgotten:
            # 不回显 query：它可能包含群名或群号，结果文本不能再把它们带回来
            return "没有找到匹配的记忆。"
        text = "搜索结果（用 memory_read 读取完整内容）：\n" + "\n".join(lines + forgotten)
        if hidden:
            text += (
                f"\n（另有 {hidden} 条结果未显示；"
                "可缩小 scope 或增加搜索词）"
            )
        if forgotten:
            text += "\n标注「已遗忘」的是长期没用到而移出索引的记忆，用 memory_read 读取即自动恢复"
            text += "。"
        return text

    @staticmethod
    def _hit_origin_note(
        label: str,
        hit: insights.SearchHit,
        current_session: str,
        now: float | None = None,
    ) -> str:
        """搜索结果的来源标注；只有小本本可能来自别的对话（PLAN 3.9.1）。"""
        if label != memstore.SCOPE_NOTEBOOK or not hit.origin:
            return ""
        return origin.note(f"{label}/{hit.file}", hit.origin, current_session, now)

    @classmethod
    def _format_search_hit(
        cls,
        label: str,
        hit: insights.SearchHit,
        expired: bool = False,
        current_session: str = "",
        now: float | None = None,
    ) -> str:
        """一条搜索结果：文件名、类型、更新日期、来源，以及最多两行片段。"""
        updated = (
            time.strftime("%Y-%m-%d", time.localtime(hit.updated))
            if hit.updated > 0
            else "未知"
        )
        mark = "，已过期" if expired else ""
        head = (
            f"[{label}] {hit.file}"
            f"（{hit.mem_type or '未分类'}，更新 {updated}{mark}）"
        )
        note = cls._hit_origin_note(label, hit, current_session, now)
        if note:
            head += f"  {note}"
        snippets = hit.snippets or ("（正文匹配）",)
        return head + "\n" + "\n".join(f"  {line}" for line in snippets)

    @classmethod
    def _format_forgotten_hit(
        cls,
        label: str,
        hit: insights.SearchHit,
        expired: bool = False,
        current_session: str = "",
        now: float | None = None,
    ) -> str:
        """已遗忘结果沿用原来的单行标注与片段格式，同样带来源标注。"""
        snippet = hit.snippets[0] if hit.snippets else "（正文匹配）"
        mark = "·已过期" if expired else ""
        note = cls._hit_origin_note(label, hit, current_session, now)
        if note:
            snippet = f"{snippet}  {note}"
        return f"[{label}·已遗忘{mark}] {hit.file}: {snippet}"

    # ------------------------------------------------------------ 写工具

    def _tool_disabled(self) -> str:
        if not self._bool("enable_memory", True):
            return "记忆功能已在插件配置中停用。"
        return ""

    @staticmethod
    def _journal_scope_refusal(scope: str, file: str, mem_type: str = "") -> str:
        """日记写到小本本以外的作用域时的统一回执（PLAN 3.13.5）。

        ``file=journal``、``type=journal``、按日期命名的日记文件都算日记；
        悄悄话、留言板与群聊的悄悄话一律拒绝，回执说明可以记成悄悄话笔记。
        """
        if scope == memstore.SCOPE_NOTEBOOK:
            return ""
        raw = (file or "").strip().lstrip("/")
        if raw.lower() == writer.JOURNAL_TARGET:
            return writer.JOURNAL_SCOPE_RECEIPT
        name = writer.normalize_file(raw) if raw else ""
        # file=journal.md 这类写法也是日记占位名，不能当成普通笔记写进
        # 悄悄话；已有的 type=journal 不带头文件名由写入层的类型检查拦。
        if name.lower() == (
            f"{writer.JOURNAL_TARGET}{memstore.MEMORY_FILE_SUFFIX}"
        ):
            return writer.JOURNAL_SCOPE_RECEIPT
        if (
            (mem_type or "").strip().lower() == journal.JOURNAL_TYPE
            or journal.is_journal_name(name)
        ):
            return writer.JOURNAL_SCOPE_RECEIPT
        return ""

    async def _record_denied_journal(
        self, event: AstrMessageEvent, scope: str, file: str
    ) -> None:
        """悄悄话里写日记被日记规则拒绝时也留一条审计（PLAN 3.13.3）。

        日记规则的拒绝发生在授权检查之前；授权为「只读/无」时原来的
        拒绝审计不能丢，否则悄悄话写入被拒就没有记录了。
        """
        if scope != memstore.SCOPE_WHISPER:
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        sender_id, _ = self._sender_identity(event)
        store = self._whisper_scope(umo)
        try:
            await asyncio.to_thread(
                store.record_denied_write,
                file or writer.JOURNAL_TARGET,
                reason=writer.JOURNAL_SCOPE_RECEIPT,
                actor=self._event_actor(event),
                source=sender_id,
                audit=await self._audit_context(event),
            )
        except Exception:  # noqa: BLE001 - 审计失败不能改变拒绝本身
            logger.warning(LOG_PREFIX + "日记拒绝写入的审计失败", exc_info=True)

    async def _whisper_write_refusal(
        self, event: AstrMessageEvent, scope: str, file: str
    ) -> str:
        """写悄悄话被授权规则拒绝时返回回执；允许写入返回空串。

        只管 scope=whisper：小本本、留言板和写进小本本的日记不受悄悄话授权
        影响（PLAN 3.13.3 只要求拒绝写悄悄话）。管理员也不例外。拒绝也要进
        审计：只记哪个文件、谁、为什么，不碰正文，也不留历史或回收站。
        日记写到悄悄话在工具入口就按"只写小本本"拒绝（PLAN 3.13.5），
        不会走到这里。
        """
        if scope != memstore.SCOPE_WHISPER:
            return ""
        state = self._whisper_grant_state(event)
        if state in ("", whisper_state.STATE_ON):
            return ""
        label = whisper_state.STATE_LABELS.get(
            state, whisper_state.STATE_LABELS[whisper_state.STATE_NONE]
        )
        if state == whisper_state.STATE_READONLY:
            reason = (
                f"这段私聊的悄悄话是「{label}」：写入权限已经关掉，"
                "以前写下的内容还能读、会被召回。"
            )
        else:
            reason = f"这段私聊的悄悄话是「{label}」：还没有开过悄悄话层，不能写。"
        receipt = (
            reason
            + "如果这条内容可以公开，请改记小本本（scope=notebook）；"
            "如果不方便公开，就不要记，只在对话里说。"
        )
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        sender_id, _ = self._sender_identity(event)
        store = self._whisper_scope(umo)
        try:
            await asyncio.to_thread(
                store.record_denied_write,
                file,
                reason=reason,
                actor=self._event_actor(event),
                source=sender_id,
                audit=await self._audit_context(event),
            )
        except Exception:  # noqa: BLE001 - 审计失败不能改变拒绝本身
            logger.warning(LOG_PREFIX + "悄悄话拒绝写入的审计失败", exc_info=True)
        return receipt

    @staticmethod
    async def _tool_files(store: memstore.ScopeStore) -> set[str]:
        """作用域里当前在册的文件名；写入层据此判断"新建"还是"已有"。"""
        return set(await asyncio.to_thread(store.list_files))

    @staticmethod
    async def _tool_file_types(store: memstore.ScopeStore) -> dict[str, str]:
        """作用域里现有文件的类型（含已遗忘副本），agreement 规则按它判断对象。

        已遗忘的 agreement 不在在册 headers 里；如果只看在册文件，非管理员
        用一个不同 type 的同名 memory_write 就能把它顶进回收站，等于删了
        管理员的 agreement（PLAN 3.10.1 继承 3.9.1 第 5 条）。
        """
        headers = await asyncio.to_thread(store.headers)
        forgotten = await asyncio.to_thread(store.forgotten_headers)
        types = {header.file: header.type for header in forgotten}
        types.update({header.file: header.type for header in headers})
        return types

    @staticmethod
    def _existing_name(files: set[str], name: str) -> str:
        """在册文件里与 name 同名的那个；大小写不敏感文件系统上防止换个大小写绕过校验。"""
        lowered = name.lower()
        for item in files:
            if item.lower() == lowered:
                return item
        return ""

    def _refresh_after_tool_write(
        self,
        event: AstrMessageEvent,
        scope: str,
        files: list[str] | None = None,
        *,
        refresh_all: bool = False,
    ) -> None:
        """聊天工具改了记忆后，只作废必须作废的开头块快照。

        留言板的改动要立刻送到所有会话（PLAN 3.9.2 第 5 条）。小本本和
        悄悄话在对话中途由模型写入时不刷新快照：开头块要逐轮逐字不变才
        能命中前缀缓存，新内容由召回带上（PLAN 3.8.1）。两个例外：
        - agreement 是对机器人自己的要求，写入后要马上出现在开头块里
          （PLAN 3.10.1 继承 3.9.1 第 5 条）：小本本的 agreement 所有会话
          可见，作废全部快照；悄悄话的 agreement 只在这段对话里生效，
          作废本会话的快照，否则要等到自然刷新（最多到第二天）；
        - 删除或遗忘钉在开头块里的档案没有最新全文可附，继续注入旧内容
          等于让用户删不掉；
        - 日记文件名是开头块“今天/昨天日记文件”段的数据源（PLAN 3.13.5），
          写完日记要马上重建，否则已有会话的“今天”那行会一直是旧的。
        """
        if scope == memstore.SCOPE_BOARD:
            self.invalidate_scope(scope)
            return
        if scope == memstore.SCOPE_NOTEBOOK and any(
            self_profile.is_self_name(name) for name in (files or [])
        ):
            # self.md 常驻开头块：她自己改写后要马上生效，不能等自然刷新
            #（PLAN 3.13.4）；改心情与近况不走这里，不会动开头块缓存。
            self.invalidate_scope(scope)
            return
        if any(journal.is_journal_name(name) for name in (files or [])):
            # 日记文件名出现在开头块或本会话索引里，写完/删完要马上重建
            # 快照；小本本影响所有会话，悄悄话只影响本会话（PLAN 3.13.5）。
            if scope == memstore.SCOPE_NOTEBOOK:
                self.invalidate_scope(scope)
                return
            if scope == memstore.SCOPE_WHISPER:
                umo = str(getattr(event, "unified_msg_origin", "") or "")
                if umo:
                    self._invalidate_index_cache(umo)
                return
        if refresh_all:
            if scope == memstore.SCOPE_NOTEBOOK:
                self.invalidate_scope(scope)
                return
            if scope == memstore.SCOPE_WHISPER:
                umo = str(getattr(event, "unified_msg_origin", "") or "")
                if umo:
                    self._invalidate_index_cache(umo)
                return
        self._invalidate_pinned(scope, list(files or []))

    @staticmethod
    def _seen_digest(rt: RuntimeSession, scope: str, name: str) -> str:
        """取出这个文件被看过时的内容摘要；大小写不敏感文件系统上也对得上。"""
        ref = f"{scope}/{name}"
        digest = rt.seen.get(ref)
        if digest:
            return digest
        lowered = ref.lower()
        for key, value in rt.seen.items():
            if key.lower() == lowered:
                return value
        return ""

    async def _rewrite_problem(
        self,
        event: AstrMessageEvent,
        store: memstore.ScopeStore,
        scope: str,
        name: str,
        files: set[str],
    ) -> str:
        """整篇重写已有文件前必须读过它的最新版本（PLAN 3.8.4）。

        按内容哈希判断：memory_read、开头块或召回块里真正带过全文都算
        "看过"；文件在看过之后被别处改过就不匹配，同样拒绝。replace 与
        append 是局部修改，不受这条限制。
        """
        existing = self._existing_name(files, name)
        if not existing:
            return ""
        content = await store.read(existing)
        if content is None:
            return (
                f"{scope}/{existing} 存在但读不出来，无法确认你读过最新版本；"
                "请先用 memory_read 读取。"
            )
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        rt = await self._runtime(umo)
        if self._seen_digest(rt, scope, existing) != _content_sha1(content):
            return (
                f"整篇重写 {scope}/{existing} 前必须先读过它的最新版本："
                f"请先调用 memory_read（scope={scope}，file={existing}）确认当前内容；"
                "如果它在你读过之后被别处改过，也要先重读。"
            )
        return ""

    def _bot_name(self, event: AstrMessageEvent) -> str:
        """留言板代发署名里的机器人名。

        AstrBot 4.29.4 的事件没有公开的机器人昵称接口；先找平台实例上
        适配器自己提供的名称字段，取不到就用这个机器人在这个 AstrBot 里的
        platform_id（如 Bot-深海小鲸），不再退回 QQ 号（PLAN 3.9.5）。
        """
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

    async def _visible_files(self, event: AstrMessageEvent) -> set[str]:
        """当前这条消息能看到的记忆文件：留言板、小本本与本对话悄悄话。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        stores = [self._board_scope(), self._notebook_scope(event)]
        if umo:
            stores.append(self._whisper_scope(umo))
        names: set[str] = set()
        for store in stores:
            names.update(await asyncio.to_thread(store.list_files))
            names.update(store.forgotten_files())
        return names

    async def _receipt_hints(
        self, event: AstrMessageEvent, file: str, content: str, scope: str = ""
    ) -> list[str]:
        """写入回执的提醒：悬空的 [[链接]]、过长的文件、self.md 的精简线。"""
        hints: list[str] = []
        doc = memstore.parse_memory(content)
        if scope == memstore.SCOPE_NOTEBOOK and self_profile.is_self_name(file):
            # PLAN 3.13.4：超过 2500 字照常写入，但回执要提醒她精简
            hint = self_profile.soft_limit_hint(doc.body)
            if hint:
                hints.append(hint)
        missing = insights.dangling_links(
            memstore.extract_links(doc.body), await self._visible_files(event)
        )
        if missing:
            hints.append(
                "提醒：正文里的 "
                + "、".join(f"[[{name}]]" for name in missing)
                + " 在可见记忆里没有对应文件，需要时补上或改成已有文件名。"
            )
        reasons = insights.long_file_reasons(
            file,
            memstore.effective_type(file, doc.type),
            doc.body,
            len(content.encode("utf-8")),
        )
        if reasons:
            hints.append(
                f"提醒：{file} 已经很长（{'，'.join(reasons)}），"
                "建议按小节拆分或精简。"
            )
        return hints

    @staticmethod
    def _failed_receipt(result: writer.ApplyResult) -> str:
        return "写入失败：" + ("；".join(result.skipped) or "未知原因")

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
        disabled = self._tool_disabled()
        if disabled:
            return disabled
        store, scope, refused = self._tool_store(event, scope)
        if store is None:
            return refused
        raw_file = (file or "").strip()
        refused_journal = self._journal_scope_refusal(scope, raw_file, type)
        if refused_journal:
            await self._record_denied_journal(event, scope, raw_file)
            return refused_journal
        denied = await self._whisper_write_refusal(event, scope, raw_file)
        if denied:
            return denied
        if raw_file.lower() == writer.JOURNAL_TARGET:
            return (
                "写日记请用 memory_edit（scope=notebook，"
                "file=journal，mode=append），具体写到哪一篇由插件决定。"
            )
        provided_type = (type or "").strip()
        name = writer.normalize_file(raw_file)
        files = await self._tool_files(store)
        file_types = await self._tool_file_types(store)
        existing = self._existing_name(files, name)
        old_type = file_types.get(existing, "")
        problem = await self._rewrite_problem(event, store, scope, name, files)
        if problem:
            return problem
        if scope == memstore.SCOPE_BOARD and not (expires or "").strip():
            # 整篇重写留言板告示没给 expires 时沿用原日期：一次普通重写
            # 不该把告示变成长期有效。要清掉到期日，在管理页把日期清空。
            if existing:
                previous = await store.read(existing)
                if previous is not None:
                    kept, error = expiry.normalize(
                        memstore.parse_memory(previous).expires
                    )
                    # 旧文件里的坏日期不原样带回去（writer 会拒绝）：
                    # 按没有到期日处理，这次重写顺带把它修掉
                    expires = "" if error else kept
        sender_id, sender_name = self._sender_identity(event)
        op = {
            "op": writer.OP_WRITE,
            "scope": scope,
            "file": name,
            "type": type,
            "description": description,
            "content": content,
            # 只对留言板生效；writer 校验留言板的格式，其他作用域整条忽略
            "expires": expires,
        }
        if scope == memstore.SCOPE_BOARD:
            # 留言板告示必须带署名：机器人代发时由插件生成（PLAN 3.8.3）
            op["signature"] = writer.delegated_signature(
                sender_name, self._bot_name(event)
            )
        ops, skipped = writer.validate_operations(
            [op],
            files_by_scope={scope: files},
            sender=sender_id,
            admin=self._is_admin_event(event),
            file_types_by_scope={scope: file_types},
        )
        if not ops:
            return skipped[0] if skipped else "写入未通过校验。"
        result = await writer.apply_operations(
            {scope: store},
            ops,
            actor=self._event_actor(event),
            source=sender_id,
            origin_record=self._origin_for(event),
            audit=await self._audit_context(event),
        )
        if not result.ok:
            return self._failed_receipt(result)
        actual = result.changes[0][1]
        written = result.written.get(f"{scope}/{actual}", "")
        # 留言板改动马上刷新所有会话；小本本的 agreement 也要马上对所有
        # 会话生效，其余小本本/悄悄话写入不刷新快照
        new_type = memstore.effective_type(
            actual, memstore.parse_memory(written).type
        )
        self._refresh_after_tool_write(
            event,
            scope,
            [actual],
            refresh_all=(
                new_type == memstore.AGREEMENT_TYPE
                or old_type == memstore.AGREEMENT_TYPE
            ),
        )
        new_file = not existing
        head = f"已写入 {scope}/{actual}（{'新建' if new_file else '整篇重写'}）"
        detail = result.messages[0] if result.messages else result.message
        lines = [head + "。" + detail]
        if scope == memstore.SCOPE_BOARD and provided_type:
            lines.append("留言板告示不用填 type，已忽略。")
        lines.extend(
            await self._receipt_hints(
                event,
                actual,
                result.written.get(f"{scope}/{actual}", ""),
                scope,
            )
        )
        return "\n".join(lines)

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
            old_text(string): replace 的原文；section 的小节标题（必填）；append 的标题可空
            new_text(string): 新内容；append 与日记为追加正文
            description(string): 可选，同时更新一句话摘要
        """
        disabled = self._tool_disabled()
        if disabled:
            return disabled
        store, scope, refused = self._tool_store(event, scope)
        if store is None:
            return refused
        raw_file = (file or "").strip()
        refused_journal = self._journal_scope_refusal(scope, raw_file)
        if refused_journal:
            await self._record_denied_journal(event, scope, raw_file)
            return refused_journal
        denied = await self._whisper_write_refusal(event, scope, raw_file)
        if denied:
            return denied
        is_journal = raw_file.lower() == writer.JOURNAL_TARGET
        name = writer.JOURNAL_TARGET if is_journal else writer.normalize_file(raw_file)
        files = await self._tool_files(store)
        file_types = await self._tool_file_types(store)
        op = {
            "op": writer.OP_EDIT,
            "scope": scope,
            "file": name,
            "mode": mode,
            "old": old_text,
            "new": new_text,
            "description": description,
        }
        if is_journal:
            # 写入层按 content 收日记正文；模型给的参数是 new_text
            op["content"] = new_text
        sender_id, _ = self._sender_identity(event)
        ops, skipped = writer.validate_operations(
            [op],
            files_by_scope={scope: files},
            sender=sender_id,
            admin=self._is_admin_event(event),
            file_types_by_scope={scope: file_types},
        )
        if not ops:
            return skipped[0] if skipped else "修改未通过校验。"
        result = await writer.apply_operations(
            {scope: store},
            ops,
            actor=self._event_actor(event),
            source=sender_id,
            tz=self.expiry_timezone(),
            day_start_hour=self.journal_day_start_hour(),
            origin_record=self._origin_for(event),
            audit=await self._audit_context(event),
        )
        if not result.ok:
            return self._failed_receipt(result)
        actual = result.changes[0][1]
        written = result.written.get(f"{scope}/{actual}", "")
        # 留言板改动马上刷新所有会话；小本本的 agreement 也要马上生效
        old_type = file_types.get(self._existing_name(files, name), "")
        new_type = memstore.effective_type(
            actual, memstore.parse_memory(written).type
        )
        self._refresh_after_tool_write(
            event,
            scope,
            [actual],
            refresh_all=(
                new_type == memstore.AGREEMENT_TYPE
                or old_type == memstore.AGREEMENT_TYPE
            ),
        )
        head = f"已写日记 {scope}/{actual}" if is_journal else f"已修改 {scope}/{actual}"
        detail = result.messages[0] if result.messages else result.message
        lines = [head + "。" + detail]
        lines.extend(
            await self._receipt_hints(
                event,
                actual,
                result.written.get(f"{scope}/{actual}", ""),
                scope,
            )
        )
        return "\n".join(lines)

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
        disabled = self._tool_disabled()
        if disabled:
            return disabled
        store, scope, refused = self._tool_store(event, scope)
        if store is None:
            return refused
        raw_file = (file or "").strip()
        denied = await self._whisper_write_refusal(event, scope, raw_file)
        if denied:
            return denied
        name = writer.normalize_file(raw_file)
        if scope == memstore.SCOPE_NOTEBOOK and self_profile.is_self_name(name):
            return (
                f"{self_profile.SELF_FILENAME} 是常驻开头块的固定文件，不能删除；"
                "要清空或改写请用 memory_write / memory_edit。"
            )
        files = await self._tool_files(store)
        file_types = await self._tool_file_types(store)
        sender_id, _ = self._sender_identity(event)
        ops, skipped = writer.validate_operations(
            [
                {
                    "op": writer.OP_DELETE,
                    "scope": scope,
                    "file": name,
                    "reason": reason,
                }
            ],
            files_by_scope={scope: files},
            sender=sender_id,
            admin=self._is_admin_event(event),
            file_types_by_scope={scope: file_types},
        )
        if not ops:
            return skipped[0] if skipped else "删除未通过校验。"
        result = await writer.apply_operations(
            {scope: store},
            ops,
            actor=self._event_actor(event),
            source=sender_id,
            audit=await self._audit_context(event),
        )
        if not result.ok:
            return self._failed_receipt(result)
        actual = result.changes[0][1]
        # 删除没有最新全文可附：钉在开头块里的档案要作废，不能继续注入；
        # 删掉一条 agreement 同样要让所有会话马上不再看到它
        existing = self._existing_name(files, actual)
        old_type = file_types.get(existing, "").lower()
        self._refresh_after_tool_write(
            event,
            scope,
            [actual],
            refresh_all=old_type
            in (memstore.AGREEMENT_TYPE, journal.JOURNAL_TYPE),
        )
        lines = [
            f"已删除 {scope}/{actual}，已移入回收站，可恢复；"
            "对应索引行已同步移除。"
        ]
        reason = " ".join((reason or "").split())
        if reason:
            lines.append(f"原因：{reason}")
        return "\n".join(lines)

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
        disabled = self._tool_disabled()
        if disabled:
            return disabled
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        platform, kind, _target = registry.parse_umo(umo)
        if kind != registry.KIND_PRIVATE:
            return "心情和近况只在私聊里记录；群聊里不显示，也不能写。"
        platform = self._event_actor(event) or platform or self._platform_of(umo)
        if not platform:
            return "拿不到当前机器人的平台 ID，这次没有记录。"
        try:
            index = int(remove or 0)
        except (TypeError, ValueError):
            return "remove 必须是近况的序号（整数）；0 表示不删。"
        mood_text = prompts.neutralize_forgery(" ".join((mood or "").split()))
        status_text = prompts.neutralize_forgery(
            " ".join((status or "").split())
        )
        problem = now_state.text_problem(mood_text) if mood_text else ""
        if problem:
            return f"心情没有写入：{problem}"
        problem = now_state.text_problem(status_text) if status_text else ""
        if problem:
            return f"近况没有写入：{problem}"
        moment = time.time()
        expires_at = 0.0
        if status_text and (expires or "").strip():
            expires_at, error = now_state.parse_expires(
                expires, moment, self.expiry_timezone()
            )
            if error:
                return f"近况没有写入：{error}"
        name = ""
        try:
            name = str(event.get_sender_name() or "").strip()
        except Exception:  # noqa: BLE001 - 昵称只是显示用，取不到也能记
            name = ""
        where = now_state.where_label(name)
        changes: list[str] = []
        if index:
            rt = await self._runtime(umo)
            removed, message = self._now.remove_status(
                platform, index, moment, rt.now_statuses
            )
            if not removed:
                return message
            changes.append(message)
        if mood_text:
            self._now.set_mood(platform, mood_text, moment, where)
            changes.append("心情已更新。")
        if status_text:
            dropped = self._now.add_status(
                platform, status_text, moment, where, expires_at
            )
            changes.append("近况已记下。")
            if dropped is not None:
                changes.append(
                    f"近况已满 {now_state.MAX_STATUSES} 条，挤掉了最旧的一条。"
                )
        if not changes:
            return "没有要更新的内容。"
        return "".join(changes)

    # ============================================================ 管理指令

    async def _estimate_live(
        self, event: AstrMessageEvent, rt: RuntimeSession
    ) -> tuple[int, dict]:
        """没有请求统计时（插件刚加载、会话还没发过请求），从平台历史现场估算。

        返回 (总量, 分项构成)。拿不到请求现场的人格提示词与本轮输入，
        结果略低于请求路径的口径。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        try:
            mgr = self.context.conversation_manager
            cid = await mgr.get_curr_conversation_id(umo)
            if not cid:
                return 0, {}
            conversation = await mgr.get_conversation(umo, str(cid))
            raw = getattr(conversation, "history", "") or "[]"
            data = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(data, list):
                return 0, {}
            contexts = [m for m in data if isinstance(m, dict)]
        except Exception:  # noqa: BLE001
            logger.debug(LOG_PREFIX + "现场估算读取历史失败", exc_info=True)
            return 0, {}
        if not contexts:
            return 0, {}
        memory_on = self._bool("enable_memory", True)
        estimator = tokens.TokenEstimator()
        block = ""
        if memory_on:
            block = await self._index_block(rt, event) or ""
        # 工具声明取全局工具管理器里的启用工具（近似请求现场的 func_tool）
        try:
            toolset = self.context.get_llm_tool_manager().get_full_tool_set()
            for tool in list(toolset):
                if not getattr(tool, "active", True):
                    toolset.remove_tool(tool.name)
        except Exception:  # noqa: BLE001
            toolset = None
        tools_cost = (
            tool_schema_cost(toolset, estimator)
            if toolset is not None
            else estimator.scale(TOOL_SCHEMA_ALLOWANCE)
        )
        guidance = ""
        try:
            guidance = self._guidance(umo) if memory_on else ""
        except Exception:  # noqa: BLE001
            guidance = ""
        parts = {
            "system": estimator.text(guidance + ("\n\n" + block if block else "")),
            "plugin": estimator.text(block),
            "tools": tools_cost,
            "history": estimator.messages(contexts),
            "prompt": 0,
            "recall": 0,
        }
        return sum(
            value for key, value in parts.items() if key != "plugin"
        ), parts

    @staticmethod
    def _format_parts(parts: dict) -> str:
        """构成说明：系统提示词 → 插件开头块 → 工具声明 → 历史 → 本轮输入 → 召回。"""
        return (
            f"　构成：系统提示词 {parts.get('system', 0)}"
            f" + 插件开头块 {parts.get('plugin', 0)}"
            f" + 工具声明 {parts.get('tools', 0)}"
            f" + 历史 {parts.get('history', 0)}"
            f" + 本轮输入 {parts.get('prompt', 0)}"
            f" + 召回 {parts.get('recall', 0)}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("mb_status")
    async def show_status(self, event: AstrMessageEvent):
        """查看鲸群记忆当前会话的记忆与上下文状态。"""
        umo = str(event.unified_msg_origin)
        rt = await self._runtime(umo)
        context = await self.context_status(umo)
        window = context["window"]
        window_note = context["windowNote"]
        board_files = self._board_scope().list_files()
        notebook_store = self._notebook_scope(event)
        notebook_files = notebook_store.list_files()
        whisper_store = self._whisper_scope(umo)
        whisper_files = whisper_store.list_files()
        try:
            long_files = await notebook_store.long_files()
        except Exception:  # noqa: BLE001 - 状态命令不能因单个文件读失败而崩掉
            logger.debug(LOG_PREFIX + "小本本长文件扫描失败", exc_info=True)
            long_files = []
        stats = rt.stats
        summary = await self.astrbot_summary(umo)

        estimate_lines: list[str] = []
        if stats.estimate > 0:
            estimate_lines.append(f"最近一次请求估算：{stats.estimate} tokens")
            estimate_lines.append(self._format_parts(stats.parts))
        else:
            live, live_parts = await self._estimate_live(event, rt)
            if live > 0:
                estimate_lines.append(
                    f"当前上下文现场估算：{live} tokens"
                    "（未含人格提示词与本轮输入）"
                )
                estimate_lines.append(self._format_parts(live_parts))
            else:
                estimate_lines.append("最近一次请求估算：0 tokens")
        estimate_lines.append(
            "最近一次实际上报："
            + (f"{stats.actual} tokens" if stats.actual > 0 else "提供商未上报")
            + "；缓存命中："
            + (
                f"{stats.cache_hit} tokens"
                if stats.cache_hit >= 0
                else "提供商未上报"
            )
        )
        limit = context["turnLimit"]
        selected_tidy = self._tidy.selected_model()
        limit_line = (
            f"AstrBot 轮数上限：{limit}（由 AstrBot 自行截断）"
            if limit > 0
            else "AstrBot 轮数上限：未设置"
        )
        lines = [
            "鲸群记忆 状态",
            f"记忆：{'启用' if self._bool('enable_memory', True) else '停用'}"
            f"（留言板 {len(board_files)} 个文件 / 小本本 {len(notebook_files)} 个文件"
            f" / 本对话悄悄话 {len(whisper_files)} 个文件）",
            f"上下文窗口：{window if window > 0 else '未知'}（{window_note or 'AstrBot 未提供'}）",
            limit_line,
            *estimate_lines,
            "AstrBot 摘要："
            + (f"有（{len(summary)} 字）" if summary else "AstrBot 还没有压缩过这段对话"),
            "记忆整理：管理页手动发起，使用选定的整理模型"
            + (
                f"（{selected_tidy['providerId']}）"
                if selected_tidy
                else "（还没有选择）"
            ),
            f"相关记忆召回：{self._recall_label()}",
            f"记忆遗忘：{self._forget_label(umo)}",
            f"小本本长文件：{self._long_files_label(long_files)}",
            "记忆管理页：AstrBot WebUI 侧边栏「插件页面」",
        ]
        if context["userIdentifier"]:
            lines.insert(
                -1,
                "提示：AstrBot 的「用户识别」开着，发送者会被标注两次；"
                "可以关掉 AstrBot 的「用户识别」，由本插件接管",
            )
        yield event.plain_result("\n".join(lines))

    async def astrbot_summary(self, umo: str) -> str:
        """当前对话历史里 AstrBot 最近一次压缩摘要的正文；没有返回空串。

        AstrBot 4.29.4 把摘要写成一条以 `Our previous history conversation
        summary: ` 开头的 user 消息（core/agent/context/ 下的摘要模块约 296 行），
        这里只读平台保存的历史，不改动它。
        """
        try:
            mgr = self.context.conversation_manager
            cid = await mgr.get_curr_conversation_id(umo)
            if not cid:
                return ""
            conversation = await mgr.get_conversation(umo, str(cid))
            raw = getattr(conversation, "history", "") or "[]"
            data = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(data, list):
                return ""
            return context_stats.latest_astrbot_summary(data)
        except Exception:  # noqa: BLE001 - 面板读不到摘要不能影响其他功能
            logger.debug(LOG_PREFIX + "读取 AstrBot 摘要失败", exc_info=True)
            return ""

    @staticmethod
    def _long_files_label(files: list[insights.LongFile]) -> str:
        """当前会话里超过阈值的文件列表；没有就写"无"。"""
        if not files:
            return "无"
        return "；".join(
            f"{item.file}（{'，'.join(item.reasons)}）" for item in files
        )

    def _forget_label(self, umo: str) -> str:
        if not self._forgetting_on():
            return "关闭"
        count = len(self._whisper_scope(umo).forgotten_files())
        return f"{self._forget_after_days()} 天没用到即遗忘（本对话悄悄话已遗忘 {count} 条）"

    def _recall_label(self) -> str:
        limit = self._int("recall_max_files", recall.DEFAULT_MAX_FILES)
        if limit <= 0:
            return "关闭"
        return f"关键词匹配，每轮最多 {limit} 条"

    async def terminate(self):
        """卸载/重载时：撤下 WebUI 接口、取消后台扫描任务、登记簿落盘。

        上下文统计与记忆在每次变更时已即时落盘。
        """
        self.dashboard.unregister()
        # 先停整理任务：否则插件重载后旧实例的后台任务还会继续跑，
        # 写同一份 tidy/<作用域>.task.json，把新实例的方案覆盖掉
        await self.dashboard.stop_background()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._flush_registry()
