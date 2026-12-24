"""交付前审计修复回归测试。

覆盖：
- 数据库 URL 含空格/特殊字符的编码与 Alembic 不再双重转义 ``%``；
- 显式清空 OA 地址 / LLM 推理强度优先于 ``.env``，仅密钥类字段回落环境变量；
- 合规 RAG 按企业缓存 Embedding、LLM 并发核验结果正确落库；
- ``GET /system/database`` 只读不写变更审计日志、审计日志脱敏 OA 密钥；
- ``/health`` 返回进程级 ``boot_id``。
"""

from __future__ import annotations

import json
import runpy
import sys
import threading
import time
import types
from contextlib import nullcontext
from types import SimpleNamespace

import sqlalchemy
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.core import db_config
from app.core.config import settings
from app.db.init_db import BACKEND_ROOT
from app.main import PROCESS_BOOT_ID, app
from app.models import (
    AuditLog,
    Company,
    ComplianceResult,
    DocumentPage,
    OriginalFile,
    Project,
)
from app.services import compliance_service, llm, rule_service, system_service


# ------------------------------------------------------------------ 测试辅助


def _login(client: TestClient, account: str = "admin", password: str = "admin123") -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": account, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _make_project(db, name: str = "交付前审计项目") -> Project:
    project = Project(project_name=name)
    db.add(project)
    db.commit()
    return project


def _make_company(db, project: Project, name: str) -> Company:
    company = Company(project_id=project.id, company_name=name, sort_order=0)
    db.add(company)
    db.commit()
    return company


def _add_page(db, project: Project, company: Company, text: str) -> OriginalFile:
    original = OriginalFile(
        project_id=project.id,
        company_id=company.id,
        kind="bid",
        file_name="投标文件.pdf",
        file_type="pdf",
        storage_key=f"{project.id}/{company.id}-page-1",
        file_size=10,
        file_hash=f"hash-{project.id}-{company.id}",
    )
    db.add(original)
    db.flush()
    db.add(
        DocumentPage(
            original_file_id=original.id,
            page_index=1,
            page_text=text,
        )
    )
    db.commit()
    return original


def _create_llm_rule(db, project: Project, name: str):
    return compliance_service.create_rule(
        db,
        project,
        {
            "name": name,
            "category": "qualification",
            "check_kind": "llm_semantic",
            "keywords": ["营业执照"],
            "tender_requirement": f"{name}：投标人须提供营业执照。",
        },
    )


class _FakeLLMProvider:
    model = "fake-llm"
    reasoning_effort = ""

    def __init__(self, *, delay: float = 0.0):
        self.delay = delay
        self._lock = threading.Lock()
        self.calls: list[list[dict]] = []
        self.active = 0
        self.max_active = 0

    def chat_json(self, messages, max_tokens=None):
        with self._lock:
            self.calls.append(messages)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            return {
                "status": "pass",
                "summary": "并发通过",
                "reason": "投标文件已提供营业执照。",
                "page_index": 1,
                "quote": "营业执照",
            }
        finally:
            with self._lock:
                self.active -= 1


# ------------------------------------------------------------------ URL / Alembic


def test_database_url_uses_percent_encoding_for_spaces_and_special_chars():
    password = "pa ss@1:2#3%4"
    url = db_config.build_database_url(
        "postgresql", "db", 5432, "bid db", "us er", password
    )
    assert "%20" in url
    assert "pa+ss" not in url
    assert "bid%20db" in url
    assert "bid+db" not in url
    parsed = make_url(url)
    assert parsed.username == "us er"
    assert parsed.password == password


