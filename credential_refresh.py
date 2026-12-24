"""在各平台之间复用续期调度、独立存储和安全诊断。"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterator, Mapping, Tuple, TypeGuard

import asyncio
import httpx
import json
import logging
import time

from .audio_cache import _run_disk_io
from .credential_fields import ACCOUNT_CONFLICT, account_conflicts
from .http_logging import hide_private_http_logs

logger = logging.getLogger("maibot-music.api.credentials")

RETRY_SECONDS = 3600
REFRESH_SECONDS = 12 * 3600


class CredentialRefreshError(Exception):
    """平台未返回可使用的凭证或无法确认续期。"""


class LoginRequired(CredentialRefreshError):
    """平台明确拒绝旧凭证，需要用户重新登录。"""


@dataclass(frozen=True)
class RefreshUpdate:
    values: Dict[str, str] = field(repr=False)
    confirm: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)


@asynccontextmanager
async def refresh_http_client(
    headers: Mapping[str, str], *, cookies: Dict[str, str] | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    with hide_private_http_logs():
        client = await asyncio.to_thread(
            httpx.AsyncClient,
            headers=headers, cookies=cookies, timeout=8, follow_redirects=False, trust_env=False,
        )
        async with client:
            yield client


def is_cookie_value(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value) and all(
        33 <= ord(char) <= 126 and char not in '\",;\\' for char in value
    )


def response_object(response: httpx.Response) -> Dict[str, object]:
    if response.status_code == 401:
        raise LoginRequired
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        raise CredentialRefreshError("响应不是有效 JSON") from None
    if not isinstance(result, dict):
        raise CredentialRefreshError("响应不是 JSON 对象")
    return result


def issued_cookie(response: httpx.Response, name: str) -> str | None:
    try:
        return response.cookies.get(name)
    except httpx.CookieConflict:
        raise CredentialRefreshError(f"响应包含冲突的 {name}") from None


def _source_id(configured: Mapping[str, str]) -> str:
    return sha256(json.dumps(list(configured.values())).encode("utf-8")).hexdigest()


class CredentialStore:
    def __init__(self, path: Path, configured: Mapping[str, str], required: Tuple[str, ...]) -> None:
        self.path = path
        self._fields = tuple(configured)
        self._required = required
        self._configured = dict(configured)
        self._source = _source_id(configured)
        self._write_lock = Lock()
        self._supplement: Dict[str, str] | None = None

    def validate(self, raw: Mapping[str, object]) -> Dict[str, str]:
        result = {}
        for name in self._fields:
            value = raw.get(name, "")
            if is_cookie_value(value):
                result[name] = value
            elif value != "" or name in self._required:
                raise CredentialRefreshError(f"缺少有效的 {name}")
        return result

    def load(self, *, activate: bool = False) -> Tuple[Dict[str, str], float] | None:
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(document, dict) or not isinstance(document.get("source"), str):
            raise ValueError("续期记录格式无效")
        supplemented = document["source"] != self._source
        if supplemented:
            # 只接受控制台明确登记的那一份补充配置，普通改配置和更换登录仍严格匹配来源。
            supplement = document.get("supplement")
            if not isinstance(supplement, dict) or supplement.get("source") != self._source:
                return None
            if account_conflicts(document, self._configured):
                logger.warning("续期记录与补充的账号信息不符，拒绝恢复该记录。")
                return None
            fields = supplement.get("fields")
            if not isinstance(fields, list) or not all(isinstance(k, str) and k in self._configured for k in fields):
                raise ValueError("续期记录中的补充字段无效")
            document.update({key: self._configured[key] for key in fields})
        refreshed_at = document.get("refreshed_at")
        if type(refreshed_at) not in (int, float) or not 0 < refreshed_at < float("inf"):
            raise ValueError("续期记录缺少有效时间")
        values = self.validate(document)
        if activate and supplemented:
            # 新任务在旧任务关闭后接管会话，结束两个文件的切换，只保留新来源。
            try:
                self.save(values, refreshed_at)
            except OSError as exc:
                logger.warning("已恢复补充后的会话，未能移除原配置绑定：%s", type(exc).__name__)
        return values, refreshed_at

    def save(self, values: Mapping[str, str], refreshed_at: float) -> None:
        with self._write_lock:
            self._write(values, refreshed_at)

    @contextmanager
    def supplement(self, before: Dict[str, str], after: Dict[str, str]) -> Iterator[None]:
        """先登记新配置的指纹，再替换 TOML。两个文件切换期间原配置仍能恢复原会话。"""
        if before != self._configured or after.keys() != before.keys():
            raise CredentialRefreshError("登录信息已变化，请刷新后重试。")
        with self._write_lock:
            saved = self.load()
            if saved and account_conflicts(saved[0], after):
                raise CredentialRefreshError(ACCOUNT_CONFLICT)
            # 热重载前仍可能有上一次换发的写盘任务。它也必须带上这次补充的绑定。
            self._supplement = after
            try:
                if saved:
                    self._write(*saved)
                yield
            except BaseException:
                self._supplement = None
                if saved:
                    self._write(*saved)
                raise

    def _write(self, values: Mapping[str, str], refreshed_at: float) -> None:
        document: Dict[str, Any] = {name: values.get(name, "") for name in self._fields}
        document.update(source=self._source, refreshed_at=refreshed_at)
        if self._supplement is not None and account_conflicts(values, self._supplement):
            logger.warning("平台换发的账号信息与刚补充的配置不符，仅保留原登录的续期记录。")
        elif self._supplement is not None:
            # 平台已经轮换的字段优先，其他字段仅应用本次明确补充的值。
            document["supplement"] = {
                "source": _source_id(self._supplement),
                "fields": [
                    key for key, value in self._supplement.items()
                    if value != self._configured[key] and document[key] == self._configured[key]
                ],
            }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(document, temporary)
            temporary_path.replace(self.path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def _failure_reason(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, CredentialRefreshError) and str(exc):
        return str(exc)
    return type(exc).__name__


class CredentialRefresh:
    def __init__(
        self, label: str, path: Path, initial: Dict[str, str], required: Tuple[str, ...],
        renew: Callable[[Dict[str, str]], Awaitable[RefreshUpdate | None]],
        install: Callable[[Dict[str, str]], None], *, interval: float = REFRESH_SECONDS,
    ) -> None:
        self._label = label
        self._store = CredentialStore(path, initial, required)
        self._values = initial
        self._renew = renew
        self._install = install
        self._interval = interval
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._saving = False
        self._state = "checking"
        self._message = "正在读取续期记录。"
        self._last_checked_at: float | None = None
        self._last_refreshed_at: float | None = None
        self._next_check_at: float | None = None

    @property
    def store(self) -> CredentialStore:
        return self._store

    def status(self) -> Dict[str, Any]:
        """只为控制台提供状态和时间，不传递凭证或平台错误原文。"""
        state, message, next_check = self._state, self._message, self._next_check_at
        if self._stop.is_set() or (self._task is not None and self._task.cancelled()):
            state, message, next_check = "stopped", "续期任务已停止。", None
        elif self._task is not None and self._task.done() and state != "login_required":
            state, message, next_check = "error", "续期任务异常退出，请检查插件日志。", None
        return {
            "state": state, "message": message, "last_checked_at": self._last_checked_at,
            "last_refreshed_at": self._last_refreshed_at, "next_check_at": next_check,
        }

    def _record_check(self, state: str, message: str) -> None:
        self._state = state
        self._message = message
        self._last_checked_at = time.time()

    async def start(self) -> None:
        if self._stop.is_set() or self._task is not None:
            return
        try:
            self._store.validate(self._values)
        except CredentialRefreshError as exc:
            self._state, self._message = "error", "续期凭证格式无效，请检查该平台的配置。"
            logger.warning("%s未启用续期：%s", self._label, exc)
            return
        delay = await self._load_session()
        if self._stop.is_set() or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(delay), name=f"maibot-music-refresh-{self._label}")
        self._task.add_done_callback(self._report_failure)

    async def _load_session(self) -> float | None:
        """返回距下次续期的秒数。记录读取失败时只重试读取，避免用旧配置覆盖已换发的凭证。"""
        try:
            saved = await _run_disk_io(self._store.load, activate=True)
        except (OSError, ValueError, CredentialRefreshError) as exc:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError from None
            logger.warning("%s续期记录无法读取，将重试读取：%s", self._label, type(exc).__name__)
            self._record_check("error", "无法读取续期记录，已暂停续期，将自动重试读取。请检查记录格式和读取权限。")
            self._next_check_at = time.time() + min(RETRY_SECONDS, self._interval)
            return None
        delay = 0.0
        if saved is not None and not self._stop.is_set():
            self._values, refreshed_at = saved
            self._install(self._values)
            self._last_refreshed_at = float(refreshed_at)
            now = time.time()
            age = now - refreshed_at if refreshed_at < now else 0.0
            delay = max(0.0, self._interval - age)
            if delay > 0:
                self._state, self._message = "scheduled", "已读取上次保存的凭证，等待定时检查。"
                self._next_check_at = now + delay
        return delay

    def _report_failure(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (exc := task.exception()) is not None:
            # 异常原文可能包含凭证、请求参数或响应内容。
            logger.error("%s续期任务异常退出：%s", self._label, type(exc).__name__)

    async def close(self) -> None:
        if not self._stop.is_set():
            self._stop.set()
            # 写盘线程无法通过取消协程停止，重载前要等它退出，避免覆盖新任务的凭证。
            if self._task is not None and not self._saving:
                self._task.cancel()
        if self._task is not None:
            await asyncio.wait((self._task,))

    async def _wait_for_attempt(self, delay: float) -> bool:
        if delay > 0 and not self._stop.is_set():
            self._next_check_at = time.time() + delay
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                pass
        self._next_check_at = None
        return not self._stop.is_set()

    async def _save_once(self, refreshed_at: float) -> bool:
        try:
            await _run_disk_io(self._store.save, self._values, refreshed_at)
        except OSError as exc:
            logger.warning("%s凭证已在本次运行中更新，但无法保存：%s", self._label, type(exc).__name__)
            return False
        self._last_refreshed_at = refreshed_at
        return True

    async def _save_update(self, refreshed_at: float) -> bool:
        self._state, self._message = "checking", "正在保存新凭证。"
        self._saving = True
        try:
            while not await self._save_once(refreshed_at):
                self._record_check("error", "新凭证已生效但未能保存，将重试保存。请检查数据目录的写入权限和磁盘空间。")
                try:
                    # 取消与写盘失败可能同时发生，线程的 OSError 会先于取消异常传回。
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise asyncio.CancelledError
                    retry = await self._wait_for_attempt(min(RETRY_SECONDS, self._interval))
                except asyncio.CancelledError:
                    # Runner 会先取消任务再调用 on_unload，须在交还控制权前最后保存一次。
                    await self._save_once(refreshed_at)
                    raise
                if not retry:
                    # 正常热重载可能在首次写入时到达，也可能提前唤醒重试等待。
                    return await self._save_once(refreshed_at)
            return True
        finally:
            self._saving = False

    async def _confirm_update(self, confirm: Callable[[], Awaitable[None]], next_renew: float) -> bool:
        delay = 0.0
        while await self._wait_for_attempt(delay):
            try:
                async with asyncio.timeout(10):
                    await confirm()
            except (CredentialRefreshError, httpx.HTTPError, TimeoutError) as exc:
                logger.warning("%s新凭证已保存，但未确认旧凭证失效：%s", self._label, _failure_reason(exc))
                delay = min(RETRY_SECONDS, self._interval / 2)
                if isinstance(exc, LoginRequired) or time.monotonic() + delay >= next_renew:
                    self._record_check("error", "新凭证已保存，但未确认旧凭证失效，将在下次续期检查时重新核实。")
                    return False
                self._record_check("error", "新凭证已保存，但未确认旧凭证失效，将重试确认。")
            else:
                return True
        return False

    async def _run(self, delay: float | None) -> None:
        while delay is None:
            if not await self._wait_for_attempt(min(RETRY_SECONDS, self._interval)):
                return
            delay = await self._load_session()
        pending_confirm: Callable[[], Awaitable[None]] | None = None
        while await self._wait_for_attempt(delay):
            if pending_confirm is None:
                self._state, self._message = "checking", "正在检查是否可以续期。"
            try:
                async with asyncio.timeout(20):
                    update = await self._renew(self._values)
                if update is not None:
                    self._values = self._store.validate(update.values)
            except LoginRequired:
                self._record_check("login_required", "无法继续续期，请重新登录并更新该平台的凭证。")
                logger.warning("%s登录态无法续期，请重新登录并更新该平台的凭证。", self._label)
                return
            except (CredentialRefreshError, httpx.HTTPError, TimeoutError) as exc:
                if pending_confirm is None:
                    self._record_check("retry", "本次续期检查失败，稍后会自动重试。")
                else:
                    self._record_check("error", "未确认旧凭证失效，本次续期检查失败，稍后会自动重试。")
                logger.warning("%s凭证续期失败：%s", self._label, _failure_reason(exc))
                delay = min(RETRY_SECONDS, self._interval)
                continue

            delay = self._interval
            if update is not None:
                self._install(self._values)
                # 只有新凭证保存成功后，才能用它确认上一组凭证失效。
                if not await self._save_update(time.time()):
                    return
                pending_confirm = update.confirm
                if pending_confirm is not None:
                    self._state, self._message = "checking", "新凭证已保存，正在确认旧凭证失效。"
            elif pending_confirm is None:
                self._record_check("unchanged", "本次未换发新凭证，继续使用当前凭证。")
                continue
            if pending_confirm is not None:
                # 未确认不能阻断下次正常换发；平台未换发时，继续确认同一组凭证。
                next_renew = time.monotonic() + self._interval
                confirmed = await self._confirm_update(pending_confirm, next_renew)
                delay = max(0.0, next_renew - time.monotonic())
                if not confirmed:
                    continue
                pending_confirm = None
            self._record_check("refreshed", "新凭证已保存并生效。")
            logger.info("%s凭证续期成功", self._label)
