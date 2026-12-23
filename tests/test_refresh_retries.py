from pathlib import Path
from typing import Dict, List, Mapping
from unittest.mock import AsyncMock, Mock

import asyncio
import logging

import pytest

from maibot_music_test_target import credential_refresh
from maibot_music_test_target.credential_refresh import CredentialRefresh, LoginRequired, RefreshUpdate
from maibot_music_test_target.http_logging import hide_private_http_logs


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
async def test_close_retries_pending_save_once_before_reload_without_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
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
    finally:
        await asyncio.wait_for(asyncio.gather(worker.close(), worker.close()), timeout=1)
    assert len(saved_at) == 2 and saved_at[0] == saved_at[1]
    assert await asyncio.to_thread(worker._store.load) == (updated, saved_at[0])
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
