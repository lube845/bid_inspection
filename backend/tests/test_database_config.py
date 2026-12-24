"""系统配置页数据库连接配置与自动重启测试。

覆盖 URL 拼装/解析、覆盖配置持久化与重启 nonce、密码脱敏与回退，
以及管理员鉴权、连通性校验后才允许保存、保存/恢复默认触发进程重启。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core import db_config
from app.core.config import settings
from app.main import app
from app.models import AuditLog
from app.models.enums import UserRole
from app.services import system_service

DB_PAYLOAD = {
    "db_type": "postgresql",
    "host": "db",
    "port": 5432,
    "database": "bid_inspection",
    "username": "bid",
    "password": "secret",
}


def _login(client: TestClient, username: str = "admin", password: str = "admin123") -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture()
def isolated_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_root", str(tmp_path))
    return tmp_path


def _mock_connection(monkeypatch, *, result=None, error=None, calls=None):
    def fake(url, *, timeout=8):
        if calls is not None:
            calls.append(url)
        if error is not None:
            raise error(url)
        return result or {
            "ok": True,
            "latency_ms": 5,
            "message": "数据库连接正常（耗时 5 ms）",
        }

    monkeypatch.setattr(db_config, "test_database_connection", fake)


# ------------------------------------------------------------------ 纯函数


def test_build_database_url_encodes_credentials_and_validates():
    url = db_config.build_database_url(
        "postgresql",
        "db",
        5432,
        "bid db",
        "us@er",
        "p@ss:word#1%",
    )
    assert url == (
        "postgresql+psycopg2://us%40er:p%40ss%3Aword%231%25@db:5432/bid%20db"
    )

    mysql_url = db_config.build_database_url(
        "mysql", "127.0.0.1", "3306", "bid_inspection", "bid", "p@ss:word#1%"
    )
    assert mysql_url == (
        "mysql+pymysql://bid:p%40ss%3Aword%231%25@127.0.0.1:3306/"
        "bid_inspection?charset=utf8mb4"
    )
    # 空密码省略 :password
    assert db_config.build_database_url(
        "postgresql", "db", 5432, "bid_inspection", "bid", ""
    ) == "postgresql+psycopg2://bid@db:5432/bid_inspection"

    invalid_cases = [
        dict(db_type="sqlite", host="db", port=1, database="d", username="u"),
        dict(db_type="postgresql", host="", port=5432, database="d", username="u"),
        dict(db_type="postgresql", host="bad host", port=5432, database="d", username="u"),
        dict(db_type="postgresql", host="db", port=0, database="d", username="u"),
        dict(db_type="postgresql", host="db", port=70000, database="d", username="u"),
        dict(db_type="postgresql", host="db", port=5432, database=" ", username="u"),
        dict(db_type="postgresql", host="db", port=5432, database="d", username=""),
    ]
    for kwargs in invalid_cases:
        with pytest.raises(ValueError):
            db_config.build_database_url(**kwargs)


def test_parse_database_url_hides_password():
    password = "p@ss:word#1%"
    mysql_url = db_config.build_database_url(
        "mysql", "127.0.0.1", 3306, "bid_inspection", "bid", password
    )
    parsed = db_config.parse_database_url(mysql_url)
    assert parsed == {
        "db_type": "mysql",
        "host": "127.0.0.1",
        "port": 3306,
        "database": "bid_inspection",
        "username": "bid",
        "has_password": True,
    }
    assert "password" not in parsed
    assert password not in json.dumps(parsed, ensure_ascii=False)

    pg_url = db_config.build_database_url(
        "postgresql", "db", 5432, "bid_inspection", "bid", ""
    )
    assert db_config.parse_database_url(pg_url)["has_password"] is False

    sqlite_parsed = db_config.parse_database_url("sqlite:////tmp/demo.db")
    assert sqlite_parsed["db_type"] == "sqlite"
    assert sqlite_parsed["database"] == "/tmp/demo.db"
    assert sqlite_parsed["has_password"] is False


def test_override_lifecycle_and_restart_nonce(isolated_storage):
    assert db_config.load_db_override() is None
    assert db_config.get_restart_nonce() == ""
    assert db_config.get_effective_database_url() == settings.database_url

    saved = db_config.save_db_override(DB_PAYLOAD)
    config_path = isolated_storage / "db_config.json"
    nonce_path = isolated_storage / ".db_restart_nonce"
    assert config_path.exists()
    assert nonce_path.exists()
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert saved["restart_nonce"]
    assert saved["updated_at"].endswith("Z")
    assert db_config.load_db_override()["password"] == "secret"
    assert db_config.get_restart_nonce() == saved["restart_nonce"]
    assert nonce_path.read_text(encoding="utf-8").strip() == saved["restart_nonce"]
    assert db_config.get_effective_database_url() == (
        "postgresql+psycopg2://bid:secret@db:5432/bid_inspection"
    )

    new_nonce = db_config.clear_db_override()
    assert new_nonce != saved["restart_nonce"]
    assert not config_path.exists()
    assert db_config.load_db_override() is None
    assert db_config.get_restart_nonce() == new_nonce
    assert db_config.get_effective_database_url() == settings.database_url

    # 损坏的配置文件安全降级为 None，不崩溃
    config_path.write_text("{broken json", encoding="utf-8")
    assert db_config.load_db_override() is None
    assert db_config.get_effective_database_url() == settings.database_url


def test_mask_password_inherits_saved_or_env(isolated_storage, monkeypatch):
    saved = db_config.save_db_override({**DB_PAYLOAD, "password": "saved-pass"})
    inherited = db_config.save_db_override({**DB_PAYLOAD, "password": "********"})
    assert inherited["password"] == "saved-pass"
    assert inherited["restart_nonce"] != saved["restart_nonce"]

    db_config.clear_db_override()
    monkeypatch.setattr(
        settings,
        "database_url",
        "postgresql+psycopg2://bid:env-pass@db:5432/bid_inspection",
    )
    env_inherited = db_config.save_db_override({**DB_PAYLOAD, "password": "********"})
    assert env_inherited["password"] == "env-pass"


def test_connection_test_success_and_password_redaction(monkeypatch):
    class _FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement):
            return None

    class _FakeEngine:
        def __init__(self, failure=None):
            self.failure = failure
            self.disposed = False

        def connect(self):
            if self.failure is not None:
                raise self.failure
            return _FakeConnection()

        def dispose(self):
            self.disposed = True

    ok_engine = _FakeEngine()
    monkeypatch.setattr(db_config, "create_engine", lambda *a, **kw: ok_engine)
    url = db_config.build_database_url(
        "postgresql", "db", 5432, "bid_inspection", "bid", "top-secret"
    )
    result = db_config.test_database_connection(url)
    assert result["ok"] is True
    assert isinstance(result["latency_ms"], int)
    assert ok_engine.disposed is True

    fail_engine = _FakeEngine(
        RuntimeError(f"connection failed to {url} password=top-secret")
    )
    monkeypatch.setattr(db_config, "create_engine", lambda *a, **kw: fail_engine)
    with pytest.raises(ValueError) as exc_info:
        db_config.test_database_connection(url)
    message = str(exc_info.value)
    assert "top-secret" not in message
    assert "top%2Dsecret" not in message
    assert "***" in message
    assert fail_engine.disposed is True


def test_self_restart_flag_is_disabled_in_pytest():
    assert db_config.self_restart_disabled() is True
    db_config.schedule_process_restart(0.01)


# ------------------------------------------------------------------ 接口


def test_database_endpoints_require_admin(db, isolated_storage, monkeypatch):
    system_service.create_user(
        db, "dbuser", "pass1234", "普通用户", UserRole.USER.value, employee_no="DBU1"
    )
    db.commit()
    _mock_connection(monkeypatch)
    restarts: list[float] = []
    monkeypatch.setattr(
        db_config, "schedule_process_restart", lambda delay=0.8: restarts.append(delay)
    )

    with TestClient(app) as client:
        admin_headers = _login(client)
        user_headers = _login(client, "DBU1", "pass1234")

        assert client.get("/api/v1/system/database", headers=user_headers).status_code == 403
        assert client.post(
            "/api/v1/system/database/test", headers=user_headers, json=DB_PAYLOAD
        ).status_code == 403
        assert client.put(
            "/api/v1/system/database", headers=user_headers, json=DB_PAYLOAD
        ).status_code == 403
        assert client.request(
            "DELETE",
            "/api/v1/system/database",
            headers=user_headers,
            json={"auto_restart": False},
        ).status_code == 403

        response = client.get("/api/v1/system/database", headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "env"
    assert data["can_auto_restart"] is True
    assert data["has_password"] is False
    assert "password" not in data
    assert restarts == []


def test_database_test_endpoint_mask_fallback_and_failure_redaction(
    db, isolated_storage, monkeypatch
):
    db_config.save_db_override({**DB_PAYLOAD, "password": "saved-password"})
    calls: list[str] = []
    _mock_connection(monkeypatch, calls=calls)

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            "/api/v1/system/database/test",
            headers=headers,
            json={**DB_PAYLOAD, "password": "********"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert calls and "saved-password" in calls[0]
    assert "saved-password" not in response.text

    # 连通性失败：响应与审计日志都不得出现明文密码
    _mock_connection(monkeypatch, error=lambda url: ValueError(f"认证失败：{url}"))
    with TestClient(app) as client:
        headers = _login(client)
        failed = client.post(
            "/api/v1/system/database/test",
            headers=headers,
            json={**DB_PAYLOAD, "password": "top-secret"},
        )
    assert failed.status_code == 400
    detail = failed.json()["detail"]
    assert "数据库连接失败" in detail or "认证失败" in detail
    assert "top-secret" not in failed.text

    db.expire_all()
    entries = list(
        db.scalars(
            select(AuditLog).where(AuditLog.action == "system.database_update")
        )
    )
    serialized = json.dumps([item.payload for item in entries], ensure_ascii=False)
    assert "saved-password" not in serialized
    assert "top-secret" not in serialized
    assert any(
        (item.payload or {}).get("action") == "database_test"
        and (item.payload or {}).get("result") == "failed"
        for item in entries
    )


def test_database_update_requires_connectivity_and_schedules_restart(
    db, isolated_storage, monkeypatch
):
    _mock_connection(monkeypatch, error=lambda url: ValueError("connection refused"))
    restarts: list[float] = []
    monkeypatch.setattr(
        db_config, "schedule_process_restart", lambda delay=0.8: restarts.append(delay)
    )

    with TestClient(app) as client:
        headers = _login(client)
        rejected = client.put(
            "/api/v1/system/database",
            headers=headers,
            json={**DB_PAYLOAD, "password": "dbpass", "auto_restart": True},
        )
        assert rejected.status_code == 400
        assert "connection refused" in rejected.json()["detail"]
        assert db_config.load_db_override() is None
        assert restarts == []

        calls: list[str] = []
        _mock_connection(monkeypatch, calls=calls)
        accepted = client.put(
            "/api/v1/system/database",
            headers=headers,
            json={**DB_PAYLOAD, "password": "dbpass", "auto_restart": True},
        )
        assert accepted.status_code == 200, accepted.text
        body = accepted.json()
        assert body["ok"] is True
        assert body["restarting"] is True
        assert "数据库配置已保存" in body["message"]
        assert body["config"]["source"] == "override"
        assert body["config"]["has_password"] is True
        assert "dbpass" not in accepted.text
        assert calls and "dbpass" in calls[0]
        assert restarts == [0.8]

    stored = db_config.load_db_override()
    assert stored is not None
    assert stored["password"] == "dbpass"
    assert stored["restart_nonce"]
    assert (isolated_storage / ".db_restart_nonce").exists()

    # 保留 ******** 修改其他字段时沿用已存密码
    _mock_connection(monkeypatch, calls=[])
    restarts.clear()
    with TestClient(app) as client:
        headers = _login(client)
        updated = client.put(
            "/api/v1/system/database",
            headers=headers,
            json={
                **DB_PAYLOAD,
                "host": "db2",
                "port": 5433,
                "password": "********",
                "auto_restart": False,
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["restarting"] is False
    stored = db_config.load_db_override()
    assert stored["host"] == "db2"
    assert stored["port"] == 5433
    assert stored["password"] == "dbpass"
    assert restarts == []

    db.expire_all()
    entries = list(
        db.scalars(
            select(AuditLog).where(AuditLog.action == "system.database_update")
        )
    )
    serialized = json.dumps([item.payload for item in entries], ensure_ascii=False)
    assert "dbpass" not in serialized
    assert any(
        (item.payload or {}).get("action") == "database_update"
        and (item.payload or {}).get("result") == "success"
        for item in entries
    )
    assert any(
        (item.payload or {}).get("action") == "database_update"
        and (item.payload or {}).get("result") == "failed"
        for item in entries
    )


def test_database_delete_restores_env_and_schedules_restart(
    isolated_storage, monkeypatch
):
    saved = db_config.save_db_override(DB_PAYLOAD)
    restarts: list[float] = []
    monkeypatch.setattr(
        db_config, "schedule_process_restart", lambda delay=0.8: restarts.append(delay)
    )

    with TestClient(app) as client:
        headers = _login(client)
        # 不传请求体时 auto_restart 默认为 true
        response = client.delete("/api/v1/system/database", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["restarting"] is True
        assert "已恢复默认数据库配置" in body["message"]
    assert restarts == [0.8]
    assert db_config.load_db_override() is None
    assert db_config.get_restart_nonce() != saved["restart_nonce"]
    assert db_config.get_effective_database_url() == settings.database_url

    db_config.save_db_override(DB_PAYLOAD)
    restarts.clear()
    with TestClient(app) as client:
        headers = _login(client)
        response = client.request(
            "DELETE",
            "/api/v1/system/database",
            headers=headers,
            json={"auto_restart": False},
        )
        assert response.status_code == 200
        assert response.json()["restarting"] is False
    assert restarts == []
