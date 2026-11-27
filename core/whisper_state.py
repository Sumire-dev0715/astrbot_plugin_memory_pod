"""悄悄话的按人授权（PLAN 3.13.3）。

每个私聊对象有三种状态，按「机器人（平台 ID）+ 对方 ID」记在插件
数据目录的 ``state/whisper_grants.json``；QQ 私聊的对方 ID 就是 QQ 号，
其他平台取私聊会话里的对方标识，管理页、迁移与工具用的是同一个键：

- 开（on）：读写照旧；
- 只读（readonly）：写入权限已经关掉，但以前写下的悄悄话还能读、会被召回，
  开头块照旧；
- 无（none）：没有悄悄话层，也不能写。

只针对私聊：群聊的悄悄话不查这里，行为与以前一样。管理页可以逐个打开
或关闭；关闭时还有内容就记为只读，没有内容就记为无。

生产环境的默认状态是「无」。插件加载时把加载前就已有悄悄话数据的私聊
对象一次性迁移为「只读」（``migrate``），之后不再自动改动用户的选择；
加载时还原不出身份的旧目录，在第一次收到消息时由插件补记一次。
文件写入是原子替换；状态缓存在内存里，``state()`` 可以在事件循环里直接
调用。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path

STATE_ON = "on"
STATE_READONLY = "readonly"
STATE_NONE = "none"
STATES = (STATE_ON, STATE_READONLY, STATE_NONE)
STATE_LABELS = {
    STATE_ON: "开",
    STATE_READONLY: "只读",
    STATE_NONE: "无",
}

FILENAME = "whisper_grants.json"
# 文件结构的版本号；以后要改格式时按它判断
VERSION = 1
# 迁移只做一次的标记；写在文件里，重复加载不会把用户后来的选择改回只读
_MIGRATED = "migrated"


def normalize_state(raw: object) -> str:
    """把外部传来的状态归一化；不认识的写法报错，不静默当成某个状态。"""
    state = str(raw or "").strip().lower()
    if state not in STATES:
        raise ValueError(f"未知的悄悄话状态：{raw}")
    return state


class WhisperGrants:
    """``state/whisper_grants.json`` 的读写。

    文件结构::

        {"version": 1, "migrated": true,
         "bots": {"Bot-深海小鲸": {"10001": "on", "10002": "readonly"}}}

    没有登记的对象回落到 ``default``（生产为「无」；测试桩会传「开」，
    让与授权无关的旧用例继续按原样写悄悄话）。管理页关闭一段没有内容的
    私聊时会把「无」明确写进文件，免得它回落到测试桩或以后改过的默认值。
    """

    def __init__(self, path: Path, default: str = STATE_NONE):
        if default not in STATES:
            raise ValueError(f"未知的悄悄话状态：{default}")
        self.path = Path(path)
        self.default = default
        # 管理页在工作线程里写，事件循环里读；共用一把可重入锁
        self._lock = threading.RLock()
        self._data: dict | None = None
        # 构造时就把状态文件读进内存：之后 state() 在事件循环里只查内存，
        # 不会因为第一次查询而同步读盘、等管理页在工作线程里的写锁
        self._load()

    # ------------------------------------------------------------ 读写

    def _load(self) -> dict:
        with self._lock:
            if self._data is not None:
                return self._data
            payload: dict = {}
            try:
                raw = json.loads(self.path.read_text("utf-8"))
                if isinstance(raw, dict):
                    payload = raw
            except (OSError, ValueError):
                # 没有文件或文件损坏：按还没迁移处理，由 migrate 重新建一份
                payload = {}
            bots: dict[str, dict[str, str]] = {}
            raw_bots = payload.get("bots")
            if isinstance(raw_bots, dict):
                for platform, entries in raw_bots.items():
                    if not isinstance(entries, dict):
                        continue
                    kept = {
                        str(target): state
                        for target, state in entries.items()
                        if state in STATES
                    }
                    if kept:
                        bots[str(platform)] = kept
            self._data = {
                "version": VERSION,
                "migrated": bool(payload.get(_MIGRATED)),
                "bots": bots,
            }
            return self._data

    def _save(self, data: dict) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".whisper-grants-", dir=self.path.parent
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp_name, self.path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    # ------------------------------------------------------------ 查询

    def state(self, platform: str, target: str) -> str:
        """这个私聊对象的悄悄话状态；没登记时返回默认状态。"""
        platform = str(platform or "").strip()
        target = str(target or "").strip()
        if not platform or not target:
            return self.default
        data = self._load()
        return data["bots"].get(platform, {}).get(target, self.default)

    def migrated(self) -> bool:
        """一次性迁移是否已经做过。"""
        return bool(self._load()[_MIGRATED])

    def has_entry(self, platform: str, target: str) -> bool:
        """这个私聊对象有没有明确的登记（而不是回落到默认状态）。"""
        platform = str(platform or "").strip()
        target = str(target or "").strip()
        if not platform or not target:
            return False
        return target in self._load()["bots"].get(platform, {})

    # ------------------------------------------------------------ 写入

    def set_state(self, platform: str, target: str, state: str) -> bool:
        """登记一个私聊对象的状态；返回是否真的改了。

        「无」也会明确写进文件：管理页关掉一段没有内容的私聊后，它不能
        回落到默认值（生产默认是「无」，但测试桩或以后改过的默认值不一定）。
        """
        state = normalize_state(state)
        platform = str(platform or "").strip()
        target = str(target or "").strip()
        if not platform or not target:
            raise ValueError("平台 ID 与对方 QQ 号都不能为空")
        with self._lock:
            data = self._load()
            entries = data["bots"].get(platform, {})
            changed = entries.get(target) != state
            if changed:
                entries[target] = state
                data["bots"][platform] = entries
                self._save(data)
            return changed

    def migrate(self, existing: Iterable[tuple[str, str]]) -> int:
        """把已有悄悄话数据的私聊对象记为只读；只做一次。

        ``existing`` 是 (平台 ID, 对方 QQ) 的集合，由插件加载时按登记簿与
        悄悄话目录算出来。文件里已经标了迁移完成就不再改动任何状态——
        用户后来在管理页打开的对象也不会被重复加载改回只读。返回新登记的
        数量；重复调用返回 0。

        没有任何对象要登记时不写盘：空数据目录首次加载不应该凭空创建
        state/whisper_grants.json；下次加载会再检查一遍，真出现了旧悄悄话
        再建文件并记成只读。已经明确登记过的对象不会因为跳过写盘而丢状态。
        """
        with self._lock:
            data = self._load()
            if data[_MIGRATED]:
                return 0
            added = 0
            for platform, target in existing:
                platform = str(platform or "").strip()
                target = str(target or "").strip()
                if not platform or not target:
                    continue
                entries = data["bots"].setdefault(platform, {})
                if target not in entries:
                    entries[target] = STATE_READONLY
                    added += 1
            if added == 0:
                return 0
            data[_MIGRATED] = True
            self._save(data)
            return added
