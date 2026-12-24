"""持久化的数据库连接覆盖配置。

系统配置页允许管理员在线修改数据库连接。覆盖配置写入共享存储卷下的
``db_config.json``，由 api / worker-parse / worker-analysis 三个容器共同读取；
每次保存或恢复默认都会刷新 ``.db_restart_nonce``，进程内的监听逻辑据此
触发优雅重启，由 Docker ``restart: unless-stopped`` 拉起并连上新数据库。
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, quote_plus, unquote

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.config import settings

logger = logging.getLogger(__name__)

PASSWORD_MASK = "********"
CONFIG_FILENAME = "db_config.json"
NONCE_FILENAME = ".db_restart_nonce"
SUPPORTED_DB_TYPES = {"postgresql", "mysql"}


def _config_path() -> Path:
    return Path(settings.storage_root) / CONFIG_FILENAME


def _nonce_path() -> Path:
    return Path(settings.storage_root) / NONCE_FILENAME


def _coerce_port(port) -> int:
    if isinstance(port, bool):
        raise ValueError("端口必须是 1-65535 的整数")
    if isinstance(port, float) and not port.is_integer():
        raise ValueError("端口必须是 1-65535 的整数")
    try:
        value = int(str(port).strip()) if isinstance(port, str) else int(port)
    except (TypeError, ValueError):
        raise ValueError("端口必须是 1-65535 的整数") from None
    if not 1 <= value <= 65535:
        raise ValueError("端口必须在 1-65535 之间")
    return value


def build_database_url(
    db_type: str,
    host: str,
    port,
    database: str,
    username: str,
    password: str = "",
) -> str:
    """按数据库类型拼装 SQLAlchemy 连接串，特殊字符统一做 URL 编码。"""
    kind = str(db_type or "").strip().lower()
    if kind not in SUPPORTED_DB_TYPES:
        raise ValueError("数据库类型仅支持 postgresql 或 mysql")

    host_value = str(host or "")
    if not host_value:
        raise ValueError("主机地址不能为空")
    if any(char.isspace() for char in host_value):
        raise ValueError("主机地址不能包含空白字符")

    port_value = _coerce_port(port)

    database_value = str(database or "")
    if not database_value.strip():
        raise ValueError("数据库名不能为空")

    username_value = str(username or "")
    if not username_value.strip():
        raise ValueError("账号不能为空")

    password_value = "" if password is None else str(password)
    auth = quote(username_value, safe="")
    if password_value:
        auth = f"{auth}:{quote(password_value, safe='')}"
    if kind == "postgresql":
        return (
            f"postgresql+psycopg2://{auth}@{host_value}:{port_value}/"
            f"{quote(database_value, safe='')}"
        )
    return (
        f"mysql+pymysql://{auth}@{host_value}:{port_value}/"
        f"{quote(database_value, safe='')}?charset=utf8mb4"
    )


def _split_database_url(url: str):
    try:
        return make_url((url or "").strip())
    except Exception:
        return None


def _password_from_url(url: str) -> str:
    parsed = _split_database_url(url)
    if parsed is not None and parsed.password:
        return str(parsed.password)
    match = re.search(r"://[^:/@\s]*:([^@\s]*)@", url or "")
    return unquote(match.group(1)) if match else ""


def parse_database_url(url: str) -> dict:
    """解析连接串供页面回显；密码只返回是否已设置，不回传明文。"""
    parsed = _split_database_url(url)
    if parsed is None:
        raise ValueError("无法解析数据库连接地址")

    driver = parsed.drivername.split("+")[0].lower()
    if driver in {"postgresql", "postgres"}:
        db_type = "postgresql"
        default_port = 5432
    elif driver == "mysql":
        db_type = "mysql"
        default_port = 3306
    elif driver == "sqlite":
        db_type = "sqlite"
        default_port = None
    else:
        db_type = driver
        default_port = None

    return {
        "db_type": db_type,
        "host": parsed.host or "",
        "port": parsed.port if parsed.port is not None else default_port,
        "database": parsed.database or "",
        "username": parsed.username or "",
        "has_password": bool(parsed.password),
    }


def load_db_override() -> dict | None:
    """安全读取覆盖配置；文件不存在、损坏或字段非法时返回 None。"""
    path = _config_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("db_type", "host", "port", "database", "username"):
        if key not in data:
            return None
    if not isinstance(data.get("password", ""), str):
        return None
    try:
        build_database_url(
            data["db_type"],
            data["host"],
            data["port"],
            data["database"],
            data["username"],
            data.get("password", ""),
        )
    except ValueError:
        return None
    return data


def get_effective_database_url() -> str:
    override = load_db_override()
    if override is not None:
        try:
            return build_database_url(
                override["db_type"],
                override["host"],
                override["port"],
                override["database"],
                override["username"],
                override.get("password", ""),
            )
        except ValueError:
            pass
    return settings.database_url


def get_restart_nonce() -> str:
    """读取当前重启标记；优先读独立的 nonce 文件以便覆盖/恢复默认统一感知。"""
    try:
        nonce = _nonce_path().read_text(encoding="utf-8").strip()
    except OSError:
        nonce = ""
    if nonce:
        return nonce
    override = load_db_override()
    if override:
        return str(override.get("restart_nonce") or "")
    return ""


def resolve_password(password: str | None) -> str:
    """脱敏占位符回退到已保存覆盖配置或 .env 默认连接串中的密码。"""
    candidate = "" if password is None else str(password)
    if candidate != PASSWORD_MASK:
        return candidate
    override = load_db_override()
    if override is not None:
        return str(override.get("password") or "")
    return _password_from_url(settings.database_url)


def _normalize_payload(payload: dict) -> dict:
    data = payload or {}
    record = {
        "db_type": str(data.get("db_type") or "").strip().lower(),
        "host": str(data.get("host") or ""),
        "port": _coerce_port(data.get("port")),
        "database": str(data.get("database") or ""),
        "username": str(data.get("username") or ""),
        "password": resolve_password(data.get("password")),
    }
    build_database_url(**record)
    return record


def build_url_for_payload(payload: dict) -> str:
    """校验表单数据（含脱敏密码回退）并返回可测试的连接串。"""
    return build_database_url(**_normalize_payload(payload))


def _redact_db_error(message: str, url: str) -> str:
    text_value = str(message or "")
    secrets: set[str] = set()
    parsed = _split_database_url(url)
    if parsed is not None and parsed.password:
        password = str(parsed.password)
        secrets.update(
            {password, quote(password, safe=""), quote_plus(password)}
        )
    match = re.search(r"://[^:/@\s]*:([^@\s]*)@", url or "")
    if match:
        raw = match.group(1)
        secrets.update({raw, unquote(raw), quote_plus(unquote(raw))})
    for secret in sorted((item for item in secrets if item), key=len, reverse=True):
        text_value = text_value.replace(secret, "***")
    text_value = re.sub(r"(://[^/\s:@]+:)[^@\s]*@", r"\1***@", text_value)
    text_value = re.sub(
        r"(password\s*[=:]\s*)[^\s,;]+", r"\1***", text_value, flags=re.IGNORECASE
    )
    return text_value


def redact_database_error(message: str, url: str) -> str:
    """对外暴露的脱敏入口，供路由层审计与响应兜底使用。"""
    return _redact_db_error(message, url)


def test_database_connection(url: str, *, timeout: int = 8) -> dict:
    """使用临时 NullPool 引擎执行 SELECT 1，失败时返回脱敏后的原因。"""
    engine = None
    started = time.perf_counter()
    try:
        lowered = (url or "").strip().lower()
        connect_args: dict = {}
        if lowered.startswith(("postgresql", "mysql")):
            connect_args["connect_timeout"] = int(timeout)
        engine = create_engine(
            url,
            poolclass=NullPool,
            connect_args=connect_args,
            future=True,
        )
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        latency_ms = int(round((time.perf_counter() - started) * 1000))
        return {
            "ok": True,
            "latency_ms": latency_ms,
            "message": f"数据库连接正常（耗时 {latency_ms} ms）",
        }
    except Exception as exc:  # noqa: BLE001 - 需要把脱敏后的原因完整返回给管理员
        reason = _redact_db_error(
            str(exc).strip() or exc.__class__.__name__, url
        )
        raise ValueError(f"数据库连接失败：{reason}") from None
    finally:
        if engine is not None:
            engine.dispose()


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:  # 某些平台/文件系统不支持 chmod
            pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _write_nonce(nonce: str) -> None:
    _atomic_write(_nonce_path(), nonce)


def _utc_timestamp() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def save_db_override(payload: dict) -> dict:
    record = _normalize_payload(payload)
    nonce = str(uuid.uuid4())
    stored = {
        **record,
        "updated_at": _utc_timestamp(),
        "restart_nonce": nonce,
    }
    _atomic_write(
        _config_path(), json.dumps(stored, ensure_ascii=False, indent=2) + "\n"
    )
    _write_nonce(nonce)
    return stored


def clear_db_override() -> str:
    try:
        _config_path().unlink(missing_ok=True)
    except OSError:
        logger.exception("删除数据库覆盖配置失败")
    nonce = str(uuid.uuid4())
    _write_nonce(nonce)
    return nonce


def self_restart_disabled() -> bool:
    """测试或显式禁用时不要真正给当前进程发 SIGTERM。"""
    if os.environ.get("DISABLE_SELF_RESTART", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        return True
    if "PYTEST_CURRENT_TEST" in os.environ:
        return True
    return "pytest" in sys.modules


def schedule_process_restart(delay_seconds: float = 0.8) -> None:
    """延迟向当前进程发送 SIGTERM，交由容器重启策略拉起新进程。"""
    if self_restart_disabled():
        logger.info("已禁用进程自重启（测试或 DISABLE_SELF_RESTART=1）")
        return

    def _terminate() -> None:
        time.sleep(max(0.0, float(delay_seconds)))
        logger.warning("数据库配置已更新，向当前进程发送 SIGTERM 以自动重启")
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except OSError:
            logger.exception("发送 SIGTERM 失败")

    threading.Thread(target=_terminate, name="db-self-restart", daemon=True).start()
