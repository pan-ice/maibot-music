from pathlib import Path
from typing import Dict, List, Mapping
from unittest.mock import AsyncMock, Mock

import asyncio
import logging
import pytest
import threading
import time

from maibot_music_test_target import credential_refresh
from maibot_music_test_target.credential_refresh import CredentialRefresh, LoginRequired, RefreshUpdate
from maibot_music_test_target.http_logging import hide_private_http_logs


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [PermissionError, ValueError, credential_refresh.CredentialRefreshError])
async def test_unreadable_session_is_retried_before_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: type[Exception],
) -> None:
    monkeypatch.setattr(credential_refresh, "RETRY_SECONDS", 0.02)
    rotated = {"SESSDATA": "rotated"}
    saved_at = time.time()
    renew = AsyncMock(return_value=None)
    install = Mock()
    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "manual"}, ("SESSDATA",), renew, install,
    )
    load = Mock(side_effect=[failure("private-cookie"), (rotated, saved_at)])
    monkeypatch.setattr(worker.store, "load", load)
    await worker.start()
    try:
        status = worker.status()
        assert status["state"] == "error" and "读取" in status["message"]
        assert status["next_check_at"] > status["last_checked_at"]
        assert "private-cookie" not in str(status) + caplog.text
        install.assert_not_called()
        async with asyncio.timeout(2):
            while worker.status()["state"] != "scheduled":
                await asyncio.sleep(0.005)
        assert load.call_count == 2
        install.assert_called_once_with(rotated)
        assert worker.status()["last_refreshed_at"] == saved_at
        renew.assert_not_awaited()
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_cancelling_failed_restore_does_not_start_a_retry_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    reading = asyncio.Event()
    resume = threading.Event()
    renew = AsyncMock(return_value=None)
    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "manual"}, ("SESSDATA",), renew, Mock(),
    )

    def slow_load(*, activate: bool) -> None:
        assert activate
        loop.call_soon_threadsafe(reading.set)
        assert resume.wait(timeout=3)
        raise OSError

    monkeypatch.setattr(worker.store, "load", slow_load)
    start = asyncio.create_task(worker.start())
    try:
        await asyncio.wait_for(reading.wait(), timeout=2)
        start.cancel()
        await asyncio.sleep(0)
        assert not start.done()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(start, timeout=1)
        assert worker._task is None
        renew.assert_not_awaited()
    finally:
        resume.set()
        await asyncio.gather(start, return_exceptions=True)
        await worker.close()


@pytest.mark.asyncio
async def test_close_preserves_corrupt_session_file_without_renewal(tmp_path: Path) -> None:
    path = tmp_path / "session.json"
    await asyncio.to_thread(path.write_bytes, b"{bad-json")
    renew = AsyncMock(return_value=RefreshUpdate({"SESSDATA": "new-session"}))
    worker = CredentialRefresh("B 站", path, {"SESSDATA": "manual"}, ("SESSDATA",), renew, Mock())
    await worker.start()
    try:
        await asyncio.sleep(0)
        assert worker.status()["state"] == "error"
    finally:
        await asyncio.wait_for(worker.close(), timeout=1)
    renew.assert_not_awaited()
    assert await asyncio.to_thread(path.read_bytes) == b"{bad-json"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["renew", "install"])
async def test_unexpected_worker_error_is_reported_before_close_without_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stage: str,
) -> None:
    error = OSError("private-cookie")
    renew = AsyncMock(return_value=RefreshUpdate({"SESSDATA": "new-session"}))
    install = Mock()
    if stage == "renew":
        renew.side_effect = error
    else:
        install.side_effect = error
    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "old-session"}, ("SESSDATA",), renew, install,
    )
    await worker.start()
    assert worker._task is not None
    async with asyncio.timeout(2):
        assert await asyncio.gather(worker._task, return_exceptions=True) == [error]
    assert worker.status()["state"] == "error"
    assert "B 站" in caplog.text and "OSError" in caplog.text
    assert "private-cookie" not in caplog.text
    await worker.close()
    assert caplog.text.count("OSError") == 1


