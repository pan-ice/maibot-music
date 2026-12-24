"""按当前 QQ 入站会话选择分块上传接口，并在投递前复核目标。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from maibot_sdk.context import PluginContext
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Tuple

import time

from .music_models import MusicPlaybackError
from .qq_routing import platform_qq_id, qq_adapter_prefix, qq_id
from .stream_upload import stage_audio_file

_RECENT_SECONDS = 300
_MAX_RECENT = 512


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

    def _matches(self, stream: Mapping[str, Any]) -> bool:
        return (
            stream.get("platform") == "qq" and stream.get("chat_type") == self.kind
            and stream.get("stream_id", self.session_id) == self.session_id
            and stream.get("is_group_session") is (self.kind == "group")
            and (self.kind == "group" or not stream.get("group_id"))
            and str(stream.get(self.target_key) or "") == self.target_id
            and qq_id(stream.get("account_id")) == self.account_id
            and (stream.get("scope") or "") == self.scope
        )

    async def verify(self, ctx: PluginContext) -> None:
        """暂存前和交给宿主投递前分别核对真实聊天流和适配器账号。"""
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
                or qq_id(info.get("user_id")) != self.account_id
            ):
                raise MusicPlaybackError("无法确认适配器当前登录的 QQ 账号与会话一致，已停止上传。")
        except MusicPlaybackError:
            raise
        except Exception as exc:
            ctx.logger.warning("核验分块上传会话失败：%s", type(exc).__name__)
            raise MusicPlaybackError("无法核验 QQ 会话，请检查适配器连接及接口权限。") from None

    async def _upload(self, ctx: PluginContext, params: Dict[str, Any]) -> Any:
        return await ctx.api.call(f"{self.adapter}.file.upload_file_stream", version="1", params=params)

    async def stage(self, ctx: PluginContext, path: Path, size: int) -> str:
        await self.verify(ctx)
        return await stage_audio_file(partial(self._upload, ctx), path, size)


def _from_message(message: Any) -> FileTarget | None:
    if not isinstance(message, Mapping) or message.get("platform") != "qq":
        return None
    session_id = message.get("session_id")
    account = qq_id(message.get("account_id"))
    scope = message.get("scope") or ""
    if not isinstance(session_id, str) or not session_id or not account or not isinstance(scope, str):
        return None
    info = message.get("message_info")
    if not isinstance(info, Mapping):
        return None
    meta = info.get("additional_config")
    if not isinstance(meta, Mapping) or meta.get("platform_io_temp_group_id"):
        return None
    adapter = qq_adapter_prefix(meta, for_upload=True)
    if adapter is None:
        return None
    kind = meta.get("napcat_message_type")
    if kind == "group" and not meta.get("platform_io_target_user_id"):
        peer = info.get("group_info")
        target = qq_id(meta.get("platform_io_target_group_id"))
        if not target or not isinstance(peer, Mapping) or qq_id(peer.get("group_id")) != target:
            return None
    elif kind == "private" and info.get("group_info") is None and not meta.get("platform_io_target_group_id"):
        # 实际 QQ 号只用于核验入站来源。会话匹配和最终发送都使用宿主的归一身份。
        peer = info.get("user_info")
        target = peer.get("user_id") if isinstance(peer, Mapping) else None
        original = qq_id(meta.get("platform_io_target_user_id"))
        if not original or not isinstance(target, str) or platform_qq_id(meta, target) != original:
            return None
    else:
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
            or str(args.get(target.target_key, target.target_id) or "") != target.target_id
            or (target.kind == "private" and args.get("group_id"))
        ):
            target = None
        with self.bind(target):
            yield
