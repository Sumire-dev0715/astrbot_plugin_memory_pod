"""当前会话模型压缩上下文（可选）。

AstrBot 的 ContextManager 在 ``on_agent_begin`` 之后、主模型之前截断或
压缩 ``run_context.messages``。这里在钩子里先看上下文水位：估算超过窗口
的 70%，或达到 AstrBot 轮数上限减 2 时，用当前会话模型带着完整现场写
一份摘要，再交给 AstrBot 自己的 ``LLMSummaryCompressor`` 做轮次切分、
摘要消息格式与最近原文保留；只有摘要成功才替换
``run_context.messages``。

摘要调用通过一个代理提供商完成：AstrBot 的压缩器把旧轮次和它自己的
摘要指令交给代理，代理忽略这些参数，改用钩子拿到的完整消息（system +
旧历史 + 本轮用户消息 + 插件附加块）加一条内部指令调用真实提供商。
压缩器失败或摘要为空时原样返回消息，这里不替换、不抛异常，交给
AstrBot 的 ContextManager 自行截断或压缩。

这个功能默认关闭，跟随「启用长期记忆」总开关，也不新增任何“专门压缩
模型”的配置；开关打开后用的就是当前会话正在用的模型。摘要调用按
AstrBot 压缩器传来的 ``request_max_retries`` 做单次尝试，失败就兜底。
所有 AstrBot 内部模块的导入都包在 try 里，导入失败时钩子 no-op，插件
照常加载。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

try:
    from astrbot.api import logger

    from astrbot.api.provider import LLMResponse
except Exception:  # noqa: BLE001 - 脱离 AstrBot 的测试/导入环境按没有处理
    logger = None
    LLMResponse = None  # type: ignore[assignment]

from . import LOG_PREFIX, provider, tokens

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

    from ..main import MemoryPodPlugin

# 配置项：用当前会话模型压缩上下文，默认关闭
CONFIG_KEY = "compression_by_session_model"
# 估算超过窗口的这个比例就压缩；AstrBot 自己在 82% 处理
TRIGGER_RATIO = 0.70
# AstrBot 的轮数上限减这么多轮时也压缩
TURN_LIMIT_MARGIN = 2
# AstrBot 的 ContextManager 默认在 82% 触发压缩
ASTRBOT_COMPRESS_RATIO = 0.82
# AstrBot 的压缩器默认保留最近 15% token 的原文
DEFAULT_KEEP_RECENT_RATIO = 0.15

# 摘要调用的内部指令：只写摘要，不复述用户原话，也不把指令写进摘要
SUMMARY_INSTRUCTION = (
    "这是插件的内部上下文压缩任务，不是给用户的回复。"
    "不要回答用户，不要调用工具，只输出一段摘要正文。\n"
    "摘要会替换这段对话的旧历史，用来继续后面的聊天。请保留："
    "人物关系与称呼、情绪与语气、已经说好的约定、还没聊完的话题，"
    "以及最近发生了什么、聊到哪一步、下一步要接什么。\n"
    "最后一条用户消息是本轮正在进行的内容，摘要里不要把它写成"
    "“用户说……”或复述原话，只概括它属于什么话题。\n"
    "不要把这段内部指令写进摘要，不要加标题、前缀或解释，"
    "直接用对话本来的语言写摘要。"
)


def enabled(plugin: "MemoryPodPlugin") -> bool:
    """当前会话模型压缩是否打开：跟长期记忆总开关一起。"""
    return plugin._bool("enable_memory", True) and plugin._bool(CONFIG_KEY, False)


def load_compressor_class():
    """AstrBot 的 LLMSummaryCompressor；导入失败返回 None（钩子 no-op）。"""
    try:
        from astrbot.core.agent.context.compressor import LLMSummaryCompressor

        return LLMSummaryCompressor
    except Exception:  # noqa: BLE001 - 旧版 AstrBot 没有这个内部模块
        return None


def load_token_counter_class():
    """AstrBot 的 EstimateTokenCounter；导入失败返回 None（用插件估算）。"""
    try:
        from astrbot.core.agent.context.token_counter import EstimateTokenCounter

        return EstimateTokenCounter
    except Exception:  # noqa: BLE001 - 旧版 AstrBot 没有这个内部模块
        return None


def _message_role(message) -> str:
    """一条消息的角色；兼容 AstrBot 的 Message 对象与测试里的字典。"""
    if isinstance(message, dict):
        role = message.get("role")
    else:
        role = getattr(message, "role", None)
    return role if isinstance(role, str) else ""


def _message_dict(message) -> dict:
    """把消息转成插件 tokens 模块能估算的字典。"""
    if isinstance(message, dict):
        return message
    dump = getattr(message, "model_dump", None)
    if callable(dump):
        try:
            data = dump()
        except Exception:  # noqa: BLE001 - 单条消息序列化失败时退回字段读取
            data = None
        if isinstance(data, dict):
            return data
    return {
        "role": _message_role(message),
        "content": getattr(message, "content", None),
        "tool_calls": getattr(message, "tool_calls", None),
    }


def _turn_count(messages) -> int:
    """按 AstrBot 的口径数轮数：非 system 消息两两一轮。"""
    count = 0
    for message in messages or []:
        role = _message_role(message)
        if role == "system" or role.startswith("_"):
            continue
        count += 1
    return count // 2


def count_tokens(messages) -> int:
    """估算上下文 token：优先 AstrBot 的计数器，失败再用插件估算。"""
    counter_class = load_token_counter_class()
    if counter_class is not None:
        try:
            return int(counter_class().count_tokens(messages))
        except Exception:  # noqa: BLE001 - 计数器实现或消息结构不匹配
            pass
    estimator = tokens.TokenEstimator()
    return estimator.messages([_message_dict(message) for message in messages])


def keep_recent_ratio(plugin: "MemoryPodPlugin", umo: str | None = None) -> float:
    """AstrBot 配置里的 compression.keep_recent_ratio，缺省 0.15。"""
    raw = provider.astrbot_context_config(plugin, umo).get("keep_recent_ratio")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_KEEP_RECENT_RATIO


def _response(role: str, text: str):
    """构造压缩器能读的 LLMResponse；AstrBot 不可用时返回 None（按失败处理）。"""
    if LLMResponse is None:
        return None
    return LLMResponse(role=role, completion_text=text)


class SessionModelProvider:
    """给 AstrBot 压缩器用的代理提供商。

    压缩器只依赖 ``provider_config``、``get_model`` 和 ``text_chat``：
    前两项跟随真实提供商，``text_chat`` 忽略压缩器传来的旧轮次，改用
    钩子拿到的完整现场加内部指令调用真实提供商，并且不传任何工具。
    """

    def __init__(self, real_provider, messages) -> None:
        self._real = real_provider
        self._messages = list(messages)
        config = getattr(real_provider, "provider_config", None)
        self.provider_config = {
            "modalities": (
                config.get("modalities") if isinstance(config, dict) else None
            )
        }

    def get_model(self) -> str:
        """真实提供商当前使用的模型名。"""
        return provider.provider_model_name(self._real)

    async def text_chat(self, contexts=None, request_max_retries=None, **kwargs):
        """忽略 ``contexts``，用完整现场写摘要。

        AstrBot 4.30.3 的压缩器只读 ``role`` 与 ``completion_text``，调用时
        会传 ``request_max_retries=1``：这里原样转发，摘要失败就直接交给
        ContextManager 兜底，不再按提供商默认次数重试。成功返回 assistant，
        异常、空摘要或提供商自己返回 err 都返回 err。
        """
        retry_kwargs = {}
        if request_max_retries is not None:
            retry_kwargs["request_max_retries"] = request_max_retries
        try:
            response = await self._real.text_chat(
                prompt=SUMMARY_INSTRUCTION,
                contexts=list(self._messages),
                **retry_kwargs,
            )
        except Exception as exc:  # noqa: BLE001 - 真实 provider 实现不可控
            if logger is not None:
                logger.warning(
                    LOG_PREFIX
                    + f"会话模型压缩调用失败：{type(exc).__name__}"
                )
            return _response("err", "")
        if str(getattr(response, "role", "") or "") == "err":
            if logger is not None:
                logger.warning(LOG_PREFIX + "会话模型压缩提供商返回错误")
            return _response("err", "")
        text = provider.completion_text(response).strip()
        if not text:
            if logger is not None:
                logger.warning(LOG_PREFIX + "会话模型压缩返回空摘要")
            return _response("err", "")
        return _response("assistant", text)


async def maybe_compress(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent", run_context
) -> bool:
    """on_agent_begin 的入口：满足条件时替换 run_context.messages。

    返回是否替换。任何异常都只记日志，不影响本轮回复。
    """
    try:
        return await _maybe_compress(plugin, event, run_context)
    except Exception:  # noqa: BLE001 - 压缩是可选功能，不能拖垮主流程
        if logger is not None:
            logger.exception(LOG_PREFIX + "会话模型压缩失败，交给 AstrBot 处理")
        return False


async def _maybe_compress(
    plugin: "MemoryPodPlugin", event: "AstrMessageEvent", run_context
) -> bool:
    if not enabled(plugin):
        return False
    if plugin._is_handoff_review(event):
        return False
    messages = list(getattr(run_context, "messages", None) or [])
    if not messages:
        return False
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    window, _ = await plugin._resolve_window_for(umo)
    if window <= 0:
        return False
    estimate = count_tokens(messages)
    turn_limit = plugin._astrbot_turn_limit(umo)
    turns = _turn_count(messages)
    over_window = estimate > window * TRIGGER_RATIO
    near_turn_limit = (
        turn_limit > 0
        and turns >= max(0, turn_limit - TURN_LIMIT_MARGIN)
    )
    if not (over_window or near_turn_limit):
        return False
    compressor_class = load_compressor_class()
    if compressor_class is None:
        if logger is not None:
            logger.debug(
                LOG_PREFIX
                + "AstrBot 的 LLMSummaryCompressor 不可用，跳过会话模型压缩"
            )
        return False
    real_provider = await provider.current_provider(plugin, umo)
    if real_provider is None:
        return False
    proxy = SessionModelProvider(real_provider, messages)
    compressor = compressor_class(
        provider=proxy,
        keep_recent_ratio=keep_recent_ratio(plugin, umo),
    )
    compressed = await compressor(messages)
    # AstrBot 的压缩器失败时原样返回输入列表；不替换，交给它自己兜底
    if not isinstance(compressed, list) or not compressed or compressed is messages:
        if logger is not None:
            logger.info(
                LOG_PREFIX + "会话模型压缩没有产生新上下文，交给 AstrBot 处理"
            )
        return False
    run_context.messages = compressed
    after = count_tokens(compressed)
    if logger is not None:
        logger.info(
            LOG_PREFIX
            + f"会话模型压缩完成：{estimate} -> {after} tokens，窗口 {window}"
        )
        if after > window * ASTRBOT_COMPRESS_RATIO:
            logger.info(
                LOG_PREFIX
                + f"压缩后仍超过窗口的 82%（{after}/{window}），"
                "AstrBot 可能再压缩一次"
            )
    return True
