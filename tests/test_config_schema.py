"""3.8 配置项：只保留仍在用的键，旧作用域与后台整理配置不再出现。"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name):
    return json.loads((ROOT / name).read_text("utf-8"))


def items():
    """配置页把各项收在「长期记忆」这个 object 分组里，为了缩进层级。"""
    schema = load("_conf_schema.json")
    assert list(schema) == ["memory"]
    group = schema["memory"]
    assert group["type"] == "object"
    assert group["description"] and group["items"]
    return group["items"]


def test_schema_has_exactly_the_remaining_configs():
    expected = {
        "enable_memory",
        "enable_silence",
        "compression_by_session_model",
        "compression_threshold_percent",
        "recall_max_files",
        "recall_full_files",
        "memory_reminder_turns",
        "journal_day_start_hour",
        "journal_reminder_hour",
        "history_keep_days",
        "trash_keep_days",
        "enable_forgetting",
        "forget_after_days",
    }
    assert set(items()) == expected


def test_new_configs_have_english_translations():
    config = load(".astrbot-plugin/i18n/en-US.json")["config"]["memory"]
    for key in items():
        assert key in config, f"{key} 缺少英文翻译"
        assert config[key]["description"]
        assert config[key]["hint"]


def test_recall_hint_has_no_model_selection():
    hint = items()["recall_max_files"]["hint"]
    assert "模型" not in hint
    assert "填 0" in hint


def test_enable_memory_hint_names_three_layers_and_current_tools():
    hint = items()["enable_memory"]["hint"]
    for name in (
        "memory_read",
        "memory_search",
        "memory_write",
        "memory_edit",
        "memory_delete",
        "memory_now",
        "silence",
    ):
        assert name in hint
    for layer in ("留言板", "小本本", "悄悄话"):
        assert layer in hint


def test_reminder_turns_config_defaults_to_10_and_can_be_disabled():
    schema = items()["memory_reminder_turns"]
    assert schema["default"] == 10
    assert schema["type"] == "int"
    assert "填 0" in schema["hint"]
    assert "截断或压缩" in schema["hint"]


def test_journal_configs_default_and_explain_day_boundary():
    schema = items()
    assert schema["journal_day_start_hour"]["default"] == 5
    assert schema["journal_day_start_hour"]["type"] == "int"
    assert "0" in schema["journal_day_start_hour"]["hint"]
    assert "日历" in schema["journal_day_start_hour"]["hint"]
    assert schema["journal_reminder_hour"]["default"] == 22
    assert schema["journal_reminder_hour"]["type"] == "int"
    assert "一天只提醒一次" in schema["journal_reminder_hour"]["hint"]
    assert "群聊不提醒" in schema["journal_reminder_hour"]["hint"]


def test_metadata_version_and_no_removed_features():
    text = (ROOT / "metadata.yaml").read_text("utf-8")
    # 只锁大版本：每次部署都会改 dev 号，写死具体版本会让部署后的测试变红
    assert re.search(r"^version: v2\.\d+\.\d+", text, re.M)
    assert "共享人物空间" not in text
    assert "memory_note" not in text
    assert "后台整理写入" not in text
    assert "三层记忆" in text


def test_i18n_page_translations_have_no_removed_scopes():
    for name in ("zh-CN.json", "en-US.json"):
        pages = load(".astrbot-plugin/i18n/" + name)["pages"]["memory"]
        for key in ("globalTitle", "peopleTitle", "peopleSharedTitle", "tidyAskTitle"):
            assert key not in pages
        for key in ("boardTitle", "notebookTitle", "whisperTitle", "publishTitle"):
            assert key in pages


def test_english_consolidate_all_hint_has_no_global_scope():
    pages = load(".astrbot-plugin/i18n/en-US.json")["pages"]["memory"]
    hint = pages["consolidateAllHint"].lower()
    assert "global" not in hint
    assert "every scope" in hint


def test_silence_is_on_by_default_and_follows_the_memory_switch():
    schema = items()["enable_silence"]
    assert schema["type"] == "bool"
    assert schema["default"] is True
    assert schema["condition"] == {"enable_memory": True}
    assert "沉默未启用" in schema["hint"]


def test_session_model_compression_is_off_by_default_and_has_no_model_setting():
    schema = items()["compression_by_session_model"]
    assert schema["type"] == "bool"
    assert schema["default"] is False
    assert schema["condition"] == {"enable_memory": True}
    assert "默认关闭" in schema["hint"]
    assert "跟随「启用长期记忆」总开关" in schema["hint"]
    assert "当前会话模型" in schema["hint"]
    assert "摘要失败或为空时不替换" in schema["hint"]
    assert schema["description"] == "由本插件进行压缩上下文"
    assert "低于 AstrBot" in schema["hint"] and "82%" in schema["hint"]


def test_compression_threshold_follows_both_switches():
    item = items()["compression_threshold_percent"]
    assert item["condition"] == {
        "enable_memory": True,
        "compression_by_session_model": True,
    }
    assert item["type"] == "int" and item["default"] == 70
    assert item["slider"] == {"min": 20, "max": 75, "step": 1}
    assert "低于 AstrBot" in item["hint"] and "82%" in item["hint"]


def test_dependent_configs_use_condition_so_the_page_can_hide_them():
    """长记忆关掉时下面的选项不可改；关掉遗忘时遗忘天数不可改。

    WebUI 的配置表单按 condition 里列的「键: 值」全部匹配才显示该项，
    所以这里锁住：除了总开关本身，每一项都依赖 enable_memory；遗忘天数
    还依赖 enable_forgetting。
    """
    schema = items()
    for key, item in schema.items():
        if key == "enable_memory":
            assert "condition" not in item
            continue
        assert item.get("condition", {}).get("enable_memory") is True, key
    assert schema["forget_after_days"]["condition"] == {
        "enable_memory": True,
        "enable_forgetting": True,
    }


def test_numeric_configs_use_sliders_with_the_documented_ranges():
    schema = items()
    for key in (
        "recall_max_files",
        "recall_full_files",
        "memory_reminder_turns",
        "journal_day_start_hour",
        "journal_reminder_hour",
        "forget_after_days",
        "history_keep_days",
        "trash_keep_days",
    ):
        item = schema[key]
        assert item["type"] == "int", key
        slider = item.get("slider") or {}
        assert set(slider) == {"min", "max", "step"}, key
        assert slider["min"] <= item["default"] <= slider["max"], key


def test_forgetting_is_on_by_default():
    """用户要求：记忆遗忘默认开启。schema 与代码里的兜底默认值要一致。"""
    assert items()["enable_forgetting"]["default"] is True


def test_reading_config_accepts_both_flat_and_grouped(tmp_path):
    """配置页改成 memory.<key> 分组后，旧配置（顶层键）仍要能读。"""
    from support import make_plugin

    grouped = make_plugin(tmp_path, memory={"enable_memory": False, "recall_max_files": 3})
    assert grouped._bool("enable_memory", True) is False
    assert grouped._int("recall_max_files", 5) == 3
    # 只有顶层写法时（旧配置、测试夹具）也能读
    flat = make_plugin(tmp_path, enable_memory=False, recall_max_files=7)
    assert flat._bool("enable_memory", True) is False
    assert flat._int("recall_max_files", 5) == 7
    # 两种都有时以分组为准：升级后旧配置里留下的扁平值不能盖掉新界面
    both = make_plugin(tmp_path, enable_memory=True, memory={"enable_memory": False})
    assert both._bool("enable_memory", True) is False
