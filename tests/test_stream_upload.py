"""离线验证 OneBot 音频分块暂存，不调用真正的聊天发送接口。"""

from base64 import b64decode
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict
from unittest.mock import AsyncMock

import asyncio
import pytest
import re

from maibot_music_test_target import stream_upload
from maibot_music_test_target.music_models import MusicPlaybackError
from maibot_music_test_target.stream_upload import stage_audio_file

_MIB = 1024 * 1024


class Upload:
    def __init__(self, *, windows: bool = False) -> None:
        self.windows = windows
        self.received = bytearray()
        self.count = 0
        self.calls = 0
        self.finished = False
        self.reset = False
        self.stream = ""
        self.filename = ""
        self.total = 0
        self.digest = ""

    async def call(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self.calls += 1
        if not self.stream:
            self.stream = params["stream_id"]
            self.total = params["total_chunks"]
            self.filename = params["filename"]
            self.digest = params["expected_sha256"]
            assert re.fullmatch("[0-9a-f]{32}", self.stream)
            assert params["file_retention"] == 300000
        assert params["stream_id"] == self.stream
        if params.get("reset"):
            self.reset = True
            return {"status": "failed", "retcode": 100, "wording": "Stream reset completed"}
        data = {"stream_id": self.stream, "total_chunks": self.total}
        if params.get("is_complete"):
            self.finished = True
            name = self.filename if self.windows else self.stream + "__" + self.filename
            data.update(
                status="file_complete", file_size=len(self.received), sha256=sha256(self.received).hexdigest(),
                file_path=("C:\\temp\\" if self.windows else "/temp/") + name,
            )
            if not self.windows:
                data["file_name"] = self.filename
        else:
            assert params["chunk_index"] == self.count
            block = b64decode(params["chunk_data"], validate=True)
            assert len(block) == min(_MIB, params["file_size"] - len(self.received))
            self.received.extend(block)
            self.count += 1
            data["status"] = "chunk_received"
        data["received_chunks"] = self.count
        return {"status": "ok", "retcode": 0, "data": data}


@pytest.mark.asyncio
@pytest.mark.parametrize(("windows", "suffix", "extra"), [(False, ".mp3", 17), (True, ".m4a", 0)])
async def test_stage_audio_file_in_order(tmp_path: Path, windows: bool, suffix: str, extra: int) -> None:
    path = tmp_path / ("private-title" + suffix)
    body = bytes(range(256)) * 8192 + b"x" * extra
    path.write_bytes(body)
    upload = Upload(windows=windows)
    result = await stage_audio_file(upload.call, path, len(body))
    assert result.endswith(upload.filename) and upload.filename == f"music-{upload.stream}{suffix}"
    assert upload.received == body and upload.digest == sha256(body).hexdigest()
    assert upload.count == 2 + bool(extra) and upload.calls == upload.count + 1
    assert upload.finished and not upload.reset


@pytest.mark.asyncio
@pytest.mark.parametrize(("on_finish", "change"), [
    (False, {"stream_id": "wrong"}), (False, {"received_chunks": True}), (False, {"total_chunks": 2}),
    (False, {"status": "file_created"}), (True, {"file_size": 0}), (True, {"sha256": "bad"}),
    (True, {"received_chunks": 0}), (True, {"file_path": "/temp/not-the-upload.mp3"}),
    (True, {"file_path": "https://other.invalid/@name"}), (True, {"file_path": "/../@name"}),
    (True, {"file_path": r"\temp\@name"}), (True, {"file_path": r"\\host\temp\@name"}),
    (True, {"file_name": "wrong.mp3"}), (True, {"status": "chunk_received"}),
])
async def test_unconfirmed_stage_is_reset(
    tmp_path: Path, on_finish: bool, change: Dict[str, Any],
) -> None:
    path = tmp_path / "track.mp3"
    path.write_bytes(b"abc")
    upload = Upload()

    async def corrupt(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        response = await upload.call(*args, **kwargs)
        if upload.finished == on_finish and not upload.reset:
            response["data"].update(change)
            if "file_path" in change:
                response["data"]["file_path"] = change["file_path"].replace("@name", upload.filename)
        return response

    with pytest.raises(MusicPlaybackError):
        await stage_audio_file(corrupt, path, 3)
    assert upload.reset and upload.finished == on_finish


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancel", "exception", "failed", "invalid", "timeout", "changed"])
async def test_aborted_upload_cleans_up_without_logging_content(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    path = tmp_path / "private-path.mp3"
    path.write_bytes(b"a" * (_MIB + 1))
    upload = Upload()
    sending = asyncio.Event()
    monkeypatch.setattr(stream_upload, "_RESET_TIMEOUT", 0.05)

    async def interrupt(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        response = await upload.call(*args, **kwargs)
        if upload.reset:
            if failure == "timeout":
                await asyncio.Event().wait()
            raise ValueError("private-reset-response")
        if failure == "changed":
            with path.open("r+b") as handle:
                handle.seek(_MIB)
                handle.write(b"b")
            return response
        if failure == "cancel":
            sending.set()
            await asyncio.Event().wait()
        if failure == "failed":
            return {**response, "status": "failed", "retcode": 100, "wording": "private-response"}
        if failure == "invalid":
            return {"status": "ok", "retcode": False, "data": response["data"]}
        raise RuntimeError("private-request")

    async with asyncio.timeout(3):
        task = asyncio.create_task(stage_audio_file(interrupt, path, _MIB + 1))
        if failure == "cancel":
            await sending.wait()
            task.cancel()
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else MusicPlaybackError) as error:
            await task
    assert not upload.finished and upload.reset
    assert "private-" not in str(error.value) + caplog.text


@pytest.mark.asyncio
async def test_file_changed_before_upload_does_not_open_a_stream(tmp_path: Path) -> None:
    path = tmp_path / "private-path.mp3"
    path.write_bytes(b"abc")
    call = AsyncMock()
    with pytest.raises(MusicPlaybackError):
        await stage_audio_file(call, path, 4)
    call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["onebot", "exception", "sdk"])
async def test_reset_confirmation_is_not_reported_as_an_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, reply: str,
) -> None:
    path = tmp_path / "track.m4a"
    path.write_bytes(b"abc")
    upload = Upload()

    async def reject(params: Dict[str, Any]) -> Dict[str, Any]:
        response = await upload.call(params)
        if not upload.reset:
            return {"status": "failed", "retcode": 100, "wording": "private-response"}
        if reply == "exception":
            raise RuntimeError("action failed: Stream reset completed")
        if reply == "sdk":
            return {"success": False, "error": "action failed: Stream reset completed"}
        return response

    with pytest.raises(MusicPlaybackError, match="拒绝"):
        await stage_audio_file(reject, path, 3)
    assert upload.reset and upload.calls == 2
    assert not caplog.records
