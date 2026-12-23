"""按当前 QQ 入站会话选择分块上传接口，并在投递前复核目标。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from maibot_sdk.context import PluginContext
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Tuple

import re
import time

from .music_models import MusicPlaybackError
from .stream_upload import stage_audio_file
from .temporary_audio import StagedAudioFile

_SNOWLUMA = "maibot-team.snowluma-adapter.adapter.napcat"
_NAPCAT = "maibot-team.napcat-adapter.adapter.napcat"
_RECENT_SECONDS = 300
_MAX_RECENT = 512


def _qq_id(value: Any) -> str:
    return str(value) if re.fullmatch(r"[1-9][0-9]{0,18}", str(value)) else ""


@dataclass(frozen=True)
class FileTarget:
    session_id: str
    account_id: str
    scope: str
    adapter: str
    kind: str
    target_id: str

    @property
    def target_key(self) -> str:
        return "group_id" if self.kind == "group" else "user_id"

    @property
    def send_action(self) -> str:
        return f"upload_{self.kind}_file"

    def _matches(self, stream: Mapping[str, Any]) -> bool:
        return (
            stream.get("platform") == "qq" and stream.get("chat_type") == self.kind
            and stream.get("stream_id", self.session_id) == self.session_id
            and stream.get("is_group_session") is (self.kind == "group")
            and (self.kind == "group" or not stream.get("group_id"))
            and _qq_id(stream.get(self.target_key)) == self.target_id
            and _qq_id(stream.get("account_id")) == self.account_id
            and (stream.get("scope") or "") == self.scope
        )

    async def verify(self, ctx: PluginContext) -> None:
        """插件 API 绕过宿主的按会话投递，因此必须同时核对真实聊天流和适配器账号。"""
        try:
            streams = await ctx.chat.get_all_streams(platform="qq")
            matches = [
                item for item in streams if isinstance(item, Mapping) and item.get("session_id") == self.session_id
            ]
            if len(matches) != 1 or not self._matches(matches[0]):
                raise MusicPlaybackError("无法确认当前 QQ 会话与文件接收方一致，已停止上传。")
            info = await ctx.api.call(f"{self.adapter}.system.get_login_info", version="1")
            if (
                not isinstance(info, Mapping) or info.get("success") is False
                or _qq_id(info.get("user_id")) != self.account_id
            ):
                raise MusicPlaybackError("无法确认适配器当前登录的 QQ 账号与会话一致，已停止上传。")
        except MusicPlaybackError:
            raise
        except Exception as exc:
            ctx.logger.warning("核验分块上传会话失败：%s", type(exc).__name__)
            raise MusicPlaybackError("无法核验 QQ 会话，请检查适配器连接及接口权限。") from None

    async def _call(self, ctx: PluginContext, action: str, params: Dict[str, Any]) -> Any:
        return await ctx.api.call(f"{self.adapter}.file.{action}", version="1", params=params)

    async def stage(self, ctx: PluginContext, path: Path, size: int) -> str:
        await self.verify(ctx)
        return await stage_audio_file(partial(self._call, ctx, "upload_file_stream"), path, size)

    async def send(self, ctx: PluginContext, audio: StagedAudioFile) -> Dict[str, Any] | bool:
        response = await self._call(ctx, self.send_action, {
            self.target_key: self.target_id, "file": audio.remote_path, "name": audio.name, "upload_file": True,
        })
        if (
            not isinstance(response, Mapping) or response.get("status") != "ok"
            or type(response.get("retcode")) is not int or response["retcode"] != 0
        ):
            return False
        data = response.get("data")
        if not isinstance(data, Mapping) or not isinstance(data.get("file_id"), str) or not data["file_id"].strip():
            return False
        # file_id 是文件标识，不能拿来关联用户回复的聊天消息。
        message_id = data.get("message_id")
        if type(message_id) in (int, str) and str(message_id).strip() not in ("", "0"):
            return {"sent": True, "message_id": message_id}
        return True


def _from_message(message: Any) -> FileTarget | None:
    if not isinstance(message, Mapping) or message.get("platform") != "qq":
        return None
    session_id = message.get("session_id")
    account = _qq_id(message.get("account_id"))
    scope = message.get("scope") or ""
    if not isinstance(session_id, str) or not session_id or not account or not isinstance(scope, str):
        return None
    info = message.get("message_info")
    if not isinstance(info, Mapping):
        return None
    meta = info.get("additional_config")
    if not isinstance(meta, Mapping) or meta.get("relayed_by_plugin") or meta.get("platform_io_temp_group_id"):
        return None
    # 兼容模式可能借用其他适配器的 client_type，不能据此跨连接发送文件。
    if "source_client_type" in meta:
        return None
    client = meta.get("client_type")
    if client in ("snowluma", "napcat"):
        adapter = _SNOWLUMA
    elif client is None:
        adapter = _NAPCAT
    else:
        return None
    kind = meta.get("napcat_message_type")
    if kind == "group" and not meta.get("platform_io_target_user_id"):
        peer, key = info.get("group_info"), "group_id"
    elif kind == "private" and info.get("group_info") is None and not meta.get("platform_io_target_group_id"):
        peer, key = info.get("user_info"), "user_id"
    else:
        return None
    target = _qq_id(meta.get(f"platform_io_target_{key}"))
    if not target or not isinstance(peer, Mapping) or _qq_id(peer.get(key)) != target:
        return None
    return FileTarget(session_id, account, scope, adapter, kind, target)


class FileRoutes:
    """命令和自动解析只用本次路由。工具没有消息对象，仅允许复用同一会话近期的入站路由。"""

    def __init__(self) -> None:
        self._bound: ContextVar[FileTarget | None] = ContextVar("music_file_target", default=None)
        self._recent: Dict[str, Tuple[float, FileTarget]] = {}

    def clear(self) -> None:
        self._recent.clear()

    def observe(self, message: Mapping[str, Any]) -> FileTarget | None:
        target = _from_message(message)
        session_id = message.get("session_id")
        if isinstance(session_id, str):
            self._recent.pop(session_id, None)
        if target:
            if len(self._recent) >= _MAX_RECENT:
                self._recent.pop(next(iter(self._recent)))
            self._recent[target.session_id] = (time.monotonic(), target)
        return target

    def recent(self, stream_id: str) -> FileTarget | None:
        entry = self._recent.get(stream_id)
        if entry and time.monotonic() - entry[0] < _RECENT_SECONDS:
            return entry[1]
        self._recent.pop(stream_id, None)
        return None

    def current(self, stream_id: str) -> FileTarget | None:
        target = self._bound.get()
        return target if target and target.session_id == stream_id else None

    @contextmanager
    def bind(self, target: FileTarget | None) -> Iterator[None]:
        token = self._bound.set(target)
        try:
            yield
        finally:
            self._bound.reset(token)

    @contextmanager
    def command(self, args: Mapping[str, Any]) -> Iterator[None]:
        target = _from_message(args.get("message"))
        if target and (
            args.get("platform", "qq") != "qq"
            or _qq_id(args.get(target.target_key, target.target_id)) != target.target_id
            or (target.kind == "private" and args.get("group_id"))
        ):
            target = None
        with self.bind(target):
            yield
