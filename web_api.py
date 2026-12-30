"""WebUI 记忆管理页的后端接口。

页面（pages/memory）经 AstrBot 的插件页面桥接调用这里注册的接口，
管理员可以查看并编辑三层记忆（留言板 / 小本本 / 悄悄话）、发布带署名的
留言板告示、手动整理记忆、查看只读的上下文统计，以及导出导入备份、
在作用域之间或平台改名后迁移记忆。

接口约定：
    - 只用 GET / POST；成功返回 {"status": "ok", "message": "", "data": {...}}，
      失败返回 {"status": "error", "message": "原因", "data": {}}，HTTP 状态码
      一律 200（面板把 status=error 转成页面里的报错文案）。
    - 作用域用 scope=board|notebook|whisper 加 key 定位：board 无键，
      notebook 的键是平台目录名，whisper 的键是会话目录名。目录名先校验
      格式再拼路径，不接受任何路径片段。
    - 管理页是管理员操作，所以可以编辑任意会话的悄悄话、直接写留言板；
      聊天工具与召回没有这些通道（PLAN 3.8.3）。
    - 改动记忆后作废相应会话的索引快照，下一轮对话就能看到。
    - 页面在沙箱 iframe 里用不了 localStorage，上次发布告示用的署名记在
      插件数据目录的 state/webui.json，由 overview 带给页面预填。

AstrBot v4.24.1 起支持插件页面；更早的版本没有 register_web_api，
这里静默跳过注册，插件其余功能照常。
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from astrbot.api import logger

from .core import (
    consolidate,
    context_stats,
    expiry,
    history,
    insights,
    journal,
    memstore,
    origin,
    registry,
    self_profile,
    shared_context,
    tidy,
    transfer,
    whisper_state,
    writer,
)

if TYPE_CHECKING:
    from .main import MemoryPodPlugin

try:  # v4.26 起的插件 Web API 请求对象
    from astrbot.api.web import request as _plugin_request
except ImportError:  # 更早的版本走 Quart
    _plugin_request = None

PLUGIN_NAME = "astrbot_plugin_memory_pod"
ROUTE_PREFIX = f"/{PLUGIN_NAME}/"
LOG_PREFIX = "[MemoryPod] "

SCOPE_BOARD = memstore.SCOPE_BOARD
SCOPE_NOTEBOOK = memstore.SCOPE_NOTEBOOK
SCOPE_WHISPER = memstore.SCOPE_WHISPER
SCOPES = memstore.SCOPES

MAX_REMARK = 64
MAX_QUERY = 200
MAX_BOARD_TITLE = 120
MAX_BOARD_BODY = 8000
# 移动单个文件时目标同名文件的处理（PLAN 3.12.2）：保留两份、用搬来的
# 覆盖，或者页面预览时目标里还没有同名文件（create，写入时若刚出现同名
# 文件就拒绝，见 migrate_file）。
MOVE_KEEP_BOTH = "keep"
MOVE_OVERWRITE = "overwrite"
MOVE_CREATE = "create"
MOVE_CONFLICTS = (MOVE_KEEP_BOTH, MOVE_OVERWRITE, MOVE_CREATE)
# 告示卡片上显示的正文开头（字符数）；完整正文在详情里看
BOARD_EXCERPT_CHARS = 280
# 导出、导入的暂存：先生成再下载、先预演再执行，期间内容放在内存里
STAGE_TTL = 30 * 60
MAX_STAGED = 4
# 管理页的偏好（目前只有上次发布告示用的署名），放在插件数据目录的 state/ 下。
# 页面跑在不带 allow-same-origin 的沙箱 iframe 里，用不了 localStorage，
# 所以"记住上次填的署名"（PLAN 3.8.3）只能记在服务端。
PREFS_FILENAME = "webui.json"


class ApiError(Exception):
    """可以直接展示给管理员的错误。"""


def _ok(data: Any = None, message: str = "") -> dict:
    data = {} if data is None else data
    # 面板只把 data 转交给页面，提示文案（如索引快满）随 data 一起带过去
    if message and isinstance(data, dict):
        data.setdefault("message", message)
    return {"status": "ok", "message": message, "data": data}


def _error(message: str) -> dict:
    return {"status": "error", "message": message, "data": {}}


def _query(name: str, default: str = "") -> str:
    if _plugin_request is not None:
        value = _plugin_request.query.get(name, default)
    else:
        from quart import request

        value = request.args.get(name, default)
    return str(value if value is not None else default)


async def _body() -> dict:
    if _plugin_request is not None:
        data = await _plugin_request.json(default={})
    else:
        from quart import request

        data = await request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _text(raw: Any, limit: int | None = None) -> str:
    value = str(raw if raw is not None else "")
    return value[:limit] if limit else value


def _header_dict(header: memstore.MemoryHeader, scope: str = "") -> dict:
    return {
        "file": header.file,
        "name": header.name,
        "description": header.description,
        "type": header.type,
        "mtime": header.mtime,
        "updated": header.updated,
        "created": header.created,
        "source": header.source,
        "signature": header.signature,
        # 到期日只属于留言板（PLAN 3.9.2 第 1 条）；其他作用域即使文件里
        # 残留 expires 也不展示，避免页面显示没有意义的日期
        "expires": header.expires if scope == SCOPE_BOARD else "",
        "size": header.size,
        "links": header.links,
        "lastUsed": header.last_used,
        "uses": header.uses,
        "forgottenAt": header.forgotten_at,
        # 列表里的"来源"：只给会话类型、说话人与时间；群名只在文件详情里
        # 从审计日志读（PLAN 3.9.1 第 6 条）
        "origin": _origin_brief(header.origin),
    }


def _origin_brief(origin_text: str) -> list[dict]:
    """frontmatter 里的来源记录，按写入先后排列；不带会话哈希与群名。"""
    return [
        {
            "kind": record.kind,
            "speaker": record.speaker,
            "name": record.name,
            "ts": record.ts,
        }
        for record in origin.parse(origin_text)
    ]


def _excerpt(body: str, limit: int = BOARD_EXCERPT_CHARS) -> str:
    """正文开头一段（空白折叠成单个空格），给告示卡片用。"""
    text = " ".join((body or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _board_excerpts(
    store: memstore.ScopeStore, headers: list[memstore.MemoryHeader]
) -> dict[str, str]:
    """留言板每条告示的正文开头（同步，放进线程执行）。"""
    result: dict[str, str] = {}
    for header in headers:
        content = store._read_text_lenient(header.file)
        if content is None:
            continue
        result[header.file] = _excerpt(memstore.parse_memory(content).body)
    return result


def _file_flags(
    store: memstore.ScopeStore, headers: list[memstore.MemoryHeader]
) -> dict[str, dict]:
    """文件列表里的提醒标记：悬空链接与过长文件（同步，放进线程执行）。"""
    available = {header.file for header in headers} | set(store.forgotten_files())
    flags: dict[str, dict] = {}
    for header in headers:
        content = store._read_text_lenient(header.file)
        if content is None:
            continue
        doc = memstore.parse_memory(content)
        missing = insights.dangling_links(
            memstore.extract_links(doc.body), available
        )
        reasons = insights.long_file_reasons(
            header.file, doc.type, doc.body, len(content.encode("utf-8"))
        )
        if missing or reasons:
            flags[header.file] = {
                "dangling": missing,
                "long": reasons,
            }
    return flags


def _origin_info(
    store: memstore.ScopeStore, name: str, origin_text: str
) -> list[dict]:
    """文件详情里的来源：origin 记录加上审计里的群名与会话键。

    群名只在管理页显示，记忆文件里没有；同一说话人取最近一次审计行。
    """
    records = origin.parse(origin_text)
    if not records:
        return []
    rows = [
        row for row in store.audit_entries() if str(row.get("file") or "") == name
    ]
    by_source: dict[str, list[dict]] = {}
    by_session: dict[str, list[dict]] = {}
    for row in rows:
        source = str(row.get("source") or "")
        if source:
            by_source.setdefault(source, []).append(row)
        session = str(row.get("session") or "")
        if session:
            by_session.setdefault(origin.session_hash(session), []).append(row)

    def pick(record: origin.Origin) -> dict:
        """按会话短哈希精确对上审计行；对不上再取说话人里最近的。"""
        same_session = by_session.get(record.session)
        if same_session:
            return same_session[-1]
        candidates = by_source.get(record.speaker)
        if not candidates:
            # 对不上就不显示群名：拿这个文件最后一条无关审计顶上会把
            # 来源说成另一个群
            return {}
        return min(
            candidates,
            key=lambda row: abs(float(row.get("ts") or 0) - record.ts),
        )

    result: list[dict] = []
    for record in records:
        row = pick(record)
        item = {
            "kind": record.kind,
            "speaker": record.speaker,
            "name": record.name,
            "ts": record.ts,
        }
        if row:
            item["session"] = str(row.get("session") or "")
            item["group"] = str(row.get("group") or "")
            item["admin"] = bool(row.get("admin"))
        result.append(item)
    return result


def _history_dict(version: history.HistoryVersion) -> dict:
    return {
        "file": version.file,
        "version": version.version,
        "action": version.action,
        "ts": version.ts,
        "mtime": version.mtime,
        "size": version.size,
        "actor": version.actor,
        "source": version.source,
    }


def _trash_dict(entry: history.TrashEntry) -> dict:
    return {
        "entry": entry.entry,
        "file": entry.file,
        "ts": entry.ts,
        "mtime": entry.mtime,
        "size": entry.size,
        "action": entry.action,
        "actor": entry.actor,
        "source": entry.source,
    }


def _record_dict(key: str, record: registry.SessionRecord | None) -> dict:
    if record is None:
        platform, kind, target = registry.guess_from_key(key)
        record = registry.SessionRecord(
            key=key, platform=platform, kind=kind, target=target
        )
    return {
        "key": key,
        "umo": record.umo,
        "platform": record.platform,
        "kind": record.kind,
        "target": record.target,
        "name": record.name,
        "remark": record.remark,
        "firstSeen": record.first_seen,
        "lastActive": record.last_active,
    }


def _context_dict(stats: context_stats.ContextStats) -> dict:
    return {
        "parts": dict(stats.parts or {}),
        "estimate": stats.estimate,
        "actual": stats.actual,
        "cacheHit": stats.cache_hit,
        "requestAt": stats.request_at,
    }


# main.py 的 _astrbot_window 给上下文窗口写的来源说明（中文句子）→ 稳定的来源代码。
# 页面按界面语言自己写说明，不显示这句中文；认不出来的说明原样交给页面兜底。
_WINDOW_NOTE_PREFIXES = (
    ("跟随 AstrBot 的提供商配置", "provider"),
    ("跟随 AstrBot 的内置模型表", "builtin"),
    ("跟随 AstrBot 的上下文窗口兜底值", "fallback"),
)


def _context_info(status: dict) -> dict:
    """上下文状态（窗口、轮数上限、用户识别）加上窗口来源代码与模型名。"""
    data = dict(status or {})
    note = str(data.get("windowNote") or "")
    source, model = "", ""
    for prefix, code in _WINDOW_NOTE_PREFIXES:
        if note.startswith(prefix):
            source = code
            if code == "builtin":
                match = re.search(r"[（(](.+)[）)]\s*$", note)
                model = match.group(1) if match else ""
            break
    data["windowSource"] = source
    data["windowModel"] = model
    return data


def _scan_scope(store: memstore.ScopeStore) -> tuple[int, float]:
    """(记忆文件数, 最近写入时间)；同步，放进线程执行。"""
    count = 0
    latest = 0.0
    if not store.root.is_dir():
        return 0, 0.0
    for name in store.list_files():
        count += 1
        mtime = store.mtime(name) or 0.0
        latest = max(latest, mtime)
    return count, latest


class MemoryDashboard:
    """把 WebUI 接口挂到 AstrBot 上，并实现每个接口。"""

    def __init__(self, plugin: "MemoryPodPlugin"):
        self.plugin = plugin
        self.transfer = transfer.MemoryTransfer(plugin._store, plugin._registry)
        # 令牌 -> (过期时间, 内容)：生成好的备份、上传待导入的备份
        self._staged: dict[str, tuple[float, Any]] = {}
        # 整理任务的调度：每处一个任务，同时最多跑 tidy.MAX_ACTIVE_TASKS 处
        self.tidy_runner = tidy.TidyRunner(tidy.MAX_ACTIVE_TASKS)

    # ------------------------------------------------------------ 注册

    def _routes(self) -> list[tuple[str, str, Callable[[], Awaitable[dict]], str]]:
        return [
            ("overview", "GET", self.overview, "记忆管理：三层记忆总览"),
            ("shared/context", "POST", self.shared_dialog, "记忆管理：共享私聊上下文"),
            ("scope", "GET", self.scope_detail, "记忆管理：作用域详情"),
            ("file", "GET", self.file_detail, "记忆管理：读取记忆文件"),
            ("search", "GET", self.search, "记忆管理：全文搜索"),
            ("whisper/context", "GET", self.whisper_context, "记忆管理：上下文统计"),
            ("forgotten/file", "GET", self.forgotten_file, "记忆管理：读取已遗忘的文件"),
            ("file/save", "POST", self.file_save, "记忆管理：保存记忆文件"),
            ("file/delete", "POST", self.file_delete, "记忆管理：删除记忆文件"),
            ("file/forget", "POST", self.file_forget, "记忆管理：遗忘记忆文件"),
            ("forgotten/restore", "POST", self.forgotten_restore, "记忆管理：恢复已遗忘的文件"),
            ("forgotten/delete", "POST", self.forgotten_delete, "记忆管理：删除已遗忘的文件（移入回收站）"),
            ("history/versions", "GET", self.history_versions, "记忆管理：文件的历史版本"),
            ("history/file", "GET", self.history_file, "记忆管理：读取某一历史版本"),
            ("history/restore", "POST", self.history_restore, "记忆管理：恢复历史版本"),
            ("trash", "GET", self.trash_entries, "记忆管理：回收站列表"),
            ("trash/file", "GET", self.trash_file, "记忆管理：读取回收站条目"),
            ("trash/restore", "POST", self.trash_restore, "记忆管理：从回收站恢复"),
            ("trash/delete", "POST", self.trash_delete, "记忆管理：彻底删除回收站条目"),
            ("file/purge", "POST", self.file_purge, "记忆管理：彻底删除文件及其历史"),
            ("index/rebuild", "POST", self.index_rebuild, "记忆管理：重建索引"),
            ("whisper/remark", "POST", self.whisper_remark, "记忆管理：会话备注"),
            ("whisper/grant", "POST", self.whisper_grant, "记忆管理：悄悄话按人授权"),
            ("whisper/purge", "POST", self.whisper_purge, "记忆管理：清除会话数据"),
            ("board/publish", "POST", self.board_publish, "记忆管理：发布留言板告示"),
            ("tidy/models", "GET", self.tidy_models, "记忆管理：可用的整理模型"),
            ("tidy/model", "POST", self.tidy_model_select, "记忆管理：选择整理模型"),
            ("tidy/timeout", "POST", self.tidy_timeout, "记忆管理：整理超时"),
            ("tidy/start", "POST", self.tidy_start, "记忆管理：开始整理（后台任务）"),
            ("tidy/task", "GET", self.tidy_task, "记忆管理：整理任务状态"),
            ("tidy/tasks", "GET", self.tidy_tasks, "记忆管理：全部整理任务状态"),
            ("tidy/cancel", "POST", self.tidy_cancel, "记忆管理：取消整理任务"),
            (
                "consolidate/apply",
                "POST",
                self.consolidate_apply,
                "记忆管理：应用整理方案",
            ),
            ("tidy/runs", "GET", self.tidy_runs, "记忆管理：整理记录"),
            ("tidy/undo", "POST", self.tidy_undo, "记忆管理：撤销整理"),
            ("migrate/info", "GET", self.migrate_info, "记忆管理：迁移可选项"),
            ("export/prepare", "POST", self.export_prepare, "记忆管理：生成备份"),
            ("export/file", "GET", self.export_file, "记忆管理：下载备份"),
            ("import/preview", "POST", self.import_preview, "记忆管理：预览导入"),
            ("import/apply", "POST", self.import_apply, "记忆管理：导入备份"),
            ("migrate/scope", "POST", self.migrate_scope, "记忆管理：迁移一处记忆"),
            ("migrate/file", "POST", self.migrate_file, "记忆管理：移动单个文件"),
            ("migrate/platform", "POST", self.migrate_platform, "记忆管理：平台改名迁移"),
        ]

    def register(self) -> None:
        context = self.plugin.context
        register = getattr(context, "register_web_api", None)
        if not callable(register):
            logger.info(
                LOG_PREFIX
                + "当前 AstrBot 版本不支持插件 Web 接口，记忆管理页不可用"
                "（需要 v4.24.1 及以上），其余功能不受影响"
            )
            return
        # 插件重载时旧实例的路由可能还在，先清掉再挂新的
        self._purge_routes()
        for path, method, handler, desc in self._routes():
            register(ROUTE_PREFIX + path, self._wrap(handler), [method], desc)

    def unregister(self) -> None:
        self._purge_routes()

    async def wait_background(self) -> None:
        """等整理任务跑完；测试驱动后台任务用，页面不会调用。"""
        await self.tidy_runner.wait()

    async def stop_background(self) -> None:
        """插件卸载/重载时取消整理任务，别让旧实例继续写任务状态。"""
        await self.tidy_runner.stop()

    def _purge_routes(self) -> None:
        apis = getattr(self.plugin.context, "registered_web_apis", None)
        if isinstance(apis, list):
            apis[:] = [
                api
                for api in apis
                if not str(api[0] if api else "").startswith(ROUTE_PREFIX)
            ]

    @staticmethod
    def _wrap(handler: Callable[[], Awaitable[dict]]):
        async def view(*_args, **_kwargs):
            try:
                return await handler()
            except (ApiError, transfer.TransferError, tidy.TidyError) as exc:
                return _error(str(exc))
            except Exception:  # noqa: BLE001 - 接口异常不能打断面板
                logger.error(LOG_PREFIX + "记忆管理接口出错", exc_info=True)
                return _error("服务器内部错误，详情见 AstrBot 日志")

        view.__name__ = f"memory_pod_{handler.__name__}"
        return view

    # ------------------------------------------------------------ 定位

    def _scope_key(self, raw: Any, scope: str) -> str:
        key = _text(raw).strip()
        if not memstore.is_scope_key(key):
            raise ApiError("平台标识不合法" if scope == SCOPE_NOTEBOOK else "会话标识不合法")
        return key

    def _scope(self, scope: Any, key: Any) -> tuple[str, str, memstore.ScopeStore]:
        scope = _text(scope).strip().lower()
        if scope == SCOPE_BOARD:
            return SCOPE_BOARD, "", self.plugin._store.board_scope()
        if scope == SCOPE_NOTEBOOK:
            notebook_key = self._scope_key(key, scope)
            store = self.plugin._store.notebook_scope_by_key(notebook_key)
            if store is None:
                raise ApiError("平台标识不合法")
            return SCOPE_NOTEBOOK, notebook_key, store
        if scope == SCOPE_WHISPER:
            whisper_key = self._scope_key(key, scope)
            store = self.plugin._store.whisper_scope_by_key(whisper_key)
            if store is None:
                raise ApiError("会话标识不合法")
            return SCOPE_WHISPER, whisper_key, store
        raise ApiError("作用域只能是 board、notebook 或 whisper")

    def _scope_from_query(self):
        return self._scope(_query("scope"), _query("key"))

    def _scope_from_body(self, body: dict):
        return self._scope(body.get("scope"), body.get("key"))

    @staticmethod
    def _file_name(raw: Any) -> str:
        name = _text(raw).strip()
        if name and not name.endswith(memstore.MEMORY_FILE_SUFFIX):
            name += memstore.MEMORY_FILE_SUFFIX
        # 不分大小写：Windows / macOS 上 memory.md 和 MEMORY.md 是同一个文件
        if name.lower() == memstore.INDEX_FILENAME.lower():
            raise ApiError("MEMORY.md 由插件自动维护，不能当记忆文件")
        if not name or not memstore.ScopeStore.is_valid_name(name):
            raise ApiError("文件名不合法：" + memstore.ScopeStore.path_rules())
        return name

    def _changed(self, scope: str, key: str | None) -> None:
        self.plugin.invalidate_scope(scope, key)

    def _scope_label(self, scope: str, key: str | None) -> str:
        # 整理提示词会发给管理员选定的整理模型，群名/群号不能进去（PLAN 3.9.1）
        return tidy.scope_label(scope, key)

    def _stage(self, payload: Any) -> str:
        now = time.time()
        for token, (expires, _) in list(self._staged.items()):
            if expires < now:
                del self._staged[token]
        while len(self._staged) >= MAX_STAGED:
            del self._staged[min(self._staged, key=lambda t: self._staged[t][0])]
        token = secrets.token_urlsafe(16)
        self._staged[token] = (now + STAGE_TTL, payload)
        return token

    def _staged_payload(self, raw: Any) -> Any:
        found = self._staged.get(_text(raw).strip())
        if found is None or found[0] < time.time():
            raise ApiError("内容已过期，请重新选择备份文件或重新生成")
        return found[1]

    @staticmethod
    def _tidy_info(meta: tidy.TidyMeta) -> dict:
        return {
            "lastRun": meta.last_run,
            "outcome": meta.outcome,
            "message": meta.message,
        }

    def _config_days(self, key: str) -> int:
        """保留期配置（天），与 ScopeStore.set_retention 同一口径：0 为永久。"""
        config = getattr(self.plugin, "config", None) or {}
        try:
            return max(0, int(config.get(key, history.DEFAULT_KEEP_DAYS)))
        except (TypeError, ValueError, AttributeError):
            return history.DEFAULT_KEEP_DAYS

    # ------------------------------------------------------------ 管理页偏好

    def _prefs_path(self) -> Path:
        return Path(self.plugin._state_dir) / PREFS_FILENAME

    def _load_prefs(self) -> dict:
        """读管理页偏好；没有或损坏时当作空（同步，放进线程执行）。"""
        try:
            data = json.loads(self._prefs_path().read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_prefs(self, changes: dict) -> None:
        """合并写入管理页偏好，原子替换（同步，放进线程执行）。"""
        data = self._load_prefs()
        data.update(changes)
        path = self._prefs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    def _last_signature(self) -> str:
        raw = self._load_prefs().get("boardSignature")
        if not isinstance(raw, str):
            return ""
        return " ".join(raw.split())[: memstore.MAX_SIGNATURE_CHARS]

    # ------------------------------------------------------------ 查询

    async def shared_dialog(self) -> dict:
        body = await _body()
        shared = self.plugin.shared
        platform = body.get("platform")
        if platform not in [row["platform"] for row in shared.options(self.plugin)]:
            raise ApiError("请选择有效的 QQ 机器人")
        try:
            if body.get("action") == "restart":
                await shared.restart(self.plugin, platform)
            elif isinstance(body.get("enabled"), bool):
                shared.configure(platform, body["enabled"])
            else:
                raise ApiError("请选择开关状态或新建对话")
        except ValueError as exc:
            raise ApiError(str(exc)) from exc
        return _ok({"sharedContexts": shared.options(self.plugin)})

    async def overview(self) -> dict:
        plugin = self.plugin
        store = plugin._store
        records = plugin._registry.all()
        whisper_keys = sorted(set(store.whisper_keys()) | set(records))
        notebook_keys = store.notebook_keys()
        board_scope = store.board_scope()
        notebook_scopes = {
            key: store.notebook_scope_by_key(key) for key in notebook_keys
        }
        whisper_scopes = {
            key: store.whisper_scope_by_key(key)
            for key in whisper_keys
            if store.whisper_scope_by_key(key) is not None
        }
        grants = self.plugin._whisper_grants

        def collect() -> tuple[int, float, list[dict], list[dict]]:
            board_count, board_latest = _scan_scope(board_scope)
            notebooks = []
            for key, scope in notebook_scopes.items():
                count, latest = _scan_scope(scope) if scope else (0, 0.0)
                notebooks.append(
                    {"key": key, "platform": key, "fileCount": count, "updatedAt": latest}
                )
            whispers = []
            for key, scope in whisper_scopes.items():
                count, latest = _scan_scope(scope) if scope else (0, 0.0)
                item = _record_dict(key, records.get(key))
                item.update(fileCount=count, updatedAt=latest)
                if item["kind"] == registry.KIND_PRIVATE:
                    # 管理页按人开、关悄悄话（PLAN 3.13.3）；群聊没有授权状态。
                    # 旧目录没有登记记录时用配置里的平台 ID 还原真实身份，
                    # 否则平台名里的非 ASCII 字符会让页面和运行时对不上。
                    platform, _, target = self._whisper_identity(key)
                    if platform and target:
                        item["platform"] = platform
                        item["target"] = target
                    item["whisperState"] = (
                        grants.state(platform, target)
                        if platform and target
                        else grants.default
                    )
                    if target == shared_context.TARGET:
                        item["shared"] = True
                        item["whisperState"] = whisper_state.STATE_ON
                whispers.append(item)
            return board_count, board_latest, notebooks, whispers

        board_count, board_latest, notebooks, whispers = await asyncio.to_thread(
            collect
        )
        last_signature = await asyncio.to_thread(self._last_signature)
        return _ok(
            {
                "memoryEnabled": plugin._bool("enable_memory", True),
                "sharedContexts": plugin.shared.options(plugin),
                "board": {
                    "fileCount": board_count,
                    "updatedAt": board_latest,
                    # 发布告示时预填上次的署名（PLAN 3.8.3"记住上次填的"）
                    "lastSignature": last_signature,
                },
                "notebooks": notebooks,
                "whispers": whispers,
                "context": _context_info(await plugin.context_status(None)),
            }
        )

    async def scope_detail(self) -> dict:
        scope, key, store = self._scope_from_query()
        # 到期标记按管理员打开列表这一刻算；时区由插件按 AstrBot 配置取
        now = time.time()

        def collect() -> dict:
            headers = store.headers()
            report = store.index_report()
            index_path = store.root / memstore.INDEX_FILENAME
            index_text = (
                index_path.read_text("utf-8") if index_path.is_file() else ""
            )
            flags = _file_flags(store, headers)

            def row(header: memstore.MemoryHeader) -> dict:
                item = _header_dict(header, scope)
                # 到期日只属于留言板；别的文件即使 frontmatter 有 expires 也不标
                item["expired"] = scope == SCOPE_BOARD and self.plugin.notice_expired(
                    header.expires, now
                )
                return item

            # 告示卡片要显示正文开头；别的作用域列表只显示一句话摘要
            excerpts = (
                _board_excerpts(store, headers) if scope == SCOPE_BOARD else {}
            )
            files = []
            for header in headers:
                item = row(header)
                item.update(flags.get(header.file, {}))
                if scope == SCOPE_BOARD:
                    item["excerpt"] = excerpts.get(header.file, "")
                files.append(item)
            return {
                "files": files,
                "forgotten": [row(h) for h in store.forgotten_headers()],
                # 回收站条目只在打开标签时按需拉取，这里只给数量
                "trashCount": store.trash_count(),
                "index": {
                    "exists": report.exists,
                    "content": index_text,
                    "lines": report.lines,
                    "size": report.size,
                    "truncated": report.truncated,
                    "missing": report.missing,
                    "dangling": report.dangling,
                    "maxLines": memstore.INDEX_MAX_LINES,
                    "maxBytes": memstore.INDEX_MAX_BYTES,
                },
            }

        data = await asyncio.to_thread(collect)
        meta = await asyncio.to_thread(
            self.plugin._tidy.meta, tidy.scope_id(scope, key)
        )
        data["scope"] = scope
        data["key"] = key
        data["tidy"] = self._tidy_info(meta)
        data["forgettingEnabled"] = self.plugin._forgetting_on()
        data["forgetAfterDays"] = self.plugin._forget_after_days()
        # 删除、恢复的确认框要写清能找回多久：0 表示永久保留（PLAN 3.1）
        data["retention"] = {
            "historyDays": self._config_days("history_keep_days"),
            "trashDays": self._config_days("trash_keep_days"),
            "minVersions": history.MIN_KEEP_VERSIONS,
        }
        if scope == SCOPE_NOTEBOOK:
            data["notebook"] = {"platform": key}
        elif scope == SCOPE_WHISPER:
            data["whisper"] = _record_dict(key, self.plugin._registry.get(key))
        return _ok(data)

    async def file_detail(self) -> dict:
        scope, _, store = self._scope_from_query()
        name = self._file_name(_query("file"))
        content = await store.read(name)
        if content is None:
            raise ApiError(f"文件不存在：{name}")
        doc = memstore.parse_memory(content)
        used = await asyncio.to_thread(store.usage_of, name)
        origins = await asyncio.to_thread(_origin_info, store, name, doc.origin)
        return _ok(
            {
                "file": name,
                "content": content,
                "mtime": store.mtime(name) or 0.0,
                "lastUsed": used.last_used,
                "uses": used.uses,
                "name": doc.name,
                "description": doc.description,
                # 留言板没有类型（PLAN 3.10.1）
                "type": ""
                if scope == SCOPE_BOARD
                else memstore.effective_type(name, doc.type),
                "body": doc.body,
                "created": doc.created,
                "updated": doc.updated,
                "source": doc.source,
                "signature": doc.signature,
                # 到期日只属于留言板；非留言板文件里残留的 expires 不展示
                "expires": doc.expires if scope == SCOPE_BOARD else "",
                "expired": scope == SCOPE_BOARD
                and self.plugin.notice_expired(doc.expires),
                "origin": origins,
                "hasFrontmatter": doc.has_frontmatter,
                "links": memstore.extract_links(content),
            }
        )

    async def search(self) -> dict:
        _, _, store = self._scope_from_query()
        query = _query("q").strip()[:MAX_QUERY]
        if not query:
            return _ok({"results": []})
        results = []
        for line in await store.search(query):
            file, _, excerpt = line.partition(": ")
            results.append({"file": file, "excerpt": excerpt})
        return _ok({"results": results})

    async def _whisper_stats(
        self, key: str
    ) -> tuple[context_stats.ContextStats, bool]:
        """(上下文统计, 是否正被插件持有)；持有中的以内存为准。"""
        found = self.plugin.runtime_for_key(key)
        if found is not None:
            return found[1].stats, True
        stats = await self.plugin.load_stats_for_key(key)
        return stats or context_stats.ContextStats(), False

    async def whisper_context(self) -> dict:
        """只读的上下文面板：最近一次请求的构成、用量上报与 AstrBot 摘要。"""
        key = self._scope_key(_query("key"), SCOPE_WHISPER)
        stats, live = await self._whisper_stats(key)
        record = self.plugin._registry.get(key)
        umo = record.umo if record is not None else registry.umo_from_key(key)
        # 目录名不可逆：还原出的 UMO 必须再能转回同一个目录名，否则
        # 读到的是别的对话的摘要
        if umo and memstore.safe_key(umo) != key:
            umo = ""
        summary = await self.plugin.astrbot_summary(umo) if umo else ""
        data = _context_dict(stats)
        data["live"] = live
        data["now"] = time.time()
        data["summary"] = summary
        data["hasSummary"] = bool(summary)
        data["context"] = _context_info(await self.plugin.context_status(umo or None))
        return _ok(data)

    # ------------------------------------------------------------ 记忆编辑

    async def file_save(self) -> dict:
        """保存记忆文件。

        mode=fields：按表单字段（名称取自文件名、类型、描述、正文）生成标准格式；
        mode=raw：原样保存管理员编辑的完整文本。
        oldFile 与 file 不同时视为改名：先写新文件，再把旧名的历史版本迁到
        新名下并删除旧文件（不给旧名留回收站条目）。
        baseMtime 是打开文件时的写入时间，期间文件被改过（比如模型刚写过）
        就拒绝保存，避免覆盖。
        """
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        name = self._file_name(body.get("file"))
        old_raw = _text(body.get("oldFile")).strip()
        old = self._file_name(old_raw) if old_raw else ""
        renaming = bool(old) and old != name
        # self.md 是固定文件（PLAN 3.13.4）：不能改名进来或改出去；
        # self.md 与 self-*.md 自我设定系列在表单与原文模式下类型都固定为 note
        is_self = scope == memstore.SCOPE_NOTEBOOK and self_profile.is_self_name(
            name
        )
        is_self_series = (
            scope == memstore.SCOPE_NOTEBOOK
            and self_profile.is_self_series_name(name)
        )
        if is_self and name != self_profile.SELF_FILENAME:
            raise ApiError(
                f"固定文件名是 {self_profile.SELF_FILENAME}（小写），不能写成 {name}"
            )
        old_is_self = scope == memstore.SCOPE_NOTEBOOK and bool(old) and (
            self_profile.is_self_name(old)
        )
        if renaming and is_self != old_is_self:
            raise ApiError(
                f"{self_profile.SELF_FILENAME} 是常驻开头块的固定文件，不能改名"
            )

        current_content = await store.read(old or name) if old or store.exists(name) else None
        current_doc = (
            memstore.parse_memory(current_content) if current_content else None
        )
        signature = " ".join(_text(body.get("signature")).split())
        if not signature and current_doc is not None:
            signature = current_doc.signature
        # 到期日只有留言板告示用；表单没带这个字段时沿用原值，带上空串
        # 表示清掉到期日。raw 模式以管理员给的 frontmatter 为准。
        expires = ""
        if scope == SCOPE_BOARD:
            if "expires" in body:
                raw_expires = _text(body.get("expires")).strip()
                expires, error = expiry.normalize(raw_expires)
                if error:
                    # 旧文件里已有写坏的日期时，页面日期框只能把原值带回来；
                    # 管理员只改正文也会被它卡住。原值没变就按没有到期日
                    # 保存（这次保存顺带修掉坏值），改了别的坏值仍然拒绝。
                    if current_doc is None or raw_expires != current_doc.expires:
                        raise ApiError(error)
                    expires = ""
            elif current_doc is not None:
                expires = current_doc.expires

        raw = _text(body.get("mode")).strip().lower() == "raw"
        requested_type = _text(body.get("type")).strip().lower()
        if raw:
            content = _text(body.get("content"))
            requested_type = memstore.parse_memory(content).type
            if scope == SCOPE_BOARD:
                # 留言板没有类型：管理员原文里残留的 type 行也去掉
                content = memstore.strip_frontmatter_type(content)
            if is_self_series:
                raw_type = requested_type
                if raw_type and raw_type != self_profile.SELF_TYPE:
                    label = (
                        self_profile.SELF_FILENAME if is_self else name
                    )
                    raise ApiError(
                        f"{label} 的类型固定为 "
                        f"{self_profile.SELF_TYPE}，请改回再保存"
                    )
        else:
            if scope == SCOPE_BOARD:
                # 留言板没有类型，表单里的类型值一律忽略（PLAN 3.10.1）
                mem_type = ""
            else:
                mem_type = requested_type
                if is_self_series:
                    # self.md 与 self-*.md 固定 type=note；表单里选了别的也不落盘
                    mem_type = self_profile.SELF_TYPE
                if mem_type not in memstore.MEMORY_TYPES:
                    raise ApiError(
                        "类型只能是 person、agreement、note、journal 之一"
                    )
            description = " ".join(_text(body.get("description")).split())
            if not description:
                raise ApiError("请填写描述：它会成为索引里的那一行")
            content = memstore.compose_memory(
                name[: -len(memstore.MEMORY_FILE_SUFFIX)],
                description,
                mem_type,
                _text(body.get("body")).strip("\n"),
                signature=signature,
                expires=expires,
            )
        if scope != SCOPE_BOARD:
            # 原文保存旧人物档案时，frontmatter 里的旧类型（如 user）原样
            # 保留才算没改类型；否则旧档案在原文编辑器里完全保存不了。
            problem = memstore.person_type_problem(
                name,
                memstore.parse_memory(content).type,
                previous_type=current_doc.type if current_doc is not None else None,
            )
            if problem:
                raise ApiError(problem)
        if not content.strip():
            raise ApiError("内容不能为空")
        # 管理页只允许原地编辑已有的悄悄话日记。日期文件名也能标识旧日记，
        # 允许表单补成标准 journal 类型，或让原文保留旧文件的类型声明。
        editing_whisper_journal = False
        if scope == SCOPE_WHISPER:
            old_type = current_doc.type if current_doc is not None else ""
            was_journal = current_doc is not None and journal.is_journal(
                (old or name).lower(), old_type
            )
            if was_journal or journal.is_journal(name.lower(), requested_type):
                if not was_journal or old != name:
                    raise ApiError(writer.JOURNAL_SCOPE_RECEIPT)
                if requested_type not in (journal.JOURNAL_TYPE, old_type):
                    raise ApiError("悄悄话中的已有日记只能原地编辑，不能更改类型")
                editing_whisper_journal = True
        elif scope == SCOPE_BOARD and journal.is_journal(
            name, requested_type if raw else ""
        ):
            raise ApiError(writer.JOURNAL_SCOPE_RECEIPT)
        # 留言板每条告示都必须带署名（PLAN 3.8.3）
        if scope == SCOPE_BOARD:
            if not signature:
                raise ApiError("留言板告示必须填写署名")
            signature = signature[: memstore.MAX_SIGNATURE_CHARS]
            if _text(body.get("mode")).strip().lower() == "raw":
                # 原文模式由页面直接给出 frontmatter；没有署名就补进去，
                # 补不进去（没有 metadata 块）就拒绝，避免绕过"每条告示带署名"。
                if not memstore.parse_memory(content).signature:
                    content = content.replace(
                        "metadata:\n",
                        f"metadata:\n  signature: {signature}\n",
                        1,
                    )
                if not memstore.parse_memory(content).signature:
                    raise ApiError("留言板原文缺少 metadata.signature；请切换表单模式填写署名")

        if (not old or renaming) and store.exists(name):
            raise ApiError(f"已存在同名文件 {name}，请换一个文件名")
        if old:
            if not store.exists(old):
                raise ApiError(f"文件 {old} 已不存在，可能刚被删除，请刷新")
            base = body.get("baseMtime")
            current = store.mtime(old) or 0.0
            if isinstance(base, (int, float)) and abs(current - float(base)) > 1e-3:
                raise ApiError("这个文件在你编辑期间被修改过（可能是模型刚写入），请刷新后再改")

        # 改名时新名字下还没有文件；把旧文件原文交给写入层，让 created /
        # source / origin 这些元数据跟着文件走，而不是被 compose 丢掉
        report = await store.write(
            name,
            content,
            actor=history.ACTOR_WEBUI,
            previous=current_content if renaming else None,
            expected_current=current_content if editing_whisper_journal else None,
        )
        if not report.ok:
            raise ApiError(report.message)
        message = report.message
        if renaming:
            renamed = await store.finalize_rename(
                old, name, actor=history.ACTOR_WEBUI
            )
            if not renamed.ok:
                # 新文件是这次刚写的；改名没完成就撤回，保证旧文件不动、
                # 用户刷新后还能用原来的名字重试
                rolled = await store.delete(name, actor=history.ACTOR_WEBUI)
                detail = "；已撤回刚写入的新文件" if rolled.ok else ""
                raise ApiError(renamed.message + detail)
            # 整理记录里的旧名正文副本不能留下，否则撤销整理还能把 old.md 写回来
            await asyncio.to_thread(
                self.plugin._tidy.remove_file,
                tidy.scope_id(scope, key),
                old,
            )
            message = f"{message}；{renamed.message}"
        self._changed(scope, key)
        return _ok({"file": name, "mtime": store.mtime(name) or 0.0}, message)

    async def board_publish(self) -> dict:
        """管理页发布一条留言板告示：署名必填，正文与标题由页面填写。"""
        body = await _body()
        signature = " ".join(_text(body.get("signature")).split())
        if not signature:
            raise ApiError("请填写署名：每条留言板告示都要带署名")
        if len(signature) > memstore.MAX_SIGNATURE_CHARS:
            raise ApiError(f"署名最长 {memstore.MAX_SIGNATURE_CHARS} 个字")
        description = " ".join(
            _text(body.get("description") or body.get("title")).split()
        )
        if not description:
            raise ApiError("请填写标题")
        if len(description) > MAX_BOARD_TITLE:
            raise ApiError(f"标题最长 {MAX_BOARD_TITLE} 个字")
        content = _text(body.get("body") or body.get("content")).strip()
        if not content:
            raise ApiError("正文不能为空")
        if len(content) > MAX_BOARD_BODY:
            raise ApiError(f"正文最长 {MAX_BOARD_BODY} 个字")
        expires, error = expiry.normalize(body.get("expires"))
        if error:
            raise ApiError(error)
        store = self.plugin._store.board_scope()
        name = self._board_file_name(body.get("file"), store)
        # 留言板告示没有类型（PLAN 3.10.1）
        text = memstore.compose_memory(
            name[: -len(memstore.MEMORY_FILE_SUFFIX)],
            description,
            "",
            content,
            signature=signature,
            expires=expires,
        )
        report = await store.write(name, text, actor=history.ACTOR_WEBUI)
        if not report.ok:
            raise ApiError(report.message)
        # 刚发布的告示下一轮就会整块注入，先记一次使用，整理时不会显示
        # "从未被用到"
        await asyncio.to_thread(store.note_used, [name])
        # 记住这次的署名，下次发布时预填；记不下来不影响已经发布的告示
        try:
            await asyncio.to_thread(
                self._save_prefs, {"boardSignature": signature}
            )
        except OSError as exc:
            logger.warning(LOG_PREFIX + f"记录告示署名失败：{exc}")
        # 留言板对所有会话可见：作废全部开头块快照
        self._changed(SCOPE_BOARD, None)
        return _ok({"file": name}, report.message)

    @staticmethod
    def _board_file_name(raw: Any, store: memstore.ScopeStore) -> str:
        requested = _text(raw).strip()
        if requested:
            name = requested
            if not name.endswith(memstore.MEMORY_FILE_SUFFIX):
                name += memstore.MEMORY_FILE_SUFFIX
            if not memstore.ScopeStore.is_valid_name(name):
                raise ApiError("文件名不合法：" + memstore.ScopeStore.path_rules())
            if name.lower() == memstore.INDEX_FILENAME.lower():
                raise ApiError("MEMORY.md 由插件自动维护，不能当告示文件名")
            return name
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        base = f"notice-{stamp}"
        name = f"{base}.md"
        if not store.exists(name):
            return name
        for index in range(2, 100):
            name = f"{base}-{index}.md"
            if not store.exists(name):
                return name
        raise ApiError("同时发布的告示太多，请稍后再试")

    async def file_delete(self) -> dict:
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        name = self._file_name(body.get("file"))
        report = await store.delete(name, actor=history.ACTOR_WEBUI)
        if not report.ok:
            raise ApiError(report.message)
        self._changed(scope, key)
        return _ok({"file": name}, report.message)

    # ------------------------------------------------------------ 遗忘

    async def forgotten_file(self) -> dict:
        _, _, store = self._scope_from_query()
        name = self._file_name(_query("file"))
        content = await store.read_forgotten(name)
        if content is None:
            raise ApiError(f"没有已遗忘的 {name}")
        used = await asyncio.to_thread(store.usage_of, name)
        return _ok(
            {
                "file": name,
                "content": content,
                "lastUsed": used.last_used,
                "uses": used.uses,
                "forgottenAt": used.forgotten_at,
            }
        )

    async def file_forget(self) -> dict:
        """管理员手动把一个在册文件移入已遗忘。"""
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        name = self._file_name(body.get("file"))
        report = await store.forget(name, actor=history.ACTOR_WEBUI)
        if not report.ok:
            raise ApiError(report.message)
        self._changed(scope, key)
        return _ok({"file": name}, report.message)

    async def forgotten_restore(self) -> dict:
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        name = self._file_name(body.get("file"))
        report = await store.restore(name, actor=history.ACTOR_WEBUI)
        if not report.ok:
            raise ApiError(report.message)
        self._changed(scope, key)
        return _ok({"file": name}, report.message)

    async def forgotten_delete(self) -> dict:
        body = await _body()
        _, _, store = self._scope_from_body(body)
        name = self._file_name(body.get("file"))
        report = await store.delete_forgotten(name, actor=history.ACTOR_WEBUI)
        if not report.ok:
            raise ApiError(report.message)
        return _ok({"file": name}, report.message)

    # ------------------------------------------------------------ 历史与回收站

    async def history_versions(self) -> dict:
        """某个文件的全部历史版本，新的在前。"""
        _, _, store = self._scope_from_query()
        name = self._file_name(_query("file"))
        versions = await asyncio.to_thread(store.history_versions, name)
        return _ok(
            {
                "file": name,
                "versions": [_history_dict(item) for item in versions],
            }
        )

    async def history_file(self) -> dict:
        """读某一版历史的原文。"""
        _, _, store = self._scope_from_query()
        name = self._file_name(_query("file"))
        version = _text(_query("version")).strip()
        if not version:
            raise ApiError("缺少历史版本")
        content = await asyncio.to_thread(store.read_history, name, version)
        if content is None:
            raise ApiError(f"没有这个历史版本：{version}")
        return _ok({"file": name, "version": version, "content": content})

    async def history_restore(self) -> dict:
        """恢复某一版历史：当前在册文件会先存进历史再覆盖。"""
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        name = self._file_name(body.get("file"))
        version = _text(body.get("version")).strip()
        if not version:
            raise ApiError("缺少历史版本")
        report = await store.restore_history(
            name, version, actor=history.ACTOR_WEBUI
        )
        if not report.ok:
            raise ApiError(report.message)
        self._changed(scope, key)
        return _ok({"file": name, "version": version}, report.message)

    async def trash_entries(self) -> dict:
        """回收站条目，新的在前。"""
        _, _, store = self._scope_from_query()
        entries = await asyncio.to_thread(store.trash_entries)
        return _ok({"entries": [_trash_dict(item) for item in entries]})

    async def trash_file(self) -> dict:
        """读回收站条目的原文。"""
        _, _, store = self._scope_from_query()
        entry_name = _text(_query("entry")).strip()
        if not entry_name:
            raise ApiError("缺少回收站条目")

        def read():
            info = next(
                (item for item in store.trash_entries() if item.entry == entry_name),
                None,
            )
            return info, store.read_trash(entry_name)

        info, content = await asyncio.to_thread(read)
        if info is None or content is None:
            raise ApiError("回收站里没有这个条目")
        data = _trash_dict(info)
        data["content"] = content
        return _ok(data)

    async def trash_restore(self) -> dict:
        """从回收站恢复一条：同名在册文件先存进历史再覆盖。"""
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        entry_name = _text(body.get("entry")).strip()
        if not entry_name:
            raise ApiError("缺少回收站条目")
        report = await store.restore_trash(entry_name, actor=history.ACTOR_WEBUI)
        if not report.ok:
            raise ApiError(report.message)
        self._changed(scope, key)
        return _ok({"entry": entry_name}, report.message)

    async def trash_delete(self) -> dict:
        """彻底删除一条回收站条目。"""
        body = await _body()
        _, _, store = self._scope_from_body(body)
        entry_name = _text(body.get("entry")).strip()
        if not entry_name:
            raise ApiError("缺少回收站条目")
        report = await store.delete_trash(entry_name, actor=history.ACTOR_WEBUI)
        if not report.ok:
            raise ApiError(report.message)
        return _ok({"entry": entry_name}, report.message)

    async def file_purge(self) -> dict:
        """彻底删除在册/已遗忘文件及其全部历史、回收站条目（要求遗忘时用）。"""
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        name = self._file_name(body.get("file"))
        sid = tidy.scope_id(scope, key)
        book = self.plugin._tidy
        # 与 tidy_start / 应用方案共用同一把作用域锁：只检查"没在整理"再
        # 删除是 check-then-act，检查之后才创建的整理任务仍会把刚删掉的
        # 正文写进方案。锁一直被这个请求拿着，直到删除和清理都完成。
        if not book.claim(sid):
            raise ApiError("这个作用域正在整理中，请先取消或等待整理结束")
        try:
            current = await asyncio.to_thread(book.task, sid)
            if current is not None and current.get("state") == tidy.TASK_RUNNING:
                # 正在跑的整理还会把这份正文写进方案；先取消或等它结束，
                # 否则"彻底删除"之后方案里仍留着正文
                raise ApiError("这个作用域正在整理中，请先取消或等待整理结束")
            report = await store.delete_file_completely(
                name, actor=history.ACTOR_WEBUI
            )
            if not report.ok:
                # 正文可能只残留在 tidy/*.runs.json 的 before 里（整理合并后
                # 回收站又按保留期清掉了）。这时 memstore 报"没有找到"，但
                # 撤销整理仍能把内容写回；把整理记录清掉后按成功处理。
                if report.message == f"没有找到 {name}":
                    removed = await asyncio.to_thread(
                        book.remove_file, sid, name, drop_plan=True
                    )
                    if removed:
                        self._changed(scope, key)
                        return _ok(
                            {"file": name},
                            f"已清除 {name} 在整理记录里的残留内容",
                        )
                raise ApiError(report.message)
            # 整理记录里也留着改动前原文；彻底删除要一并清掉，否则撤销整理
            # 或再应用方案会把刚删掉的正文写回来。方案里的写入正文可能是
            # 这个文件被合并进别的文件后的内容，所以整份方案一起作废。
            await asyncio.to_thread(book.remove_file, sid, name, drop_plan=True)
            self._changed(scope, key)
            return _ok({"file": name}, report.message)
        finally:
            book.release(sid)

    async def index_rebuild(self) -> dict:
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        count = await store.rebuild_index()
        self._changed(scope, key)
        return _ok({"count": count}, f"索引已按 {count} 个记忆文件重建")

    # ------------------------------------------------------------ 会话管理

    def _whisper_identity(self, key: str) -> tuple[str, str, str]:
        """悄悄话目录对应的 (机器人平台 ID, 会话类型, 对方 ID)。

        登记簿有时用平台与目标；没有登记记录（升级前的旧目录）按目录名的
        固定格式还原，并用当前平台 ID 核对哈希（平台名里的非 ASCII 字符在
        目录名里被替换过）。还原不出来的返回空平台，调用方按不可授权处理。
        """
        record = self.plugin._registry.get(key)
        platform, kind, target = registry.resolve_private_key(
            key, self.plugin.platform_ids()
        )
        if record is not None:
            platform = record.platform or platform
            if record.kind != registry.KIND_OTHER:
                kind = record.kind
            target = record.target or target
        return platform, kind, target

    async def whisper_grant(self) -> dict:
        """打开或关闭一段私聊的悄悄话（PLAN 3.13.3）。

        state=on 打开；state=off 关闭——还有悄悄话内容就保留为只读，
        没有内容就记为无。群聊的悄悄话没有授权状态，拒绝这个接口。
        """
        body = await _body()
        key = self._scope_key(body.get("key"), SCOPE_WHISPER)
        action = _text(body.get("state")).strip().lower()
        if action not in ("on", "off"):
            raise ApiError("state 只能是 on 或 off")
        platform, kind, target = self._whisper_identity(key)
        if kind != registry.KIND_PRIVATE or not platform or not target:
            raise ApiError("只有私聊可以设置悄悄话授权；群聊的悄悄话不受限制")
        if target == shared_context.TARGET:
            raise ApiError("共享私聊的悄悄话不按人授权")
        grants = self.plugin._whisper_grants
        if action == "on":
            state = whisper_state.STATE_ON
            message = "已打开这段私聊的悄悄话"
        else:
            def has_content() -> bool:
                store = self.plugin._store.whisper_scope_by_key(key)
                return bool(
                    store is not None
                    and (store.list_files() or store.forgotten_files())
                )

            has_files = await asyncio.to_thread(has_content)
            state = (
                whisper_state.STATE_READONLY
                if has_files
                else whisper_state.STATE_NONE
            )
            message = (
                "已关闭写入；已有悄悄话保留为只读"
                if has_files
                else "已关闭；这段私聊没有悄悄话"
            )
        await asyncio.to_thread(grants.set_state, platform, target, state)
        # 状态改了，开头块下一轮必须刷新；只作废这段会话的快照
        self.plugin.invalidate_scope(SCOPE_WHISPER, key)
        return _ok(
            {"key": key, "state": state, "label": whisper_state.STATE_LABELS[state]},
            message,
        )

    async def whisper_remark(self) -> dict:
        body = await _body()
        key = self._scope_key(body.get("key"), SCOPE_WHISPER)
        remark = _text(body.get("remark")).strip()[:MAX_REMARK]
        record = await asyncio.to_thread(self.plugin._registry.set_remark, key, remark)
        return _ok(_record_dict(key, record), "备注已保存")

    async def whisper_purge(self) -> dict:
        """清除一段对话的悄悄话。

        target=memories（默认）：只删这个会话的悄悄话目录；
        target=all：连同上下文统计、登记记录一并删除。
        """
        body = await _body()
        key = self._scope_key(body.get("key"), SCOPE_WHISPER)
        plugin = self.plugin
        store = plugin._store.whisper_scope_by_key(key)
        removed = (
            await store.purge(actor=history.ACTOR_WEBUI)
            if store is not None
            else 0
        )
        plugin.invalidate_scope(SCOPE_WHISPER, key)
        # 记忆都没了，整理记录也跟着作废
        await asyncio.to_thread(
            plugin._tidy.remove, tidy.scope_id(SCOPE_WHISPER, key)
        )
        if _text(body.get("target")).strip().lower() != "all":
            return _ok({"removed": removed}, f"已删除 {removed} 个记忆文件")

        found = plugin.runtime_for_key(key)
        if found is not None:
            plugin._sessions.pop(found[0], None)

        def wipe() -> None:
            path = plugin.stats_path_for_key(key)
            if path.is_file():
                path.unlink()
            plugin._registry.remove(key)

        await asyncio.to_thread(wipe)
        return _ok(
            {"removed": removed},
            "已删除这段对话的悄悄话与上下文统计；会话再次发言时会重新登记",
        )

    # ------------------------------------------------------------ 记忆整理

    def _require_tidy_model(self) -> dict:
        """整理请求必须有可用的选定模型（PLAN 3.12.1）。"""
        state = self.plugin.tidy_model_state()
        selected = state.get("selected")
        if not selected:
            raise ApiError("请先在管理页上方选择一个整理模型")
        if not selected.get("available"):
            raise ApiError("选择的整理模型已不可用，请重新选择")
        return {
            "providerId": selected["providerId"],
            "model": selected.get("model", ""),
        }

    async def tidy_models(self) -> dict:
        """列出 AstrBot 里启用的对话模型，以及当前选择是否可用。"""
        state = await asyncio.to_thread(self.plugin.tidy_model_state)
        return _ok(state)

    async def tidy_model_select(self) -> dict:
        """记住管理员选定的整理模型（tidy/model.json）。"""
        body = await _body()
        provider_id = _text(body.get("providerId")).strip()
        if not provider_id:
            raise ApiError("请选择一个整理模型")
        state = await asyncio.to_thread(self.plugin.tidy_model_state)
        match = next(
            (
                item
                for item in state.get("models", [])
                if item["providerId"] == provider_id
            ),
            None,
        )
        if match is None:
            raise ApiError("这个整理模型不可用，请重新选择")
        await asyncio.to_thread(
            self.plugin._tidy.save_model,
            match["providerId"],
            match.get("model", ""),
        )
        state = await asyncio.to_thread(self.plugin.tidy_model_state)
        return _ok(state, f"整理模型已改为 {provider_id}（{match.get('model', '')}）")

    async def tidy_timeout(self) -> dict:
        """保存整理调用的超时（PLAN 3.12 补充）：默认自适应、不限时或固定秒数。"""
        body = await _body()
        raw = body.get("timeout")
        if isinstance(raw, dict) and str(raw.get("mode") or "") == tidy.TIMEOUT_MODE_CUSTOM:
            try:
                seconds = int(raw.get("seconds"))
            except (TypeError, ValueError):
                seconds = 0
            if not tidy.TIMEOUT_CUSTOM_MIN <= seconds <= tidy.TIMEOUT_CUSTOM_MAX:
                raise ApiError(
                    f"自定义超时要在 {tidy.TIMEOUT_CUSTOM_MIN}–"
                    f"{tidy.TIMEOUT_CUSTOM_MAX} 秒之间"
                )
        state = await asyncio.to_thread(self.plugin.set_tidy_timeout, raw)
        setting = state.get("timeout") or {}
        mode = setting.get("mode")
        if mode == "none":
            note = "整理超时已改为不限时"
        elif mode in ("fixed", "custom"):
            note = f"整理超时已改为 {int(setting.get('seconds', 0))} 秒"
        else:
            note = "整理超时已改为默认（按内容量自动推算）"
        return _ok(state, note)

    async def tidy_start(self) -> dict:
        """开始一份后台整理任务，立刻返回任务 ID（PLAN 3.12.4）。"""
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        model = self._require_tidy_model()
        book = self.plugin._tidy
        sid = tidy.scope_id(scope, key)
        current = await asyncio.to_thread(book.task, sid)
        if current is not None and current.get("state") == tidy.TASK_RUNNING:
            raise ApiError("这个作用域正在整理中，请等待结果")
        files = await asyncio.to_thread(store.list_files)
        if not files:
            raise ApiError("这里还没有记忆，无需整理")
        # 与旧版一致：同一处同一时间只允许一个任务（claim 在任务结束时释放）
        if not book.claim(sid):
            raise ApiError("这个作用域正在整理中，请等待结果")
        try:
            task = tidy.new_task(model)
            task["queued"] = self.tidy_runner.active_count() >= tidy.MAX_ACTIVE_TASKS
            if task["queued"]:
                task["message"] = "排队中，等待前面的整理任务完成"
            await asyncio.to_thread(book.create_task, sid, task)
            label = self._scope_label(scope, key)

            async def work() -> None:
                try:
                    await tidy.run_task(
                        book,
                        sid,
                        store,
                        label,
                        lambda prompt: self.plugin.call_tidy_model(prompt, model),
                        task_id=task["id"],
                    )
                finally:
                    book.release(sid)

            started = self.tidy_runner.schedule(
                sid, work, on_drop=lambda: book.release(sid)
            )
            if not started:

                def change(state: dict) -> None:
                    state["queued"] = True
                    state["message"] = "排队中，等待前面的整理任务完成"

                await asyncio.to_thread(book.update_task, sid, change)
        except BaseException:
            book.release(sid)
            raise
        latest = await asyncio.to_thread(book.task, sid)
        return _ok(
            {
                "taskId": task["id"],
                "task": tidy.public_task(latest),
            }
        )

    async def tidy_task(self) -> dict:
        """一处整理的当前/最近一次任务状态。"""
        scope, key, _ = self._scope_from_query()
        task = await asyncio.to_thread(
            self.plugin._tidy.task, tidy.scope_id(scope, key)
        )
        return _ok({"task": tidy.public_task(task)})

    async def tidy_tasks(self) -> dict:
        """全部作用域的任务状态：管理页打开时一次读回（PLAN 3.12.4）。"""
        tasks = []
        for task in await asyncio.to_thread(self.plugin._tidy.all_tasks):
            scope, key = tidy.parse_scope_id(str(task.get("sid") or ""))
            if not scope:
                continue
            item = tidy.public_task(task)
            if item is None:
                continue
            item.update(scope=scope, key=key)
            tasks.append(item)
        return _ok({"tasks": tasks})

    async def tidy_cancel(self) -> dict:
        """取消正在跑的整理；已经完成的批次保留在方案里。"""
        body = await _body()
        scope, key, _ = self._scope_from_body(body)
        sid = tidy.scope_id(scope, key)
        current = await asyncio.to_thread(self.plugin._tidy.task, sid)
        if current is None:
            raise ApiError("没有找到整理任务")
        task = await asyncio.to_thread(
            self.plugin._tidy.cancel_task, sid, current.get("id")
        )
        if task is None:
            raise ApiError("没有找到整理任务")
        if task.get("state") != tidy.TASK_CANCELLED:
            raise ApiError("没有正在进行的整理任务")
        # 立刻释放这一处：排队中的任务不会再执行，正在跑的任务靠任务 ID
        # 防止旧实例覆盖新任务；界面文案承诺"取消后可以重新整理"。
        self.tidy_runner.drop(sid)
        self.plugin._tidy.release(sid)
        return _ok({"task": tidy.public_task(task)}, "已取消")

    async def consolidate_apply(self) -> dict:
        """应用整理方案（管理页手动整理，使用管理员选定的模型生成）。"""
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        raw_ops = body.get("operations")
        # 日记只写在小本本，整理也不新建/改写日记（PLAN 3.13.5）：
        # 页面回传的方案里出现日记时先摘掉，再按普通规则校验与报告。
        raw_ops, journal_files = consolidate.without_journals(raw_ops)
        existing = set(await asyncio.to_thread(store.list_files))
        # 到期日只属于留言板；整理其他作用域时忽略方案里的 expires
        ops = consolidate.operations_from_payload(
            raw_ops,
            existing,
            allow_expires=scope == SCOPE_BOARD,
            board=scope == SCOPE_BOARD,
        )
        requested = consolidate.requested_files(raw_ops)
        if not ops and not requested and not journal_files:
            raise ApiError("没有可应用的操作")
        # 有写入没通过校验时，同方案的删除必须一起放弃：合并目标没落盘，
        # 再删源文件就会丢内容（与 core/tidy.propose 同一口径）。
        missing_writes = consolidate.missing_write_files(raw_ops, ops)
        blocked_deletes: set[str] = set()
        if missing_writes:
            blocked_deletes = {op.file for op in ops if op.op == "delete"}
            ops = [op for op in ops if op.op != "delete"]
        book = self.plugin._tidy
        sid = tidy.scope_id(scope, key)
        current = await asyncio.to_thread(book.task, sid)
        if current is not None and current.get("state") == tidy.TASK_RUNNING:
            raise ApiError("这个作用域正在整理中，请等待结果")
        if not book.claim(sid):
            raise ApiError("这个作用域正在整理中，请稍后再试")
        try:
            # 没通过重新校验的条目（比如复盘后文件已不在）也要让管理员看到
            skipped = [
                {
                    "op": "",
                    "file": file,
                    "ok": False,
                    "message": (
                        "有写入未通过校验，为避免删掉未合并的内容，已跳过删除"
                        if file in blocked_deletes
                        else "写入未通过校验，已跳过"
                        if file in missing_writes
                        else "未通过校验，已跳过"
                    ),
                }
                for file in sorted(requested - {op.file for op in ops})
            ]
            skipped.extend(
                {
                    "op": "",
                    "file": file,
                    "ok": False,
                    "message": (
                        "日记只写在小本本，整理不会新建或改写日记，已跳过"
                    ),
                }
                for file in sorted(set(journal_files))
            )
            results = await tidy.apply(
                store,
                ops,
                actor=history.ACTOR_TIDY,
            )
            now = time.time()
            run = tidy.make_run(tidy.TRIGGER_MANUAL, results, now)
            done = sum(1 for item in results if item["ok"])

            def record() -> None:
                if run is not None:
                    book.add_run(sid, run)

                def change(meta: tidy.TidyMeta) -> None:
                    meta.last_run = now
                    meta.outcome = tidy.OUTCOME_APPLIED
                    meta.message = f"应用了 {done} 项修改"

                book.update_meta(sid, change)

            await asyncio.to_thread(record)
            # 方案应用以后清掉（PLAN 3.12.4）；一项都没应用时也清掉，
            # 因为那些条目已经被校验为过期，留着只会重复失败
            await asyncio.to_thread(book.clear_task, sid)
        finally:
            book.release(sid)
        self._changed(scope, key)
        results = skipped + tidy.public_results(results)
        return _ok(
            {"results": results, "runId": run["id"] if run else ""},
            f"已应用 {done} / {len(results)} 项操作",
        )

    async def tidy_runs(self) -> dict:
        scope, key, _ = self._scope_from_query()
        book = self.plugin._tidy
        sid = tidy.scope_id(scope, key)
        runs, meta = await asyncio.to_thread(lambda: (book.runs(sid), book.meta(sid)))
        return _ok(
            {
                "runs": [tidy.public_run(run) for run in runs],
                "tidy": self._tidy_info(meta),
            }
        )

    async def tidy_undo(self) -> dict:
        body = await _body()
        scope, key, store = self._scope_from_body(body)
        run_id = _text(body.get("id")).strip()
        book = self.plugin._tidy
        sid = tidy.scope_id(scope, key)
        runs = await asyncio.to_thread(book.runs, sid)
        run = next((r for r in runs if r.get("id") == run_id), None)
        if run is None:
            raise ApiError("这条整理记录已不存在")
        if run.get("undoneAt"):
            raise ApiError("这次整理已经撤销过了")
        if not book.claim(sid):
            raise ApiError("这个作用域正在整理中，请稍后再试")
        try:
            results = await tidy.undo(store, run, actor=history.ACTOR_TIDY)
            await asyncio.to_thread(book.mark_undone, sid, run_id, time.time())
        finally:
            book.release(sid)
        self._changed(scope, key)
        done = sum(1 for item in results if item["ok"])
        return _ok({"results": results}, f"已撤销 {done} / {len(results)} 项")

    # ------------------------------------------------------------ 迁移与备份

    def _ref(self, raw: Any) -> transfer.ScopeRef:
        if not isinstance(raw, dict):
            raise ApiError("缺少作用域")
        return transfer.make_ref(raw.get("scope"), raw.get("key"))

    def _changed_ref(self, ref: transfer.ScopeRef) -> None:
        self._changed(ref.scope, ref.key or None)

    async def migrate_info(self) -> dict:
        """迁移时可选的平台 ID：已有小本本、悄悄话与当前启用的机器人。"""
        records = self.plugin._registry.all()
        counts: dict[str, int] = {}

        def collect() -> list[str]:
            for key in sorted(set(self.plugin._store.whisper_keys()) | set(records)):
                record = records.get(key)
                platform = (
                    record.platform if record is not None and record.platform
                    else registry.guess_from_key(key)[0]
                )
                if platform:
                    counts[platform] = counts.get(platform, 0) + 1
            return list(self.plugin._store.notebook_keys())

        notebooks = await asyncio.to_thread(collect)
        return _ok(
            {
                "platforms": [
                    {"platform": p, "sessions": n, "notebook": p in notebooks}
                    for p, n in sorted(counts.items())
                ]
                + [
                    {"platform": p, "sessions": 0, "notebook": True}
                    for p in notebooks
                    if p not in counts
                ],
                "adapters": self.plugin.platform_ids(),
            }
        )

    async def export_prepare(self) -> dict:
        """生成一份备份暂存起来，返回下载用的令牌和内容概要。"""
        body = await _body()
        raw_scopes = body.get("scopes")
        refs = None
        if isinstance(raw_scopes, list):
            refs = []
            for raw in raw_scopes:
                ref = self._ref(raw)
                if ref not in refs:
                    refs.append(ref)
        bundle = await self.transfer.export(
            refs, include_forgotten=bool(body.get("includeForgotten", True))
        )
        if not bundle["scopes"]:
            raise ApiError("选中的地方都还没有记忆，没有可导出的内容")
        token = self._stage(bundle)
        files = sum(len(item["files"]) for item in bundle["scopes"])
        stamp = time.strftime("%Y%m%d-%H%M", time.localtime(bundle["exportedAt"]))
        return _ok(
            {
                "token": token,
                "scopeCount": len(bundle["scopes"]),
                "fileCount": files,
                "filename": f"memory-backup-{stamp}.json",
            }
        )

    async def export_file(self) -> dict:
        """下载生成好的备份：直接返回备份内容本身。"""
        bundle = self._staged_payload(_query("token"))
        if not isinstance(bundle, dict) or bundle.get("format") != transfer.BUNDLE_FORMAT:
            raise ApiError("内容已过期，请重新生成备份")
        return bundle

    async def import_preview(self) -> dict:
        """读入备份并预演：每处有多少条会新增、覆盖、保留。

        首次传 bundle（备份内容），之后改冲突策略时只传 token。
        """
        body = await _body()
        if body.get("token"):
            token = _text(body.get("token")).strip()
            scopes = self._staged_payload(token)
        else:
            scopes = transfer.parse_bundle(body.get("bundle"))
            token = self._stage(scopes)
        if not isinstance(scopes, list):
            raise ApiError("内容已过期，请重新选择备份文件")
        if not scopes:
            raise ApiError("备份里没有记忆")
        policy = transfer.check_policy(body.get("policy"))
        summary = self.transfer.bundle_summary(scopes)
        reports = await self.transfer.import_bundle(scopes, policy, dry_run=True)
        for item, report in zip(summary, reports):
            item["counts"] = report["counts"]
            item["issues"] = report["issues"]
        return _ok({"token": token, "scopes": summary, "warnings": []})

    async def import_apply(self) -> dict:
        body = await _body()
        scopes = self._staged_payload(body.get("token"))
        if not isinstance(scopes, list):
            raise ApiError("内容已过期，请重新选择备份文件")
        policy = transfer.check_policy(body.get("policy"))
        wanted = body.get("selection")
        if isinstance(wanted, list):
            ids = {self._ref(raw).id for raw in wanted}
            scopes = [item for item in scopes if item.ref.id in ids]
        if not scopes:
            raise ApiError("没有选中要导入的地方")
        reports = await self.transfer.import_bundle(scopes, policy)
        for item in scopes:
            self._changed_ref(item.ref)
        # 导入是管理员把备份原样放回；不拦只读/无的悄悄话（否则数据丢了就
        # 恢复不回来），但「无」的定义是没有悄悄话层，刚写进内容后不能继续
        # 留在「无」，按已有悄悄话的老规矩记为只读。
        for item, report in zip(scopes, reports):
            if item.ref.scope != SCOPE_WHISPER:
                continue
            counts = report.get("counts") or {}
            if not (counts.get("added") or counts.get("replaced")):
                continue
            platform, kind, target = self._whisper_identity(item.ref.key)
            if kind != registry.KIND_PRIVATE or not platform or not target:
                continue
            grants = self.plugin._whisper_grants
            if grants.state(platform, target) == whisper_state.STATE_NONE:
                await asyncio.to_thread(
                    grants.set_state,
                    platform,
                    target,
                    whisper_state.STATE_READONLY,
                )
                self.plugin.invalidate_scope(SCOPE_WHISPER, item.ref.key)
        written = sum(
            r["counts"]["added"] + r["counts"]["replaced"] for r in reports
        )
        message = f"导入完成：{len(reports)} 处，写入 {written} 条记忆"
        return _ok({"reports": reports}, message)

    async def migrate_scope(self) -> dict:
        """把一处的记忆复制或移动到另一处；目标会话可以用完整的会话标识新建。"""
        body = await _body()
        src = self._ref(body.get("from"))
        target = body.get("to") if isinstance(body.get("to"), dict) else {}
        dst_umo = _text(target.get("umo")).strip()
        if dst_umo:
            if target.get("scope") not in (None, "", SCOPE_WHISPER):
                raise ApiError("会话标识只能用于悄悄话")
            if dst_umo.count(":") < 2:
                raise ApiError("会话标识的格式是 平台ID:消息类型:会话ID")
            dst = transfer.ScopeRef(SCOPE_WHISPER, memstore.safe_key(dst_umo))
        elif target.get("scope") == SCOPE_NOTEBOOK and target.get("platform"):
            platform = transfer.check_platform(target.get("platform"))
            dst = transfer.ScopeRef(SCOPE_NOTEBOOK, memstore.safe_key(platform))
        else:
            dst = self._ref(target)
        raw_files = body.get("files")
        files = (
            [_text(name).strip() for name in raw_files]
            if isinstance(raw_files, list)
            else None
        )
        dry_run = bool(body.get("dryRun"))
        mode = _text(body.get("mode") or transfer.MODE_COPY).strip().lower()
        if dst.scope == SCOPE_WHISPER:
            # 「移动到悄悄话」只能移到状态为「开」的对象（PLAN 3.13.3）；
            # 复制与移动、预览与执行都按同一口径拦，别让批量迁移绕过单文件移动的检查
            self._require_open_whisper(dst.key)
        report = await self.transfer.transfer(
            src,
            dst,
            dst_umo=dst_umo,
            files=files,
            include_forgotten=bool(body.get("includeForgotten", True)),
            mode=mode,
            policy=transfer.check_policy(body.get("policy")),
            dry_run=dry_run,
        )
        if dry_run:
            return _ok(report)
        self._changed_ref(dst)
        if report.get("moved"):
            # 搬走之后原处不再存在于原位置
            self._changed_ref(src)
        counts = report["counts"]
        message = f"已写入 {counts['added'] + counts['replaced']} 条"
        if report.get("moved"):
            message += f"，已从原处移走 {report['moved']} 条"
        return _ok(report, message)

    def _move_target(self, raw: Any) -> transfer.ScopeRef:
        """移动单个文件的目标；小本本可以只给平台 ID（还没有目录也能搬进去）。"""
        if (
            isinstance(raw, dict)
            and raw.get("scope") == SCOPE_NOTEBOOK
            and raw.get("platform")
        ):
            platform = transfer.check_platform(raw.get("platform"))
            return transfer.ScopeRef(SCOPE_NOTEBOOK, memstore.safe_key(platform))
        return self._ref(raw)

    def _require_open_whisper(self, key: str) -> None:
        """搬到悄悄话的目标必须是状态为「开」的私聊（PLAN 3.13.3）。

        群聊的悄悄话没有授权状态，行为与以前一样放行；还原不出私聊/群聊
        身份的目录（OtherMessage、旧目录格式不对）不能当成群聊放行，一律
        拒绝——否则构造一个任意 key 就能绕过授权写进悄悄话。
        """
        platform, kind, target = self._whisper_identity(key)
        if kind == registry.KIND_GROUP:
            return
        if kind != registry.KIND_PRIVATE or not platform or not target:
            raise ApiError("看不出这个会话是不是私聊，不能把记忆移入悄悄话")
        if target == shared_context.TARGET:
            return
        state = self.plugin._whisper_grants.state(platform, target)
        if state != whisper_state.STATE_ON:
            raise ApiError(
                "目标私聊的悄悄话不是「开」状态，不能移入；"
                "请先在「管理 → 悄悄话授权」里打开"
            )

    async def migrate_file(self) -> dict:
        """文件详情里的移动（PLAN 3.12.2）：悄悄话与小本本之间搬一个文件。

        先按原样把文件写进目标（created / updated / source 与写入时间不变），
        再把来源文件移进回收站。目标里同名时由页面先问过用户：keep 保留两份
        （新名字加序号，报告里的 renamed 给出对应关系）、overwrite 用搬来的
        覆盖（在册的旧版进历史，已遗忘的同名副本进回收站）、create 表示页面
        预览时目标里还没有同名文件，真正写入时若刚出现同名文件就拒绝，不能
        替用户直接覆盖。dryRun 只预览，不写盘；报告的 forgotten 说明目标里
        是否只有已遗忘的同名副本。
        """
        body = await _body()
        src = self._ref(body.get("from"))
        dst = self._move_target(body.get("to"))
        if src.scope == SCOPE_BOARD or dst.scope == SCOPE_BOARD:
            raise ApiError("留言板不参与移动")
        if src.scope == dst.scope:
            raise ApiError("移动只在小本本和悄悄话之间进行")
        if dst.scope == SCOPE_WHISPER:
            # 前后端都要拦：页面只列出「开」的私聊，这里再检查一次
            self._require_open_whisper(dst.key)
        name = self._file_name(body.get("file"))
        conflict = _text(body.get("conflict")).strip().lower()
        if conflict not in MOVE_CONFLICTS:
            raise ApiError("目标里有同名文件时，要选择保留两份或覆盖")
        src_store = self.transfer.scope_store(src)
        dst_store = self.transfer.scope_store(dst)
        if not await asyncio.to_thread(src_store.exists, name):
            raise ApiError(f"来源里没有 {name}")
        has_conflict = await asyncio.to_thread(dst_store.exists, name)
        has_forgotten = await asyncio.to_thread(dst_store.has_forgotten, name)
        dry_run = bool(body.get("dryRun"))
        if conflict == MOVE_CREATE and not dry_run and (has_conflict or has_forgotten):
            # 预览之后目标里才出现同名文件：用户没有做过冲突选择，不能覆盖
            raise ApiError(f"目标里刚出现同名文件 {name}，请重新确认")
        report = await self.transfer.transfer(
            src,
            dst,
            files=[name],
            include_forgotten=False,
            mode=transfer.MODE_MOVE,
            # create 用 skip：即使同名文件恰好在上面的检查和写入之间出现，
            # 也保留目标里的那份，不覆盖
            policy=(
                memstore.CONFLICT_SKIP
                if conflict == MOVE_CREATE
                else memstore.CONFLICT_OVERWRITE
            ),
            dry_run=dry_run,
            keep_both=conflict == MOVE_KEEP_BOTH,
        )
        report["conflict"] = has_conflict or has_forgotten
        report["forgotten"] = has_forgotten and not has_conflict
        if dry_run:
            return _ok(report)
        self._changed_ref(dst)
        self._changed_ref(src)
        counts = report["counts"]
        changed = counts["added"] + counts["replaced"]
        if report.get("moved") or changed + counts["same"]:
            # 搬走/替换后的文件内容不能继续留在两侧作用域的整理记录里：
            # 之后在目标处「彻底删除（含历史）」只会清目标作用域，来源的
            # tidy/*.runs.json、*.task.json 仍留着正文，撤销整理或残留方案
            # 还能把已删除的内容写回；目标一侧旧内容被覆盖时同理。方案里
            # 的写入正文可能已把这份内容合并进别的文件，整份方案作废。
            landed = report["renamed"][0]["to"] if report.get("renamed") else name
            if report.get("moved"):
                await asyncio.to_thread(
                    self.plugin._tidy.remove_file,
                    tidy.scope_id(src.scope, src.key),
                    name,
                    drop_plan=True,
                )
            if changed + counts["same"]:
                await asyncio.to_thread(
                    self.plugin._tidy.remove_file,
                    tidy.scope_id(dst.scope, dst.key),
                    landed,
                    drop_plan=True,
                )
        if not changed + counts["same"]:
            issues = "；".join(
                item["reason"] for item in report.get("issues", []) if item.get("reason")
            )
            message = f"没有写入目标：{name} 的这份内容不能导入"
            if issues:
                message += f"（{issues}）"
        elif not report.get("moved"):
            message = f"已写入目标，但 {name} 没能移入回收站，请在原处手动删除"
        elif not changed:
            # 目标里已经是一模一样的内容：不用重写，来源照样移进回收站
            message = f"目标里已有相同内容，{name} 已移入回收站"
        elif report.get("renamed"):
            message = (
                f"已移动到目标，两处都保留：{name} → "
                f"{report['renamed'][0]['to']}"
            )
        else:
            message = f"已移动 {name}，原文件已移入回收站"
        return _ok(report, message)

    async def migrate_platform(self) -> dict:
        """平台 ID 变了之后，把旧 ID 下的小本本与悄悄话搬到新 ID 下。"""
        body = await _body()
        dry_run = bool(body.get("dryRun"))
        mode = _text(body.get("mode") or transfer.MODE_MOVE).strip().lower()
        include_notebook = bool(body.get("includeNotebook", True))
        src_platform = _text(body.get("from"))
        dst_platform = _text(body.get("to"))
        result = await self.transfer.remap_platform(
            src_platform,
            dst_platform,
            mode=mode,
            policy=transfer.check_policy(body.get("policy")),
            include_notebook=include_notebook,
            dry_run=dry_run,
        )
        if dry_run:
            return _ok(result)
        for item in result["items"]:
            for side in ("from", "to"):
                ref = transfer.ScopeRef(item[side]["scope"], item[side]["key"])
                self._changed_ref(ref)
        totals = result["totals"]
        message = (
            f"迁移完成：{len(result['items'])} 处，写入 "
            f"{totals['added'] + totals['replaced']} 条记忆"
        )
        return _ok(result, message)
