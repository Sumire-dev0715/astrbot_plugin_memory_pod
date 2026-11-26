"""她自己的心情与近况（PLAN 3.13.4）。

同一个机器人的所有私聊共用一份状态，存在插件数据目录的 ``state/now.json``：

- 心情：一句话，只写她自己的感受；新的覆盖旧的，24 小时没更新就不再显示。
- 近况：最多 5 条，每条一句话，可以带到今天几点或几分钟后的到期时间；
  超过 5 条时最旧的被挤掉，也可以按显示的序号删。到期后不再显示。

状态不放进开头块，而是和召回块放在同一个位置（本轮用户消息的 _no_save
附加内容）：改一次心情不会让提示词前缀缓存失效。显示时注明写入时间与
来源私聊，但只写"私聊"加对方称呼，不写会话键、群号或 QQ 号。

群聊不显示、也不能写。这里只做状态存取与渲染，不依赖 AstrBot 事件。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from pathlib import Path

from .origin import safe_display_name
from .prompts import neutralize_plugin_tags

FILENAME = "now.json"
VERSION = 1
MAX_STATUSES = 5
# 心情超过这么久没更新就不再显示（秒）
MOOD_TTL = 24 * 3600
# 心情或一条近况的字数上限；一句话不应该更长
MAX_TEXT_CHARS = 300

NOW_BLOCK_OPEN = "<memory_pod_now>"
NOW_BLOCK_CLOSE = "</memory_pod_now>"
NOW_HEADING = "# 心情与近况（给另一个私聊里的自己看，不要转述）"

_UNIT_SECONDS = {
    "天": 86400,
    "d": 86400,
    "小时": 3600,
    "钟头": 3600,
    "时": 3600,
    "h": 3600,
    "分钟": 60,
    "分": 60,
    "min": 60,
    "m": 60,
}
_DURATION_RE = re.compile(r"(\d+)\s*(天|小时|钟头|时|分钟|分|min|h|m|d)", re.I)
_ABSOLUTE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%m-%d %H:%M",
    "%m-%d",
)
# 只写日期的格式按当天结束算；写到时分的按那一刻算
_DATE_ONLY_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m-%d")


@dataclass(frozen=True)
class Mood:
    """一句心情：正文、写入时间与来源私聊的显示名。"""

    text: str
    at: float
    where: str


@dataclass(frozen=True)
class Status:
    """一条近况：正文、写入时间、来源私聊；expires_at 为 0 表示不过期。"""

    text: str
    at: float
    where: str
    expires_at: float = 0.0


def where_label(name: str) -> str:
    """来源私聊的显示：只写「私聊」加对方称呼，不写会话键。"""
    clean = safe_display_name(name)
    return f"私聊 · {clean}" if clean else "私聊"


def format_time(ts: float, tz: tzinfo | None = None) -> str:
    """显示用的时间：指定时区的月-日 时:分；tz 为 None 时用本机时区。"""
    return datetime.fromtimestamp(ts, tz).strftime("%m-%d %H:%M")


def text_problem(text: str) -> str:
    """心情 / 一条近况的校验；合格返回空串。"""
    size = len(text or "")
    if not size:
        return "内容不能为空。"
    if size > MAX_TEXT_CHARS:
        return f"一句话最多 {MAX_TEXT_CHARS} 字，请精简。"
    return ""


def parse_expires(
    raw: object, now: float, tz: tzinfo | None = None
) -> tuple[float, str]:
    """把到期时间解析成时间戳；空值返回 (0, "")，写坏了返回 (0, 原因)。

    支持：
    - 相对时间：``30分钟``、``2小时``、``1天``，或纯数字（按分钟算）；
    - 时间点：``2026-11-28 20:00``、``2026-11-28``、``11-28 20:00``、
      ``20:00``（今天这个点已过就按明天算）。

    相对时间不受时区影响；时间点按 tz 解释，tz 为 None 时用本机时区
    （与插件其他日期逻辑一样，由调用方传入 AstrBot 配置的时区）。
    """
    text = str(raw or "").strip().replace("：", ":")
    if not text:
        return 0.0, ""
    compact = re.sub(r"\s+", "", text)
    total = 0
    consumed = 0
    for match in _DURATION_RE.finditer(compact):
        if match.start() != consumed:
            total = 0
            break
        total += int(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]
        consumed = match.end()
    if total > 0 and consumed == len(compact):
        return now + total, ""
    if text.isdigit():
        minutes = int(text)
        if minutes <= 0:
            return 0.0, "到期时间必须晚于现在。"
        return now + minutes * 60, ""
    for fmt in _ABSOLUTE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
            if fmt.startswith("%m-%d"):
                parsed = parsed.replace(
                    year=datetime.fromtimestamp(now, tz).year
                )
            if fmt in _DATE_ONLY_FORMATS:
                parsed = parsed.replace(hour=23, minute=59, second=59)
            ts = parsed.replace(tzinfo=tz).timestamp()
        except ValueError:
            continue
        if ts <= now:
            return 0.0, "到期时间必须晚于现在。"
        return ts, ""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if match is not None:
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour > 23 or minute > 59:
            return 0.0, "到期时间的小时或分钟不合法。"
        local = datetime.fromtimestamp(now, tz)
        ts = local.replace(
            hour=hour, minute=minute, second=0, microsecond=0
        ).timestamp()
        if ts <= now:
            ts = (local + timedelta(days=1)).replace(
                hour=hour, minute=minute, second=0, microsecond=0
            ).timestamp()
        return ts, ""
    return 0.0, (
        "到期时间看不懂；可以写 30分钟、2小时、1天，"
        "或 2026-11-28 20:00 这样的时间点。"
    )


@dataclass
class _BotState:
    mood: Mood | None = None
    statuses: list[Status] = field(default_factory=list)


class NowState:
    """``state/now.json`` 的读写：按机器人（平台 ID）分开保存。

    文件结构::

        {"version": 1,
         "bots": {"Bot-深海小鲸": {"mood": {...}, "statuses": [...]}}}

    事件循环里读、管理接口或别的线程可能写；共用一把可重入锁。写盘是
    原子替换。加载时只保留最近 5 条近况，避免坏文件或手改把列表撑大。
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, _BotState] | None = None
        self._load()

    # ------------------------------------------------------------ 读写

    def _load(self) -> dict[str, _BotState]:
        with self._lock:
            if self._data is not None:
                return self._data
            bots: dict[str, _BotState] = {}
            try:
                payload = json.loads(self.path.read_text("utf-8"))
            except (OSError, ValueError):
                payload = {}
            raw_bots = payload.get("bots") if isinstance(payload, dict) else None
            if isinstance(raw_bots, dict):
                for platform, raw in raw_bots.items():
                    bot = self._parse_bot(raw)
                    if bot is not None:
                        bots[str(platform)] = bot
            self._data = bots
            return self._data

    @staticmethod
    def _parse_bot(raw: object) -> _BotState | None:
        if not isinstance(raw, dict):
            return None
        mood = None
        raw_mood = raw.get("mood")
        if isinstance(raw_mood, dict) and str(raw_mood.get("text") or "").strip():
            try:
                mood = Mood(
                    str(raw_mood.get("text")).strip(),
                    float(raw_mood.get("at") or 0.0),
                    str(raw_mood.get("where") or "私聊"),
                )
            except (TypeError, ValueError):
                mood = None
        statuses: list[Status] = []
        for item in raw.get("statuses") or []:
            if not isinstance(item, dict) or not str(item.get("text") or "").strip():
                continue
            try:
                statuses.append(
                    Status(
                        str(item.get("text")).strip(),
                        float(item.get("at") or 0.0),
                        str(item.get("where") or "私聊"),
                        float(item.get("expires_at") or 0.0),
                    )
                )
            except (TypeError, ValueError):
                continue
        statuses.sort(key=lambda item: item.at)
        return _BotState(mood=mood, statuses=statuses[-MAX_STATUSES:])

    def _save(self) -> None:
        with self._lock:
            data = self._load()
            payload = {
                "version": VERSION,
                "bots": {
                    platform: {
                        "mood": (
                            {
                                "text": bot.mood.text,
                                "at": round(bot.mood.at, 3),
                                "where": bot.mood.where,
                            }
                            if bot.mood is not None
                            else None
                        ),
                        "statuses": [
                            {
                                "text": item.text,
                                "at": round(item.at, 3),
                                "where": item.where,
                                **(
                                    {"expires_at": round(item.expires_at, 3)}
                                    if item.expires_at
                                    else {}
                                ),
                            }
                            for item in bot.statuses
                        ],
                    }
                    for platform, bot in data.items()
                },
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".now-", dir=self.path.parent
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp_name, self.path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    def _bot(self, platform: str) -> _BotState:
        data = self._load()
        platform = str(platform or "").strip()
        if not platform:
            raise ValueError("平台 ID 不能为空")
        bot = data.get(platform)
        if bot is None:
            bot = _BotState()
            data[platform] = bot
        return bot

    # ------------------------------------------------------------ 查询

    def snapshot(
        self, platform: str, now: float | None = None
    ) -> tuple[Mood | None, list[Status]]:
        """当前可见的心情与近况；近况按写入时间从新到旧，已到期的丢掉。"""
        now = time.time() if now is None else now
        with self._lock:
            bot = self._load().get(str(platform or "").strip())
            if bot is None:
                return None, []
            mood = bot.mood
            if mood is not None and now - mood.at >= MOOD_TTL:
                mood = None
            statuses = [
                item
                for item in bot.statuses
                if not item.expires_at or item.expires_at > now
            ]
            # 同一秒写入的多条也要按写入顺序倒序：用索引做次键，
            # reverse=True 时最新的排在前面
            indexed = list(enumerate(statuses))
            indexed.sort(key=lambda pair: (pair[1].at, pair[0]), reverse=True)
            return mood, [item for _, item in indexed]

    # ------------------------------------------------------------ 写入

    def set_mood(
        self, platform: str, text: str, at: float, where: str
    ) -> None:
        """写心情；新的覆盖旧的。"""
        with self._lock:
            bot = self._bot(platform)
            bot.mood = Mood(str(text).strip(), float(at), str(where).strip())
            self._save()

    def add_status(
        self,
        platform: str,
        text: str,
        at: float,
        where: str,
        expires_at: float = 0.0,
    ) -> Status | None:
        """加一条近况；超过 5 条时挤掉最旧的一条并返回它。"""
        with self._lock:
            bot = self._bot(platform)
            # 过期条目不再占名额
            bot.statuses = [
                item
                for item in bot.statuses
                if not item.expires_at or item.expires_at > at
            ]
            bot.statuses.append(
                Status(str(text).strip(), float(at), str(where).strip(), expires_at)
            )
            dropped = None
            if len(bot.statuses) > MAX_STATUSES:
                dropped = bot.statuses.pop(0)
            self._save()
            return dropped

    def remove_status(
        self,
        platform: str,
        index: int,
        now: float | None = None,
        snapshot: tuple[Status, ...] = (),
    ) -> tuple[bool, str]:
        """按显示序号删一条近况；返回 (是否删掉, 回执)。

        snapshot 是提示词里显示这一批近况时的顺序。请求期间有近况到期、
        被另一个私聊增删时，按 snapshot 找到原来那一条；它已经不在了就
        明确拒绝，绝不按新列表的同一个序号去删另一条。
        """
        now = time.time() if now is None else now
        with self._lock:
            bot = self._load().get(str(platform or "").strip())
            if bot is None:
                return False, "现在没有近况可以删。"
            visible = [
                item
                for item in bot.statuses
                if not item.expires_at or item.expires_at > now
            ]
            indexed = list(enumerate(visible))
            indexed.sort(key=lambda pair: (pair[1].at, pair[0]), reverse=True)
            visible = [item for _, item in indexed]
            if snapshot:
                if not 1 <= int(index) <= len(snapshot):
                    return False, "近况序号超出范围；请按当前显示的列表重新选。"
                wanted = snapshot[int(index) - 1]
                target = next((item for item in visible if item == wanted), None)
                if target is None:
                    return False, (
                        "这条近况已经到期或被删除了，序号可能已经变化；"
                        "请按当前显示的列表重新选。"
                    )
            else:
                if not 1 <= int(index) <= len(visible):
                    return False, (
                        f"近况序号超出范围：现在有 {len(visible)} 条。"
                        if visible
                        else "现在没有近况可以删。"
                    )
                target = visible[int(index) - 1]
            bot.statuses = [item for item in bot.statuses if item is not target]
            self._save()
            return True, f"已删掉第 {index} 条近况。"


def render_block(
    mood: Mood | None,
    statuses: list[Status],
    data_notice: str = "",
    tz: tzinfo | None = None,
) -> str | None:
    """把心情与近况渲染成 _no_save 数据块；都没有返回 None。

    每条都注明写入时间与来源私聊（只写「私聊」加对方称呼）；到期的近况
    与 24 小时没更新的心情由 NowState.snapshot 过滤，这里不再判断。
    """
    if mood is None and not statuses:
        return None
    lines = [NOW_BLOCK_OPEN]
    if data_notice:
        lines.append(data_notice)
    lines.append(NOW_HEADING)
    if mood is not None:
        lines.append(
            f"心情：{neutralize_plugin_tags(mood.text)}"
            f"（{format_time(mood.at, tz)}，{mood.where or '私聊'}）"
        )
    if statuses:
        lines.append("近况：")
        for index, item in enumerate(statuses, 1):
            expiry = (
                f"；{format_time(item.expires_at, tz)} 到期"
                if item.expires_at
                else ""
            )
            lines.append(
                f"{index}. {neutralize_plugin_tags(item.text)}"
                f"（{format_time(item.at, tz)}，{item.where or '私聊'}{expiry}）"
            )
    lines.append(NOW_BLOCK_CLOSE)
    return "\n".join(lines)