def test_alembic_env_passes_raw_url_without_double_escaping(monkeypatch):
    raw_url = "postgresql+psycopg2://us%40er:pa%20ss%401%25@db:5432/bid%20db"
    captured: dict = {}

    class _FakeConfig:
        config_file_name = None
        config_ini_section = "alembic"

        def get_main_option(self, name, default=None):
            if name == "sqlalchemy.url":
                return raw_url
            return default

        def get_section(self, name, default=None):
            return {"sqlalchemy.url": raw_url}

    class _FakeContext:
        config = _FakeConfig()

        def is_offline_mode(self):
            return captured.get("offline", False)

        def configure(self, **kwargs):
            captured["url"] = kwargs.get("url")

        def begin_transaction(self):
            return nullcontext()

        def run_migrations(self):
            pass

    fake_alembic = types.ModuleType("alembic")
    fake_alembic.context = _FakeContext()
    monkeypatch.setitem(sys.modules, "alembic", fake_alembic)

    class _FakeConnection:
        dialect = SimpleNamespace(name="sqlite")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeEngine:
        def connect(self):
            return _FakeConnection()

    def fake_engine_from_config(section, prefix="sqlalchemy.", **kwargs):
        captured["section_url"] = section["sqlalchemy.url"]
        return _FakeEngine()

    monkeypatch.setattr(sqlalchemy, "engine_from_config", fake_engine_from_config)

    env_path = BACKEND_ROOT / "alembic" / "env.py"

    captured["offline"] = True
    runpy.run_path(str(env_path), run_name="_alembic_env_offline")
    assert captured["url"] == raw_url
    assert "%%" not in captured["url"]

    captured["offline"] = False
    runpy.run_path(str(env_path), run_name="_alembic_env_online")
    assert captured["section_url"] == raw_url
    assert "%%" not in captured["section_url"]


# ------------------------------------------------------------------ 配置覆盖


def test_explicit_blank_oa_and_reasoning_override_env(db, monkeypatch):
    monkeypatch.setattr(settings, "oa_base_url", "http://env-oa.example")
    monkeypatch.setattr(settings, "oa_secret_key", "env-oa-secret")
    monkeypatch.setattr(settings, "llm_api_key", "env-llm-key")
    monkeypatch.setattr(settings, "llm_reasoning_effort", "max")

    rule_service.ensure_initial_version(db)
    db.commit()

    rule_service.create_version(
        db,
        "oa",
        {"oa_base_url": "", "oa_secret_key": ""},
        "清空页面 OA 配置",
        activate=True,
    )
    rule_service.create_version(
        db,
        "llm",
        {
            "llm_enabled": True,
            "llm_provider": "http",
            "llm_endpoint": "http://llm.local/v1/chat/completions",
            "llm_model": "test-model",
            "llm_api_key": "",
            "llm_reasoning_effort": "",
        },
        "清空推理强度",
        activate=True,
    )
    db.commit()

    oa_config = rule_service.active_oa_config(db)
    assert oa_config["oa_base_url"] == ""
    assert oa_config["oa_secret_key"] == "env-oa-secret"

    llm_config = rule_service.active_llm_config(db)
    assert llm_config["llm_reasoning_effort"] == ""
    assert llm_config["llm_api_key"] == "env-llm-key"
    provider = llm.build_llm_provider(llm_config)
    assert provider is not None
    assert provider.reasoning_effort == ""


# ------------------------------------------------------------------ RAG / 并发


