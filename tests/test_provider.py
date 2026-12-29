"""只读取 AstrBot 4.30 的上下文配置。"""

from __future__ import annotations

from support import make_plugin, pkg_compression, pkg_provider


def _plugin(tmp_path, config):
    plugin = make_plugin(tmp_path)
    plugin.context.get_config = lambda umo=None: config
    return plugin


def test_context_config_ignores_legacy_path(tmp_path):
    """存在旧版遗留配置时仍应使用当前会话的 agent 配置。"""
    plugin = _plugin(
        tmp_path,
        {
            "agent_runner": {
                "config": {
                    "compression": {
                        "max_turns": 5,
                        "keep_recent_ratio": 0.2,
                        "fallback_max_tokens": 16000,
                    }
                }
            },
            "agent": {
                "config": {
                    "compression": {
                        "max_turns": 9,
                        "keep_recent_ratio": 0.3,
                        "fallback_max_tokens": 32000,
                    }
                }
            },
        },
    )

    section = pkg_provider.astrbot_context_config(plugin)
    assert section["max_turns"] == 9
    assert plugin._astrbot_turn_limit() == 9
    assert pkg_compression.keep_recent_ratio(plugin) == 0.3
    assert plugin._astrbot_window(None, None) == (
        32000,
        "跟随 AstrBot 的上下文窗口兜底值",
    )


def test_context_config_reads_430_agent_path(tmp_path):
    """只有 4.30.3 的 agent.config.compression 时，轮数、窗口与保留比例都能读。"""
    plugin = _plugin(
        tmp_path,
        {
            "agent": {
                "config": {
                    "compression": {
                        "max_turns": 7,
                        "keep_recent_ratio": 0.25,
                        "fallback_max_tokens": 32000,
                    }
                }
            }
        },
    )

    assert pkg_provider.astrbot_context_config(plugin)["max_turns"] == 7
    assert plugin._astrbot_turn_limit() == 7
    assert pkg_compression.keep_recent_ratio(plugin) == 0.25
    assert plugin._astrbot_window(None, None) == (
        32000,
        "跟随 AstrBot 的上下文窗口兜底值",
    )


def test_context_config_is_empty_when_neither_path_exists(tmp_path):
    plugin = _plugin(tmp_path, {"provider_settings": {}})

    assert pkg_provider.astrbot_context_config(plugin) == {}
    assert plugin._astrbot_turn_limit() == -1
    assert pkg_compression.keep_recent_ratio(plugin) == (
        pkg_compression.DEFAULT_KEEP_RECENT_RATIO
    )
    assert plugin._astrbot_window(None, None) == (0, "")
