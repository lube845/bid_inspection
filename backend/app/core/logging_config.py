"""结构化日志与请求链路 ID。

- ``LOG_FORMAT=text``（默认）保持传统单行日志；``LOG_FORMAT=json`` 输出一行一个
  JSON 对象，方便 ELK / Loki 等日志系统直接采集，字段固定为
  ``timestamp`` / ``level`` / ``logger`` / ``message`` / ``request_id``。
- 每个 HTTP 请求都会分配一个请求 ID（透传客户端传入的 ``X-Request-ID``，否则
  自动生成），写回响应头并放进 contextvar，同一次请求内的日志自动带上它，
  排查“哪个请求产生的这行日志”时不必再靠时间戳猜。
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
import uuid
from datetime import datetime, timezone

from starlette.datastructures import Headers, MutableHeaders

_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default=""
)

TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"


def get_request_id() -> str:
    return _request_id_var.get()


def set_request_id(value: str) -> contextvars.Token:
    return _request_id_var.set(value or "")


def reset_request_id(token: contextvars.Token) -> None:
    _request_id_var.reset(token)


class RequestIdFilter(logging.Filter):
    """给每条日志补上 ``request_id``；不在请求上下文里时用 ``-`` 占位。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = getattr(record, "request_id", "") or get_request_id() or "-"
        return True


class JsonFormatter(logging.Formatter):
    """一行一个 JSON 对象，固定字段见模块说明。"""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "") or get_request_id() or "-",
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO", log_format: str = "text") -> None:
    """重建根 logger 的 handler，避免 uvicorn / 业务日志两套格式。"""
    normalized = (log_format or "text").strip().lower()
    formatter: logging.Formatter = (
        JsonFormatter() if normalized == "json" else logging.Formatter(TEXT_FORMAT)
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RequestIdFilter())
    handler.setFormatter(formatter)

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(getattr(logging, (level or "INFO").strip().upper(), logging.INFO))


class RequestIdMiddleware:
    """纯 ASGI 中间件：注入 / 透传 ``X-Request-ID``。

    不依赖 BaseHTTPMiddleware，避免额外任务与流式响应兼容问题；响应头在
    ``http.response.start`` 阶段写入，SSE 等长连接同样生效。
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("x-request-id", "").strip()
        request_id = incoming[:128] if incoming else uuid.uuid4().hex
        token = set_request_id(request_id)

        async def send_with_request_id(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            reset_request_id(token)
