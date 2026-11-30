"""事件身份解析：原始消息兼容回退、异常字段容错与平台键取法。"""

from __future__ import annotations

import types

from core import identity, registry


class Event:
    unified_msg_origin = "Bot-A:FriendMessage:123"

    def __init__(self, message_obj=None, platform_id="Bot-A"):
        self._platform_id = platform_id
        self.message_obj = message_obj

    def get_platform_id(self):
        return self._platform_id

    def get_sender_id(self):
        return "123"

    def get_sender_name(self):
        return "小明"


class RawWithSenderAttr(dict):
    """dict 子类把 sender 挂在属性上：旧实现在键取不到时会再查属性。"""

    sender = {"nickname": "属性昵称", "card": ""}


class BrokenMessage:
    """自定义事件的字段实现成会抛异常的 property。"""

    @property
    def group_id(self):
        raise RuntimeError("boom")

    @property
    def raw_message(self):
        raise RuntimeError("boom")


def test_raw_sender_falls_back_to_dict_attribute():
    event = Event(types.SimpleNamespace(raw_message=RawWithSenderAttr()))
    info = identity.parse_event_identity(event)
    assert (info.qq_name, info.group_card) == ("属性昵称", "")
    assert info.is_group_message is False
    assert identity.sender_raw_fields(event) == ("属性昵称", "", False)


def test_raw_sender_reads_object_attribute():
    raw = types.SimpleNamespace(
        sender={"nickname": "QQ昵称", "card": "群名片"}
    )
    message = types.SimpleNamespace(group_id="900", raw_message=raw)
    event = Event(message)
    info = identity.parse_event_identity(event)
    assert info.is_group_message is True
    assert (info.qq_name, info.group_card) == ("QQ昵称", "群名片")


def test_parse_event_identity_survives_broken_message_fields():
    event = Event(BrokenMessage())
    info = identity.parse_event_identity(event)
    assert info.platform_id == "Bot-A"
    assert info.sender_id == "123"
    assert info.is_group_message is False
    assert (info.qq_name, info.group_card) == (None, None)
    assert identity.sender_raw_fields(event) == (None, None, False)


def test_parse_event_identity_survives_broken_umo():
    class BrokenUmoEvent:
        @property
        def unified_msg_origin(self):
            raise RuntimeError("boom")

        def get_sender_id(self):
            return "123"

    event = BrokenUmoEvent()
    info = identity.parse_event_identity(event)
    assert info.umo == ""
    assert info.session_type == registry.KIND_OTHER
    assert info.sender_id == "123"
    assert identity.platform_key(event) == "unknown"
    assert identity.is_chat_event(event) is False


def test_platform_key_prefers_event_platform_then_umo_prefix():
    event = Event(platform_id="Bot-B")
    event.unified_msg_origin = "Bot-A:GroupMessage:900"
    assert identity.platform_key(event) == "Bot-B"
    event._platform_id = ""
    assert identity.platform_key(event) == "Bot-A"


def test_platform_key_is_unknown_when_nothing_is_available():
    event = types.SimpleNamespace(unified_msg_origin="")
    assert identity.platform_key(event) == "unknown"
