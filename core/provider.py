"""模型提供商调用与 AstrBot 配置读取。

管理页整理与上下文面板都跟随 AstrBot 的模型提供商：

- 列出启用的对话模型，保存在管理页选定的整理模型；
- 用选定提供商做一次整理调用，带超时、重试与脱敏后的尝试记录；
- 按 AstrBot 的顺序取上下文窗口（提供商配置 → 内置模型表 → 兜底值）、
  轮数上限与「用户识别」开关；
- 记录 provider 上报的输入 token 与缓存命中。

AstrBot 的公开接口与配置结构随版本变化，这里所有读取都按"取不到就不
当这一项存在"处理，不让面板或对话因此失败。函数第一个参数是插件实例，
用它拿 AstrBot 上下文、整理记录与运行时统计。
"""

from __future__ import annotations

import asyncio
import inspect
from typing import TYPE_CHECKING

from astrbot.api import logger

from . import LOG_PREFIX, expiry, tidy, tokens

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

    from ..main import MemoryPodPlugin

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
        min(
            max(size / TIDY_TIMEOUT_CHARS_PER_SECOND, TIDY_TIMEOUT_MIN),
            TIDY_TIMEOUT_MAX,
        )
    )


def tidy_model_options(plugin: "MemoryPodPlugin") -> list[dict]:
    """AstrBot「模型提供商」里所有启用的对话模型（PLAN 3.12.1）。

    首选用 AstrBot 已经加载的聊天提供商实例（`provider_manager.provider_insts`，
    只有启用的才会加载；AstrBot 4.29.4 `core/provider/manager.py` 第
    712-830 行）。实例不可用时退回读提供商配置里启用的对话模型。
    """
    try:
        manager = getattr(plugin.context, "provider_manager", None)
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


def tidy_model_state(plugin: "MemoryPodPlugin") -> dict:
    """管理页下拉框要的数据：可用模型列表与当前选择是否仍然可用。"""
    options = plugin.tidy_model_options()
    selected = plugin._tidy.selected_model()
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
        "timeout": plugin._tidy.timeout_setting(),
        "timeoutChoices": list(tidy.TIMEOUT_FIXED_CHOICES),
        "timeoutCustomRange": [tidy.TIMEOUT_CUSTOM_MIN, tidy.TIMEOUT_CUSTOM_MAX],
    }


def set_tidy_timeout(plugin: "MemoryPodPlugin", raw: object) -> dict:
    """保存管理页选的整理超时；返回值与 tidy_model_state 同形。"""
    plugin._tidy.save_timeout(raw)
    return plugin.tidy_model_state()


async def maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def completion_text(resp) -> str:
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    try:
        return str(getattr(resp, "completion_text", "") or "")
    except Exception:  # noqa: BLE001
        return ""


async def generate_with_provider(
    plugin: "MemoryPodPlugin", provider_id: str, prompt: str
):
    """按提供商 ID 调用指定模型。

    AstrBot 4.29.4 的公开入口是 `Context.llm_generate(chat_provider_id=...)`
    （`astrbot/core/star/context.py` 第 193-235 行），它内部用
    `ProviderManager.get_provider_by_id`（`core/provider/manager.py` 第
    240-242 行）找到实例后调用 `text_chat`。旧版本没有 llm_generate 时
    退回 `Context.get_provider_by_id`（`star/context.py` 第 456 行）。
    """
    generate = getattr(plugin.context, "llm_generate", None)
    if callable(generate):
        return await generate(chat_provider_id=provider_id, prompt=prompt)
    getter = getattr(plugin.context, "get_provider_by_id", None)
    provider = None
    if callable(getter):
        provider = await maybe_await(getter(provider_id))
    if provider is None:
        try:
            manager = getattr(plugin.context, "provider_manager", None)
        except Exception:  # noqa: BLE001 - 上下文实现异常时按没有提供商处理
            manager = None
        getter = getattr(manager, "get_provider_by_id", None)
        if callable(getter):
            provider = await maybe_await(getter(provider_id))
    if provider is None:
        raise LookupError(f"provider {provider_id} not found")
    return await provider.text_chat(prompt=prompt)


async def call_tidy_model(
    plugin: "MemoryPodPlugin",
    prompt: str,
    model: dict | None = None,
    *,
    resolve_timeout=resolve_tidy_timeout,
) -> tuple[str | None, list[str]]:
    """用管理员选定的整理模型做一次整理（PLAN 3.12.1，不再用默认模型）。"""
    selected = model or plugin._tidy.selected_model()
    attempts_log: list[str] = []
    if not selected or not selected.get("providerId"):
        return None, ["没有选择整理模型"]
    provider_id = str(selected.get("providerId"))
    label = provider_id
    if selected.get("model"):
        label += f"（{selected['model']}）"
    if not any(
        item["providerId"] == provider_id for item in plugin.tidy_model_options()
    ):
        return None, [f"选择的整理模型 {provider_id} 已不可用"]
    base_timeout = resolve_timeout(prompt, plugin._tidy.timeout_setting())
    for attempt in range(1, CONSOLIDATE_RETRIES + 1):
        timeout = base_timeout
        if timeout is not None and attempt > 1:
            timeout = min(timeout * TIDY_TIMEOUT_RETRY_FACTOR, TIDY_TIMEOUT_RETRY_MAX)
        wait_note = "不限时" if timeout is None else f"{timeout:g}s"
        try:
            call = plugin._generate_with_provider(provider_id, prompt)
            if timeout is None:
                resp = await call
            else:
                resp = await asyncio.wait_for(call, timeout=timeout)
            text = completion_text(resp)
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


