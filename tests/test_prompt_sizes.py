"""prompt_sizes.py 的输出与 3.8.8 验收线。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

from scripts import prompt_sizes  # noqa: E402


def test_collect_sizes_has_required_fields():
    sizes = prompt_sizes.collect_sizes()
    assert set(sizes["tools"]) == {
        "memory_read",
        "memory_search",
        "memory_write",
        "memory_edit",
        "memory_delete",
        "memory_now",
        "silence",
    }
    assert sizes["guidance"] > 0
    assert sizes["tool_total"] == sum(
        item["description"] for item in sizes["tools"].values()
    )
    assert sizes["tool_schema_total"] == sum(
        sum(item.values()) for item in sizes["tools"].values()
    )
    assert sizes["chat_total"] == (
        sizes["guidance"] + sizes["tool_schema_total"]
    )
    assert sizes["chat_side_total"] == (
        sizes["chat_total"] + sizes["index_shell"] + sizes["recall_shell"]
    )
    assert sizes["index_shell"] > 0
    assert sizes["recall_shell"] > 0
    assert sizes["within_limit"] is True
    # 3.13.1：只把 chat_side_total 的验收线放宽到 2400，chat_total 仍是 2000
    assert sizes["chat_total"] <= 2000
    assert sizes["chat_side_total"] <= 2400
    assert sizes["limit"] == 2000
    assert sizes["side_limit"] == 2400
    assert "background_prompt" not in sizes
    # AstrBot 的 description 包含短描述与长描述，不能只量第一段
    assert sizes["tools"]["memory_write"]["description"] > 38
    assert sizes["tools"]["memory_edit"]["description"] > 100


def test_silence_tool_schema_has_no_parameters():
    from support import main

    schema = prompt_sizes.tool_schema(main.MemoryPodPlugin.silence)["function"]
    assert schema["name"] == "silence"
    assert schema["parameters"] == {"type": "object", "properties": {}}


def test_session_model_compression_adds_no_chat_prompt_text():
    """压缩是 on_agent_begin 的临时动作，内部指令不进入每轮提示词。"""
    from support import pkg_compression, pkg_prompts

    guidance = pkg_prompts.memory_guidance()
    assert pkg_compression.SUMMARY_INSTRUCTION not in guidance
    assert "compression_by_session_model" not in guidance


def test_search_filters_are_optional_and_described_in_tool_schema():
    from inspect import signature

    from support import main

    search = main.MemoryPodPlugin.memory_search
    props = prompt_sizes.tool_schema(search)["function"]["parameters"]["properties"]
    for field in ("file", "start_date", "end_date"):
        assert signature(search).parameters[field].default == ""
        assert props[field]["type"] == "string"
        assert "可选" in props[field]["description"]


def test_index_shell_counts_board_profile_and_journal_headings():
    sizes = prompt_sizes.collect_sizes()
    # 旧实现只量包裹与小本本/悄悄话标题（约 90 字），漏掉留言板标题、
    # 人物档案标题、“其余告示只列标题”提示；3.13.5 又加了日记文件段。
    # 2.7.1 已移除开关授权段，其他标题保持齐全。
    assert sizes["index_shell"] >= 150


def test_cli_json_output():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "prompt_sizes.py"), "--json"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["chat_total"] <= 2000
    assert payload["chat_side_total"] <= 2400
    assert payload["side_limit"] == 2400
    assert payload["within_limit"] is True
