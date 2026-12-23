"""从 MaiBot 入站消息核对 QQ 平台身份和可用的适配器接口。"""

from typing import Any, Mapping

import re


def qq_id(value: Any) -> str:
    return str(value) if re.fullmatch(r"[1-9][0-9]{0,18}", str(value)) else ""


def platform_qq_id(metadata: Mapping[str, Any], user_id: str) -> str:
    """user_id 是宿主归一后的身份。发生映射时只接受成对且匹配的原始号和归一 ID。"""
    if not user_id or user_id != user_id.strip():
        return ""
    if "identity_original_user_id" not in metadata and "identity_canonical_user_id" not in metadata:
        return qq_id(user_id)
    if metadata.get("identity_canonical_user_id") != user_id:
        return ""
    return qq_id(metadata.get("identity_original_user_id"))


def group_sender_qq_id(info: Mapping[str, Any], group_id: str, user_id: str) -> str:
    """命令参数与入站消息必须属于同一群、同一发送人。"""
    group = info.get("group_info")
    user = info.get("user_info")
    metadata = info.get("additional_config")
    if (
        not isinstance(group, Mapping) or qq_id(group.get("group_id")) != group_id
        or not isinstance(user, Mapping) or user.get("user_id") != user_id
        or not isinstance(metadata, Mapping)
        or metadata.get("napcat_message_type", "group") != "group"
        or qq_id(metadata.get("platform_io_target_group_id", group_id)) != group_id
    ):
        return ""
    return platform_qq_id(metadata, user_id)


def qq_adapter_prefix(metadata: Mapping[str, Any], *, for_upload: bool) -> str | None:
    # 兼容层可能借用其他连接的 client_type，不据此向其他适配器发起调用。
    if "source_client_type" in metadata or metadata.get("relayed_by_plugin"):
        return None
    client = metadata.get("client_type")
    if client is None:
        return "maibot-team.napcat-adapter.adapter.napcat"
    if client in ("snowluma", "napcat") or (client == "onebot_v11" and not for_upload):
        return "maibot-team.snowluma-adapter.adapter.napcat"
    return None
