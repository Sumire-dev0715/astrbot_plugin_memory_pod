"""日记提醒的已提醒记录（PLAN 3.13.5）。

每个机器人每天最多提醒一次写日记。提醒过的"日记日"（按日界算出的
日期）记在插件数据目录的 ``state/journal_reminder.json``，重启后不会
重复提醒：

    {"version": 1, "bots": {"Bot-深海小鲸": "2026-11-27"}}

只记日期，不记任何对话内容。写盘是原子替换；状态缓存在内存里，
``reminded()`` 可以在事件循环里直接调用。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import date
from pathlib import Path

FILENAME = "journal_reminder.json"
VERSION = 1


class JournalReminderState:
    """``state/journal_reminder.json`` 的读写：按机器人（平台 ID）分开保存。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        # 事件循环里读、写盘在工作线程里可能同时发生；共用一把可重入锁
        self._lock = threading.RLock()
        self._data: dict[str, str] | None = None
        self._load()

    # ------------------------------------------------------------ 读写

    def _load(self) -> dict[str, str]:
        with self._lock:
            if self._data is not None:
                return self._data
            bots: dict[str, str] = {}
            try:
                payload = json.loads(self.path.read_text("utf-8"))
            except (OSError, ValueError):
                payload = {}
            raw_bots = payload.get("bots") if isinstance(payload, dict) else None
            if isinstance(raw_bots, dict):
                for platform, raw in raw_bots.items():
                    text = str(raw or "").strip()
                    try:
                        date.fromisoformat(text)
                    except ValueError:
                        continue
                    bots[str(platform)] = text
            self._data = bots
            return self._data

    def _save(self, data: dict[str, str]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": VERSION, "bots": data}
            fd, tmp_name = tempfile.mkstemp(
                prefix=".journal-reminder-", dir=self.path.parent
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

    # ------------------------------------------------------------ 查询与标记

    def reminded(self, platform: str, day: date) -> bool:
        """这个机器人这一天是否已经提醒过。"""
        platform = str(platform or "").strip()
        if not platform:
            return False
        with self._lock:
            return self._load().get(platform) == day.isoformat()

    def mark(self, platform: str, day: date) -> None:
        """记下这个机器人这一天已经提醒过；同一天重复标记不重复写盘。"""
        platform = str(platform or "").strip()
        if not platform:
            raise ValueError("平台 ID 不能为空")
        with self._lock:
            data = self._load()
            value = day.isoformat()
            if data.get(platform) == value:
                return
            data[platform] = value
            self._save(data)
