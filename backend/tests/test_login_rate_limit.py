"""S2：登录接口防爆破限流。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services import rate_limit

LOGIN_URL = "/api/v1/auth/login"


@pytest.fixture(autouse=True)
def _clear_login_failures():
    rate_limit.login_limiter.clear()
    yield
    rate_limit.login_limiter.clear()


def _login(client: TestClient, username: str, password: str):
    return client.post(LOGIN_URL, json={"username": username, "password": password})


def test_login_is_locked_after_max_failures():
    with TestClient(app) as client:
        responses = [
            _login(client, "admin", "wrong-password")
            for _ in range(settings.login_max_attempts)
        ]

    assert responses[-1].status_code == 429
    assert "Retry-After" in responses[-1].headers
    assert responses[-1].json()["detail"]


def test_locked_login_reports_retry_after():
    with TestClient(app) as client:
        for _ in range(settings.login_max_attempts):
            _login(client, "admin", "wrong-password")
        response = _login(client, "admin", "wrong-password")

    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0


def test_ip_dimension_locks_across_usernames():
    with TestClient(app) as client:
        for index in range(settings.login_max_attempts):
            _login(client, f"nobody-{index}", "wrong-password")
        response = _login(client, "another-user", "wrong-password")

    assert response.status_code == 429


def test_successful_login_clears_failure_counter():
    with TestClient(app) as client:
        for _ in range(settings.login_max_attempts - 1):
            assert _login(client, "admin", "wrong-password").status_code == 401

        assert _login(client, "admin", "admin123").status_code == 200

        for _ in range(settings.login_max_attempts - 1):
            assert _login(client, "admin", "wrong-password").status_code == 401