@pytest.mark.asyncio
async def test_cancelled_refresh_removes_log_filters_and_reports_no_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    started = asyncio.Event()
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore.http11", "httpcore.http2")]
    filters = [logger.filters.copy() for logger in loggers]

    async def renew(values: Dict[str, str]) -> None:
        async with credential_refresh.refresh_http_client({}, cookies=values) as client:
            assert not client.trust_env
            for logger in loggers:
                logger.warning("private-cookie")
            started.set()
            await asyncio.Event().wait()

    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "old-session"}, ("SESSDATA",), renew, Mock(),
    )
    await worker.start()
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        with hide_private_http_logs():
            await worker.close()
            # 并发的续期任务结束后，仍在下载的任务需要继续隐藏签名地址。
            for logger in loggers:
                logger.warning("private-audio-url")
    assert worker.status()["state"] == "stopped"
    assert [logger.filters for logger in loggers] == filters
    assert "private-" not in caplog.text and "异常退出" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("fail_save", "fail_confirm"), [(True, False), (False, True), (True, True)])
async def test_retry_finishes_the_same_refresh_before_requesting_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_save: bool, fail_confirm: bool,
) -> None:
    monkeypatch.setattr(credential_refresh, "RETRY_SECONDS", 0.01)
    updated = {"SESSDATA": "new-session"}
    finished = asyncio.Event()
    calls: List[str] = []
    saved_at: List[float] = []

    async def confirm() -> None:
        calls.append("confirm")
        if fail_confirm and calls.count("confirm") == 1:
            raise TimeoutError
        finished.set()

    async def renew(values: Dict[str, str]) -> RefreshUpdate | None:
        calls.append("renew")
        if values == updated:
            finished.set()
            return None
        return RefreshUpdate(updated, confirm)

    install = Mock()
    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "old-session"}, ("SESSDATA",), renew, install,
        interval=0.25,
    )
    save = worker._store.save

    def save_update(values: Mapping[str, str], refreshed_at: float) -> None:
        calls.append("save")
        saved_at.append(refreshed_at)
        if fail_save and len(saved_at) == 1:
            raise OSError
        save(values, refreshed_at)

    monkeypatch.setattr(worker._store, "save", save_update)
    await worker.start()
    try:
        await asyncio.wait_for(finished.wait(), timeout=2)
        assert calls == ["renew"] + ["save"] * (1 + fail_save) + ["confirm"] * (1 + fail_confirm)
        install.assert_called_once_with(updated)
        assert len(set(saved_at)) == 1
        assert await asyncio.to_thread(worker._store.load) == (updated, saved_at[0])
        status = worker.status()
        assert status["state"] == "refreshed"
        assert status["last_refreshed_at"] == saved_at[0]
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["save", "confirm"])
async def test_close_during_retry_delay_preserves_error_until_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    monkeypatch.setattr(credential_refresh, "RETRY_SECONDS", 100)
    confirm = AsyncMock(side_effect=TimeoutError)
    renew = AsyncMock(return_value=RefreshUpdate({"SESSDATA": "new-session"}, confirm))
    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "old-session"}, ("SESSDATA",), renew, Mock(),
    )
    if stage == "save":
        monkeypatch.setattr(worker._store, "save", Mock(side_effect=OSError))
    await worker.start()
    try:
        async with asyncio.timeout(2):
            while worker.status()["state"] == "checking":
                await asyncio.sleep(0.005)
        status = worker.status()
        assert status["state"] == "error"
        assert status["next_check_at"] == pytest.approx(status["last_checked_at"] + 100, abs=1, rel=0)
    finally:
        await asyncio.wait_for(worker.close(), timeout=1)
    assert worker.status()["state"] == "stopped"
    renew.assert_awaited_once()
    assert confirm.await_count == (1 if stage == "confirm" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_before_close", [False, True])
async def test_close_retries_pending_save_once_before_reload_without_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_before_close: bool,
) -> None:
    updated = {"SESSDATA": "new-session"}
    confirm = AsyncMock()
    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "old-session"}, ("SESSDATA",),
        AsyncMock(return_value=RefreshUpdate(updated, confirm)), Mock(),
    )
    save = worker._store.save
    saved_at: List[float] = []

    def save_update(values: Mapping[str, str], refreshed_at: float) -> None:
        saved_at.append(refreshed_at)
        if len(saved_at) == 1:
            raise OSError
        save(values, refreshed_at)

    monkeypatch.setattr(worker._store, "save", save_update)
    await worker.start()
    try:
        async with asyncio.timeout(2):
            while worker.status()["state"] == "checking":
                await asyncio.sleep(0.005)
        assert worker.status()["state"] == "error"
        if cancel_before_close:
            assert worker._task is not None
            worker._task.cancel()
            async with asyncio.timeout(1):
                await asyncio.wait((worker._task,))
            assert worker._task.cancelled()
    finally:
        await asyncio.wait_for(asyncio.gather(worker.close(), worker.close()), timeout=1)
    assert len(saved_at) == 2 and saved_at[0] == saved_at[1]
    assert await asyncio.to_thread(worker._store.load) == (updated, saved_at[0])
    confirm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_write_fails", [False, True])
