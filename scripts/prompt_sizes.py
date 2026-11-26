"""聊天侧提示词体积测量（PLAN 3.8.8）。

统计模型每轮实际看到的固定文本：

- 记忆规范；
- 工具说明：工具名、AstrBot 实际发送的完整 docstring description（短描述
  与长描述），以及参数 description；
- 开头块外壳与召回块/心情近况块外壳（块首数据声明、标题与标记，不含
  具体记忆正文）。

`chat_total` = 记忆规范 + 工具完整 schema（模型实际收到的口径，验收线
2000 字）。3.8.8 把开头块里的说明也算进聊天侧，所以另给
`chat_side_total` = chat_total + 开头块外壳 + 召回块外壳；3.13.1 起
`chat_side_total` 的验收线放到 2400 字，`chat_total` 仍是 2000 字，
`within_limit` 同时检查两者，任何一个超出都会让脚本返回 1。

用法：
    python scripts/prompt_sizes.py --json
"""

from __future__ import annotations

import argparse
import inspect
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.eval import astrbot_stub  # noqa: E402

# PLAN 3.13.1：只把含开头块/召回块外壳的 chat_side_total 从 2000 放宽到
# 2400；chat_total 仍是 3.8.8 的 2000。开头块里新增的悄悄话状态段算在
# chat_side_total 里。
CHAT_LIMIT = 2000
CHAT_SIDE_LIMIT = 2400

_ARGS_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*:\s*(.*)$")
_TYPE_MAP = {"string": "string", "int": "integer", "bool": "boolean", "float": "number"}


def tool_description(doc: str) -> str:
    """AstrBot 取工具 description 的口径：Args 之前的全部正文。

    register/star_handler.py 用 docstring_parser 的 description，短描述与
    长描述按空行拼接；不是只取第一段。
    """
    text = inspect.cleandoc(doc or "")
    return text.split("Args:", 1)[0].strip()


def tool_schema(func) -> dict:
    """按 AstrBot register_llm_tool 的口径还原 OpenAI 工具声明。"""
    doc = inspect.cleandoc(func.__doc__ or "")
    properties: dict[str, dict] = {}
    in_args = False
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped == "Args:":
            in_args = True
            continue
        if not in_args:
            continue
        match = _ARGS_LINE.match(line)
        if not match:
            continue
        name, type_name, arg_desc = match.groups()
        properties[name] = {
            "type": _TYPE_MAP.get(type_name, type_name),
            "description": arg_desc.strip(),
        }
    return {
        "type": "function",
        "function": {
            "name": func.__astrbot_llm_tool__,
            "description": tool_description(doc),
            "parameters": {"type": "object", "properties": properties},
        },
    }


def _tool_docs(plugin_cls) -> dict[str, dict]:
    """工具名 -> 名称/描述/参数说明字数，口径与 AstrBot 发出去的 schema 一致。"""
    result: dict[str, dict] = {}
    for value in vars(plugin_cls).values():
        name = getattr(value, "__astrbot_llm_tool__", None)
        if not name:
            continue
        schema = tool_schema(value)["function"]
        params = sum(
            len(item.get("description") or "")
            for item in schema["parameters"]["properties"].values()
        )
        result[name] = {
            "name": len(name),
            "description": len(schema["description"]),
            "parameters": params,
        }
    return result


def _recall_shell(recall_mod, injection_mod, prompts, now_mod) -> int:
    """召回块与心情近况块的外壳。

    两者放在同一个位置（本轮用户消息的 _no_save 附加内容），聊天侧预算
    一起算；心情近况的固定标签也计入（PLAN 3.13.4）。
    """
    item = recall_mod.Recalled("notebook/placeholder.md", "", 0.0)
    view = injection_mod.MemoryView(
        ref="notebook/placeholder.md",
        mem_type="note",
        description="",
        body="",
        truncated=False,
        omitted=0,
        written=0.0,
    )
    section = recall_mod.RecallSection(item, "", False, view)
    block = recall_mod.render_recall_block(
        [section], prompts.DATA_NOTICE, now=0.0
    )
    if not block:
        return 0
    entry = injection_mod.render_view(view, now=0.0)
    recall_shell = len(block) - len(entry)
    # 心情近况的固定标签；时间、来源与正文是每轮数据，不算外壳
    now_shell = sum(
        len(part) + 1
        for part in (
            now_mod.NOW_BLOCK_OPEN,
            prompts.DATA_NOTICE,
            now_mod.NOW_HEADING,
            "心情：",
            "（，）",
            "近况：",
            "1. ",
            "（，）",
            now_mod.NOW_BLOCK_CLOSE,
        )
    )
    return recall_shell + now_shell


