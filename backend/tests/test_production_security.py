"""S2：生产安全默认值 fail-fast 与 API 文档入口关闭。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.db.init_db import ensure_admin
from app.main import create_app


def test_production_rejects_default_secret_key():
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(environment="production", secret_key="dev-secret-change-me")


def test_production_rejects_short_secret_key():
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(environment="production", secret_key="too-short")


def test_production_accepts_strong_secret_key():
    config = Settings(environment="production", secret_key="x" * 32)
    assert config.secret_key == "x" * 32


def test_production_refuses_default_admin_password(db, monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "admin_password", "admin123")
    monkeypatch.setattr(settings, "allow_default_admin_password", False)

    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        ensure_admin(db)


def test_production_allows_default_admin_password_with_explicit_opt_in(db, monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "admin_password", "admin123")
    monkeypatch.setattr(settings, "allow_default_admin_password", True)

    ensure_admin(db)

    from app.models import User

    assert db.query(User).filter_by(username=settings.admin_username).one()


def test_development_still_creates_default_admin(db, monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "admin_password", "admin123")

    ensure_admin(db)

    from app.models import User

    assert db.query(User).filter_by(username=settings.admin_username).one()


def test_api_docs_disabled_in_production_by_default():
    config = Settings(environment="production", secret_key="x" * 32, expose_api_docs=None)
    production_app = create_app(config)

    assert production_app.docs_url is None
    assert production_app.redoc_url is None
    assert production_app.openapi_url is None


def test_api_docs_enabled_in_development_by_default():
    config = Settings(environment="development", secret_key="test-secret", expose_api_docs=None)
    development_app = create_app(config)

    assert development_app.docs_url == "/docs"
    assert development_app.redoc_url == "/redoc"
    assert development_app.openapi_url == "/openapi.json"


def test_expose_api_docs_can_be_forced_on_in_production():
    config = Settings(
        environment="production", secret_key="x" * 32, expose_api_docs=True
    )
    production_app = create_app(config)

    assert production_app.docs_url == "/docs"
    assert production_app.openapi_url == "/openapi.json"
