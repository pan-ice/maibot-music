"""仅在涉及登录凭证或签名音频地址的请求期间隐藏 HTTP 诊断日志。"""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

import logging

_PRIVATE_HTTP = ContextVar("music_private_http", default=False)


@contextmanager
def hide_private_http_logs() -> Iterator[None]:
    """每个作用域独立注册过滤器，并发任务退出时不会移除其他任务的过滤器。"""
    def visible(record: logging.LogRecord) -> bool:
        return not _PRIVATE_HTTP.get()

    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore.http11", "httpcore.http2")]
    token = _PRIVATE_HTTP.set(True)
    for logger in loggers:
        logger.addFilter(visible)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(visible)
        _PRIVATE_HTTP.reset(token)