def _index_shell(injection_mod, prompts) -> int:
    """开头块的固定外壳：包裹、数据声明、各段标题与留言板的超限提示。

    build_opening_block 的占位留言板不经过 render_board_notices，量不到
    “# 留言板”和“其余告示只列标题…”；人物档案区也只在有档案时出现。
    私聊开头块的悄悄话状态段（PLAN 3.13.3）也常驻，取最长的一种状态算；
    self.md 的“# 我自己”标题只在私聊开头块出现（PLAN 3.13.4）；
    今天/昨天日记文件段的标题与两行前缀（PLAN 3.13.5）同样计入。
    这里把真实开头块可能出现的固定文本都算进来，取最大值。
    """
    status = max(
        (
            injection_mod.whisper_status_text(state)
            for state in injection_mod.WHISPER_STATE_TEXTS
        ),
        key=len,
    )
    block = injection_mod.build_opening_block(
        "X",
        "Y",
        "Z",
        [],
        now=0.0,
        whisper_status=status,
        self_profile="W",
        journal_files="J",
    )
    shell = len(block) - 5  # 五个占位正文
    # 留言板标题与标题后换行；超限提示与提示后换行
    shell += len(injection_mod.BOARD_HEADING) + 1
    shell += len("其余告示只列标题，需要时用 memory_read 读取：") + 1
    # 人物档案区：与前一段的空行 + 标题 + 标题后的空行
    shell += 2 + len(injection_mod.PROFILE_HEADING) + 2
    # 日记文件段：今天、昨天两行的前缀、两行之间的换行、每行最多两个
    # 作用域引用之间的顿号，以及“小本本/”“悄悄话/”两个作用域前缀
    shell += (
        len(injection_mod.JOURNAL_TODAY_PREFIX)
        + len(injection_mod.JOURNAL_YESTERDAY_PREFIX)
        + 1
        + 2 * len(injection_mod.JOURNAL_SEP)
        + 2 * (len("小本本/") + len("悄悄话/"))
    )
    return shell


def collect_sizes(
    *,
    plugin_cls=None,
    prompts=None,
    injection=None,
    recall=None,
    now=None,
) -> dict:
    """测量聊天侧提示词体积。

    不传参数时按命令行用法导入仓库里的插件；评测脚本已经有插件实例时
    直接传入，避免在场景并发运行时重新导入插件包。只传 plugin_cls 时，
    core 模块仍从当前已导入的插件包里取。
    """
    if plugin_cls is None:
        astrbot_stub.install()
        _module, plugin_cls = astrbot_stub.load_plugin(REPO_ROOT)
    if prompts is None or injection is None or recall is None or now is None:
        prefix = f"{astrbot_stub.PLUGIN_PACKAGE}.core"
        prompts = prompts or sys.modules[f"{prefix}.prompts"]
        injection = injection or sys.modules[f"{prefix}.injection"]
        recall = recall or sys.modules[f"{prefix}.recall"]
        now = now or sys.modules[f"{prefix}.now"]

    guidance = prompts.memory_guidance()
    tools = _tool_docs(plugin_cls)
    tool_total = sum(item["description"] for item in tools.values())
    tool_schema_total = sum(sum(item.values()) for item in tools.values())

    index_shell = _index_shell(injection, prompts)
    recall_shell = _recall_shell(recall, injection, prompts, now)

    chat_total = len(guidance) + tool_schema_total
    # 3.8.8 的聊天侧还包括开头块里的说明（两块外壳），单独给一个合计
    chat_side_total = chat_total + index_shell + recall_shell
    return {
        "guidance": len(guidance),
        "tools": tools,
        "tool_total": tool_total,
        "tool_schema_total": tool_schema_total,
        "index_shell": index_shell,
        "recall_shell": recall_shell,
        "chat_total": chat_total,
        "chat_side_total": chat_side_total,
        "within_limit": chat_total <= CHAT_LIMIT
        and chat_side_total <= CHAT_SIDE_LIMIT,
        "limit": CHAT_LIMIT,
        "side_limit": CHAT_SIDE_LIMIT,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="测量聊天侧提示词体积")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    sizes = collect_sizes()
    if args.json:
        print(json.dumps(sizes, ensure_ascii=False))
    else:
        print(f"记忆规范：{sizes['guidance']} 字")
        for name, item in sizes["tools"].items():
            print(
                f"工具说明 {name}：{item['description']} 字"
                f"（参数说明 {item['parameters']} 字）"
            )
        print(f"工具说明合计（description）：{sizes['tool_total']} 字")
        print(f"工具完整 schema 合计：{sizes['tool_schema_total']} 字")
        print(f"开头块外壳：{sizes['index_shell']} 字")
        print(f"召回块外壳：{sizes['recall_shell']} 字")
        print(
            f"聊天侧合计 chat_total：{sizes['chat_total']} 字"
            f"（上限 {sizes['limit']}）"
        )
        print(
            f"加上开头块与召回块外壳 chat_side_total："
            f"{sizes['chat_side_total']} 字"
            f"（上限 {sizes['side_limit']}，"
            f"{'通过' if sizes['chat_side_total'] <= sizes['side_limit'] else '超出'}）"
        )
    return 0 if sizes["within_limit"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
