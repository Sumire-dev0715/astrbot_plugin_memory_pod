"""小本本里的固定文件 self.md（PLAN 3.13.4）。

self.md 是她是谁：身体与外形、性格、喜好与讨厌、经历与成长，第一人称。
它常驻开头块、不靠召回；类型固定为 note，不算 user-* 人物档案，也不算
agreement，所以不受"只有本人或管理员""只有管理员能改约定"这两条限制，
她自己随时可以改写。

长度按正文（去掉 frontmatter）算：超过 SOFT_LIMIT 时写入照常成功，回执
提醒她精简；超过 HARD_LIMIT 的写入整条拒绝，不截断。管理页改同一个文件
也走同一道体积守门（ScopeStore._commit）。

这里只有名字与字数规则，不含 I/O，避免 memstore / writer / main 之间
循环依赖。
"""

from __future__ import annotations

# 固定文件名与类型；不区分大小写（大小写不敏感文件系统上只有一个文件）
SELF_FILENAME = "self.md"
SELF_SERIES_PREFIX = "self-"
SELF_FILE_SUFFIX = ".md"
SELF_TYPE = "note"
SOFT_LIMIT = 2500
HARD_LIMIT = 3000


def is_self_name(name: str) -> bool:
    """是否是小本本常驻开头块的固定文件 self.md（不区分大小写）。"""
    return str(name or "").strip().lstrip("/").lower() == SELF_FILENAME


def is_self_series_name(name: str) -> bool:
    """是否是自我设定系列（self.md 或 self-*.md，不区分大小写）。

    self.md 是常驻开头块的总纲，self-*.md 是按主题拆分出的自我设定子文件
    （如人物设定、性格、喜好、说话习惯）。它们都算她的自我设定：固定
    type=note、不受 agreement 的管理员限制、不参与遗忘。区别只在于
    self.md 常驻开头块、不可删除且受 3000 字上限约束，而 self-*.md 作为
    子文件走正常索引与召回、可由她或管理员自由增删。
    """
    cleaned = str(name or "").strip().lstrip("/").lower()
    if cleaned == SELF_FILENAME:
        return True
    if not (
        cleaned.startswith(SELF_SERIES_PREFIX)
        and cleaned.endswith(SELF_FILE_SUFFIX)
    ):
        return False
    stem = cleaned[len(SELF_SERIES_PREFIX) : -len(SELF_FILE_SUFFIX)]
    return bool(stem)


def normalize_name(name: str) -> str:
    """把 self.md 的各种写法统一成固定文件名；其他名字原样返回。"""
    return SELF_FILENAME if is_self_name(name) else str(name or "")


def hard_limit_problem(body: str) -> str:
    """正文超过 HARD_LIMIT 时的拒绝说明；没超过返回空串。"""
    size = len(body or "")
    if size <= HARD_LIMIT:
        return ""
    return (
        f"{SELF_FILENAME} 超过 {HARD_LIMIT} 字上限（当前 {size} 字），"
        "本次写入被拒绝；请精简到上限以内再重写。"
    )


def soft_limit_hint(body: str) -> str:
    """正文超过 SOFT_LIMIT 时的回执提醒；没超过返回空串。"""
    size = len(body or "")
    if size <= SOFT_LIMIT:
        return ""
    return (
        f"提醒：{SELF_FILENAME} 已经 {size} 字，超过 {SOFT_LIMIT} 字的"
        f"精简线；超过 {HARD_LIMIT} 字会被拒绝写入，建议删掉重复或不重要的内容。"
    )