async def current_provider(
    plugin: "MemoryPodPlugin", umo: str | None, *, event=None, req=None
):
    """按 4.30 主会话的选择顺序取提供商，包括显式选模和图片路由。"""
    try:
        selected = event.get_extra("selected_provider") if event else None
        if isinstance(selected, str) and selected:
            model = plugin.context.get_provider_by_id(selected)
        else:
            locale = event.get_extra("locale") if event else None
            kwargs = {"locale": locale} if isinstance(locale, str) else {}
            model = await plugin.context.get_using_provider_async(umo=umo, **kwargs)
        if model is not None and getattr(req, "image_urls", None):
            from astrbot.core.astr_agent_runtime.main_agent import providers

            config = dict_at(plugin._astrbot_config(umo), "agent", "config", "model")
            fallbacks = providers.resolve_fallback_providers(
                model, plugin.context, config.get("fallback_provider_ids", [])
            )
            model = providers.select_image_provider(model, req, fallbacks)
        return model
    except Exception as exc:
        logger.debug(LOG_PREFIX + f"无法确定会话提供商：{type(exc).__name__}")
        return None


def expiry_timezone(plugin: "MemoryPodPlugin"):
    """AstrBot 配置的时区；没有配置或名字无效时返回 None（用本机时区）。

    AstrBot 4.29.4 把时区放在全局配置的 ``timezone``（默认
    ``Asia/Shanghai``，见 astrbot/core/config/default.py 第 319 行），
    自己用 ``context.get_config().get("timezone")`` 读取
    （astrbot/core/astr_main_agent.py 第 1083 行）。这里走同一个入口，
    不改插件自己的配置。
    """
    return expiry.timezone(plugin._astrbot_config().get("timezone"))


def dict_at(conf: object, *keys: str) -> dict:
    """沿键路径取嵌套字典；中间不是字典时返回空字典。"""
    node = conf
    for key in keys:
        if not isinstance(node, dict):
            return {}
        node = node.get(key)
    return node if isinstance(node, dict) else {}


def astrbot_context_config(plugin: "MemoryPodPlugin", umo: str | None = None) -> dict:
    """仅读取 AstrBot 4.30 当前会话的上下文配置。"""
    return dict_at(plugin._astrbot_config(umo), "agent", "config", "compression")


def astrbot_turn_limit(plugin: "MemoryPodPlugin", umo: str | None = None) -> int:
    """AstrBot 的上下文轮数上限；-1 表示未设置。"""
    try:
        return int(astrbot_context_config(plugin, umo).get("max_turns", -1))
    except (TypeError, ValueError):
        return -1


def user_identification_on(plugin: "MemoryPodPlugin", umo: str | None = None) -> bool:
    """AstrBot 的「用户识别」开关：开启时它自己也会在提示词前带用户 ID。"""
    settings = dict_at(plugin._astrbot_config(umo), "provider_settings")
    return bool(settings.get("identifier", False))


async def resolve_window_for(
    plugin: "MemoryPodPlugin", umo: str | None
) -> tuple[int, str]:
    """按 AstrBot 的顺序取上下文窗口：提供商配置 → 内置模型表 → 兜底值。

    不加任何特殊处理；取不到返回 (0, 空串)。窗口用于上下文面板、写记忆
    提醒，以及可选的当前会话模型压缩；默认情况下截断与压缩仍由 AstrBot
    自己决定。
    """
    candidate = await current_provider(plugin, umo)
    return plugin._astrbot_window(candidate, umo)


def astrbot_window(
    plugin: "MemoryPodPlugin", provider, umo: str | None
) -> tuple[int, str]:
    """按 AstrBot 的顺序取窗口；取不到返回 (0, 原因或空串)。"""
    # 1. 提供商配置里的窗口（AstrBot 在请求发出前已填好）
    config = getattr(provider, "provider_config", None)
    if isinstance(config, dict):
        try:
            value = int(config.get("max_context_tokens", 0) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value, "跟随 AstrBot 的提供商配置"
    # 2. AstrBot 自带的模型表
    model = provider_model_name(provider)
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
            astrbot_context_config(plugin, umo).get("fallback_max_tokens", 0)
            or 0
        )
    except (TypeError, ValueError):
        value = 0
    if value > 0:
        return value, "跟随 AstrBot 的上下文窗口兜底值"
    return 0, ""


async def context_status(plugin: "MemoryPodPlugin", umo: str | None = None) -> dict:
    """管理页首页与 /mb_status 共用的上下文状态（只读）。"""
    window, note = await plugin._resolve_window_for(umo)
    return {
        "window": window,
        "windowNote": note,
        "turnLimit": plugin._astrbot_turn_limit(umo),
        "userIdentifier": user_identification_on(plugin, umo),
    }


def provider_model_name(provider) -> str:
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


async def record_usage(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent", resp
) -> None:
    """provider 返回真实用量时记下来，供 /mb_status 与上下文面板展示。"""
    try:
        if plugin._is_handoff_review(event):
            return
        umo = str(getattr(event, "unified_msg_origin", ""))
        rt = plugin._sessions.get(umo)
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
            await plugin._save_stats(umo)
    except Exception:  # noqa: BLE001
        logger.debug(LOG_PREFIX + "记录用量失败", exc_info=True)