def test_compliance_rag_embeds_company_fragments_once_and_reuses_cache(db, monkeypatch):
    project = _make_project(db, "Embedding 缓存项目")
    company = _make_company(db, project, "投标甲公司")
    _add_page(
        db,
        project,
        company,
        "本公司已提供营业执照。\n本公司已提供纳税证明。",
    )
    compliance_service.ensure_default_rules(db, project)
    rules = [
        _create_llm_rule(db, project, "营业执照核查一"),
        _create_llm_rule(db, project, "营业执照核查二"),
    ]
    rule_service.create_version(
        db,
        "semantic",
        {
            "semantic_enabled": True,
            "semantic_provider": "http",
            "semantic_endpoint": "http://embedding.local/v1/embeddings",
            "semantic_model": "test-embedding",
        },
        "启用 Embedding",
        activate=True,
    )
    db.commit()

    embedding_calls: list[list[str]] = []
    embed_lock = threading.Lock()

    class _FakeEmbeddingProvider:
        def __init__(self, *args, **kwargs):
            pass

        def embed(self, texts):
            items = list(texts)
            with embed_lock:
                embedding_calls.append(items)
            return [[1.0, 0.0] for _ in items]

    monkeypatch.setattr(
        compliance_service, "HttpEmbeddingProvider", _FakeEmbeddingProvider
    )
    fake_llm = _FakeLLMProvider()
    monkeypatch.setattr(
        compliance_service, "build_llm_provider", lambda *_a, **_kw: fake_llm
    )

    compliance_service.run_compliance_check(db, project, None)
    db.expire_all()

    # 1 次批量向量化企业正文片段 + 每条规则 1 次查询向量化
    assert len(embedding_calls) == 1 + len(rules)
    assert len(embedding_calls[0]) >= 2
    assert all(len(call) == 1 for call in embedding_calls[1:])
    for rule in rules:
        result = db.scalars(
            select(ComplianceResult).where(
                ComplianceResult.project_id == project.id,
                ComplianceResult.rule_id == rule.id,
                ComplianceResult.company_id == company.id,
            )
        ).first()
        assert result is not None
        assert result.auto_status == "pass"
        assert result.evidence_json["engine"] == "llm_rag"
        assert result.evidence_json["recall"] == "embedding"


def test_compliance_llm_verification_runs_concurrently_and_persists(db, monkeypatch):
    project = _make_project(db, "LLM 并发项目")
    companies = [
        _make_company(db, project, "投标甲公司"),
        _make_company(db, project, "投标乙公司"),
    ]
    for company in companies:
        _add_page(db, project, company, "本公司已提供营业执照及纳税证明。")
    compliance_service.ensure_default_rules(db, project)
    rules = [
        _create_llm_rule(db, project, "并发核查一"),
        _create_llm_rule(db, project, "并发核查二"),
    ]
    db.commit()

    fake_llm = _FakeLLMProvider(delay=0.15)
    monkeypatch.setattr(
        compliance_service, "build_llm_provider", lambda *_a, **_kw: fake_llm
    )

    compliance_service.run_compliance_check(db, project, None)
    db.expire_all()

    assert len(fake_llm.calls) == len(rules) * len(companies)
    assert fake_llm.max_active >= 2
    for rule in rules:
        for company in companies:
            result = db.scalars(
                select(ComplianceResult).where(
                    ComplianceResult.project_id == project.id,
                    ComplianceResult.rule_id == rule.id,
                    ComplianceResult.company_id == company.id,
                )
            ).first()
            assert result is not None
            assert result.auto_status == "pass"
            assert result.summary == "并发通过"
            assert result.evidence_json["engine"] == "llm_rag"


# ------------------------------------------------------------------ 审计 / 健康检查


def test_get_database_config_writes_no_change_audit_log(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_root", str(tmp_path))
    with TestClient(app) as client:
        headers = _login(client)
        response = client.get("/api/v1/system/database", headers=headers)
    assert response.status_code == 200, response.text
    assert "password" not in response.json()

    db.expire_all()
    count = db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == "system.database_update")
    )
    assert count == 0


def test_audit_log_payload_masks_oa_secret_key():
    record = SimpleNamespace(
        id="log-1",
        actor_id="u-1",
        actor_name="管理员",
        action="rule.update",
        entity_type="detection_rule_version",
        entity_id="oa",
        payload={
            "before": {"oa_secret_key": "old-secret"},
            "after": {"oa_secret_key": "new-secret"},
            "message": "更新 OA 配置",
        },
        created_at=None,
    )
    payload = system_service.log_payload(record)
    assert payload["before"]["oa_secret_key"] == system_service._SECRET_MASK
    assert payload["after"]["oa_secret_key"] == system_service._SECRET_MASK


def test_health_returns_process_boot_id():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["boot_id"] == PROCESS_BOOT_ID
    assert len(data["boot_id"]) >= 16