@pytest.mark.parametrize("cancel_before_close", [False, True])
async def test_reload_drains_inflight_save_before_starting_a_new_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_write_fails: bool, cancel_before_close: bool,
) -> None:
    loop = asyncio.get_running_loop()
    saving = asyncio.Event()
    resume = threading.Event()
    updated = {"SESSDATA": "new-session"}
    confirm = AsyncMock()
    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "manual"}, ("SESSDATA",),
        AsyncMock(return_value=RefreshUpdate(updated, confirm)), Mock(),
    )
    save = worker.store.save
    saved_at: List[float] = []

    def slow_save(values: Mapping[str, str], refreshed_at: float) -> None:
        saved_at.append(refreshed_at)
        if len(saved_at) == 1:
            loop.call_soon_threadsafe(saving.set)
            assert resume.wait(timeout=3)
            if first_write_fails:
                raise OSError
        save(values, refreshed_at)

    monkeypatch.setattr(worker.store, "save", slow_save)
    await worker.start()
    closing = None
    try:
        await asyncio.wait_for(saving.wait(), timeout=2)
        assert worker._task is not None
        if cancel_before_close:
            worker._task.cancel()
        else:
            closing = asyncio.create_task(worker.close())
        await asyncio.sleep(0)
        assert not worker._task.done()
        resume.set()
        async with asyncio.timeout(1):
            await asyncio.wait((worker._task,))
        assert worker._task.cancelled() is cancel_before_close
    finally:
        resume.set()
        if closing is not None:
            await closing
        await worker.close()
    assert len(saved_at) == 1 + first_write_fails and len(set(saved_at)) == 1
    assert await asyncio.to_thread(worker.store.load) == (updated, saved_at[0])
    confirm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, LoginRequired])
async def test_pending_confirmation_survives_unchanged_check_without_blocking_fresh_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[Exception],
) -> None:
    monkeypatch.setattr(credential_refresh, "RETRY_SECONDS", 0.02)
    first = {"SESSDATA": "first-session"}
    second = {"SESSDATA": "second-session"}
    rechecked = asyncio.Event()
    finished = asyncio.Event()

    async def reject() -> None:
        if renew.await_count == 2:
            rechecked.set()
        raise failure

    async def accept() -> None:
        finished.set()

    confirm = AsyncMock(side_effect=reject)
    renew = AsyncMock(side_effect=[RefreshUpdate(first, confirm), None, RefreshUpdate(second, accept)])
    worker = CredentialRefresh(
        "B 站", tmp_path / "session.json", {"SESSDATA": "old-session"}, ("SESSDATA",), renew, Mock(),
        interval=0.1,
    )
    await worker.start()
    try:
        await asyncio.wait_for(rechecked.wait(), timeout=1)
        assert worker.status()["state"] == "error"
        assert "未确认" in worker.status()["message"]
        await asyncio.wait_for(finished.wait(), timeout=1)
        assert worker.status()["state"] == "refreshed"
        saved = await asyncio.to_thread(worker._store.load)
        assert saved is not None and saved[0] == second
        if failure is LoginRequired:
            assert confirm.await_count == 2
    finally:
        await worker.close()
