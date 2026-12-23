"""通过 OneBot 分块暂存已校验的音频，完成后仅返回适配端本地路径。"""

from base64 import b64encode
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict
from uuid import uuid4

import asyncio
import logging
import re

from .audio_cache import _run_disk_io
from .music_models import MusicPlaybackError

_CHUNK_BYTES = 1024 * 1024
_RETENTION_MS = 5 * 60 * 1000
_RESET_TIMEOUT = 1
_UploadCall = Callable[[Dict[str, Any]], Awaitable[Any]]
logger = logging.getLogger("maibot-music.stream")


def _checksum(path: Path, size: int) -> str:
    if path.suffix not in {".mp3", ".m4a"} or path.is_symlink() or not path.is_file():
        raise MusicPlaybackError("待上传的临时音频不可用。")
    if size <= 0 or path.stat().st_size != size:
        raise MusicPlaybackError("临时音频大小已变化，已停止上传。")
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def _read_chunk(path: Path, offset: int, size: int, update: Callable[[bytes], None]) -> str:
    length = min(_CHUNK_BYTES, size - offset)
    if path.is_symlink() or path.stat().st_size != size:
        raise MusicPlaybackError("临时音频大小已变化，已停止上传。")
    with path.open("rb") as source:
        source.seek(offset)
        chunk = source.read(length)
    if len(chunk) != length:
        raise MusicPlaybackError("读取音频分块不完整，已停止上传。")
    update(chunk)
    return b64encode(chunk).decode("ascii")


async def _reset(call: _UploadCall, stream_id: str) -> None:
    """只清理本次未确认的上传流，OneBot 使用错误帧确认重置。"""
    try:
        async with asyncio.timeout(_RESET_TIMEOUT):
            response = await call({"stream_id": stream_id, "reset": True})
    except Exception as exc:
        if not isinstance(exc, RuntimeError) or "Stream reset completed" not in str(exc):
            logger.warning("清理音频上传流失败：%s", type(exc).__name__)
        return
    if isinstance(response, dict):
        if response.get("wording") == "Stream reset completed":
            return
        if response.get("success") is False and "Stream reset completed" in str(response.get("error")):
            return
    logger.warning("未收到音频上传流的重置确认。")


def _receipt(response: Any, stream_id: str, received: int, total: int, status: str) -> Dict[str, Any]:
    if (
        not isinstance(response, dict) or response.get("status") != "ok"
        or type(response.get("retcode")) is not int or response["retcode"] != 0
    ):
        raise MusicPlaybackError("适配器拒绝音频分块上传，请检查上传接口和权限。")
    data = response.get("data")
    if (
        not isinstance(data, dict) or data.get("stream_id") != stream_id or data.get("status") != status
        or type(data.get("received_chunks")) is not int or data["received_chunks"] != received
        or type(data.get("total_chunks")) is not int or data["total_chunks"] != total
    ):
        raise MusicPlaybackError(f"音频分块上传回执不匹配（{received}/{total}），已停止上传。")
    return data


def _uploaded_path(value: Any, stream_id: str, filename: str) -> str:
    # 适配器可能在另一台机器上。只接受其本地绝对路径，文件名必须对应本次随机暂存名。
    if isinstance(value, str) and value.isprintable():
        path = value.replace("\\", "/")
        if (
            not value.startswith("\\") and re.match(r"^(?:[A-Za-z]:)?/(?!/)", path) and ".." not in path.split("/")
            and path.rsplit("/", 1)[-1] in {filename, f"{stream_id}__{filename}"}
        ):
            return value
    raise MusicPlaybackError("适配器未返回本次上传的音频文件路径。")


async def stage_audio_file(call: _UploadCall, path: Path, size: int) -> str:
    """每块收到确认后才继续，完整性校验通过后由调用方决定投递目标。"""
    stream_id = uuid4().hex
    filename = f"music-{stream_id}{path.suffix}"
    total = (size + _CHUNK_BYTES - 1) // _CHUNK_BYTES
    reset = False
    try:
        # NapCat 仅创建上传流时读取 expected_sha256，必须在发送首块前得到整曲摘要。
        checksum = await _run_disk_io(_checksum, path, size)
        metadata = {
            "stream_id": stream_id, "filename": filename, "file_size": size, "total_chunks": total,
            "file_retention": _RETENTION_MS, "expected_sha256": checksum,
        }
        sent = sha256()
        for index in range(total):
            chunk = await _run_disk_io(_read_chunk, path, index * _CHUNK_BYTES, size, sent.update)
            if index + 1 == total and sent.hexdigest() != checksum:
                raise MusicPlaybackError("上传期间临时音频内容发生变化，已停止上传。")
            reset = True
            response = await call({**metadata, "chunk_index": index, "chunk_data": chunk})
            _receipt(response, stream_id, index + 1, total, "chunk_received")

        response = await call({"stream_id": stream_id, "is_complete": True})
        data = _receipt(response, stream_id, total, total, "file_complete")
        if (
            type(data.get("file_size")) is not int or data["file_size"] != size or data.get("sha256") != checksum
            or data.get("file_name", filename) != filename
        ):
            raise MusicPlaybackError("适配器合并后的音频文件校验失败。")
        remote_path = _uploaded_path(data.get("file_path"), stream_id, filename)
        reset = False
        return remote_path
    except MusicPlaybackError:
        raise
    except Exception as exc:
        # API 异常可能附有原始分块、请求或远端路径。
        logger.warning("音频分块上传失败：%s", type(exc).__name__)
        raise MusicPlaybackError("音频分块上传失败，请检查适配器连接与文件上传权限。") from None
    finally:
        if reset:
            await _reset(call, stream_id)
