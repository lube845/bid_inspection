"""安全与稳定性审计修复的回归测试。

覆盖：
- 单企业文件上传权限校验与 201 上传；
- 任务对比禁止跨项目 against 目标（IDOR）；
- 规则版本审计日志与历史日志的密钥脱敏；
- OCR / 语义连通性测试对脱敏占位符的已保存凭据回退；
- 存储 / OCR 端点 URL 凭据脱敏；
- 语义提供方退回空实现时不再重复构造。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.api.routes.files as files_routes
import app.api.routes.system as system_routes
from app.core.config import settings
from app.core.security import hash_password
from app.main import app
from app.models import AnalysisTask, AnalysisTaskLog, AuditLog, Project, User
from app.models.enums import TaskStatus
from app.services import (
    analysis_service,
    ocr,
    results_service,
    rule_service,
    semantic,
)


def _login(client, username="admin", password="admin123"):
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _create_user(client, headers, username, employee_no, password="pass1234"):
    response = client.post(
        "/api/v1/system/users",
        headers=headers,
        json={
            "username": username,
            "employee_no": employee_no,
            "password": password,
            "display_name": username,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _task(db, project, task_no, companies=None):
    task = AnalysisTask(
        project_id=project.id,
        task_no=task_no,
        status=TaskStatus.COMPLETED.value,
        analysis_config={
            "dimensions": ["text"],
            "rule_versions": {"text": {"version_no": task_no}},
            "thresholds": {},
        },
        company_snapshot={"companies": companies or []},
        algorithm_version="test",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


# ------------------------------------------------------------------ 1. 单企上传


def test_company_file_upload_returns_201_and_enforces_manage_permission(db, monkeypatch):
    parsed: list[str] = []
    monkeypatch.setattr(
        files_routes.dispatch, "enqueue_parse", lambda file_id: parsed.append(file_id)
    )

    with TestClient(app) as client:
        admin = _login(client)
        _create_user(client, admin, "upload_owner", "UP001")
        _create_user(client, admin, "upload_viewer", "UP002")
        _create_user(client, admin, "upload_outsider", "UP003")
        owner = _login(client, "UP001", "pass1234")
        viewer = _login(client, "UP002", "pass1234")
        outsider = _login(client, "UP003", "pass1234")

        project = client.post(
            "/api/v1/projects", headers=owner, json={"project_name": "上传权限测试"}
        )
        assert project.status_code == 201, project.text
        project_id = project.json()["id"]
        company = client.post(
            f"/api/v1/projects/{project_id}/companies",
            headers=owner,
            json={"company_name": "甲投标企业"},
        )
        assert company.status_code == 201, company.text
        company_id = company.json()["id"]
        shared = client.post(
            f"/api/v1/projects/{project_id}/permissions",
            headers=owner,
            json={"account": "UP002", "role": "viewer"},
        )
        assert shared.status_code == 201, shared.text

        upload = [("files", ("bid.txt", b"company bid content", "text/plain"))]
        ok = client.post(
            f"/api/v1/companies/{company_id}/files", headers=owner, files=upload
        )
        assert ok.status_code == 201, ok.text
        payload = ok.json()
        assert payload["items"][0]["file_name"] == "bid.txt"
        assert payload["items"][0]["company_id"] == company_id
        assert len(parsed) == 1

        # 有项目可见性但无管理权限：403
        forbidden = client.post(
            f"/api/v1/companies/{company_id}/files", headers=viewer, files=upload
        )
        assert forbidden.status_code == 403
        # 完全不可见的项目：404，不泄露企业是否存在
        hidden = client.post(
            f"/api/v1/companies/{company_id}/files", headers=outsider, files=upload
        )
        assert hidden.status_code == 404
        assert len(parsed) == 1


# ------------------------------------------------------------------ 2. 任务对比 IDOR


def test_task_diff_rejects_previous_task_from_another_project(db):
    owner_a = User(
        username="diff_owner_a",
        employee_no="DIF001",
        password_hash=hash_password("pass1234"),
        display_name="甲项目负责人",
        role="user",
    )
    owner_b = User(
        username="diff_owner_b",
        employee_no="DIF002",
        password_hash=hash_password("pass1234"),
        display_name="乙项目负责人",
        role="user",
    )
    db.add_all([owner_a, owner_b])
    db.commit()

    project_a = Project(project_name="项目 A", created_by=owner_a.id)
    project_b = Project(project_name="项目 B 机密", created_by=owner_b.id)
    db.add_all([project_a, project_b])
    db.commit()

    old_a = _task(db, project_a, 1)
    current_a = _task(db, project_a, 2)
    task_b = _task(
        db,
        project_b,
        1,
        companies=[
            {
                "company_id": "secret-company-b",
                "company_name": "项目 B 机密企业",
                "files": [],
            }
        ],
    )

    with pytest.raises(ValueError, match="对比目标分析任务不存在"):
        results_service.task_diff(db, project_a, current_a.id, task_b.id)

    with TestClient(app) as client:
        owner_a_headers = _login(client, "DIF001", "pass1234")
        admin_headers = _login(client)
        url = (
            f"/api/v1/projects/{project_a.id}/tasks/{current_a.id}/diff"
            f"?against={task_b.id}"
        )
        for headers in (owner_a_headers, admin_headers):
            response = client.get(url, headers=headers)
            assert response.status_code == 404, response.text
            assert "对比目标分析任务不存在" in response.json()["detail"]
            assert "项目 B 机密" not in response.text
            assert "secret-company-b" not in response.text

        # 同项目内显式指定 previous_task_id 仍可正常对比
        valid = client.get(
            f"/api/v1/projects/{project_a.id}/tasks/{current_a.id}/diff"
            f"?against={old_a.id}",
            headers=owner_a_headers,
        )
        assert valid.status_code == 200, valid.text
        assert valid.json()["previous"]["task_no"] == 1


# ------------------------------------------------------------------ 3. 审计日志脱敏


def test_rule_version_audit_and_logs_mask_secrets(db):
    ocr_key = "baidu-plaintext-api-key-001"
    ocr_secret = "baidu-plaintext-secret-key-002"
    semantic_key = "semantic-plaintext-api-key-003"

    with TestClient(app) as client:
        headers = _login(client)
        created_ocr = client.post(
            "/api/v1/system/rules/versions",
            headers=headers,
            json={
                "dimension": "ocr",
                "params": {
                    "baidu_api_key": ocr_key,
                    "baidu_secret_key": ocr_secret,
                },
                "change_reason": "保存百度 OCR 凭据",
            },
        )
        assert created_ocr.status_code == 201, created_ocr.text
        ocr_id = created_ocr.json()["id"]
        activated_ocr = client.post(
            f"/api/v1/system/rules/versions/{ocr_id}/activate",
            headers=headers,
            json={"confirmed": True},
        )
        assert activated_ocr.status_code == 200, activated_ocr.text

        created_semantic = client.post(
            "/api/v1/system/rules/versions",
            headers=headers,
            json={
                "dimension": "semantic",
                "params": {
                    "semantic_api_key": semantic_key,
                    "semantic_endpoint": "http://embedding.internal/v1/embeddings",
                    "semantic_model": "bge-m3",
                },
                "change_reason": "保存语义查重凭据",
            },
        )
        assert created_semantic.status_code == 201, created_semantic.text
        semantic_id = created_semantic.json()["id"]
        activated_semantic = client.post(
            f"/api/v1/system/rules/versions/{semantic_id}/activate",
            headers=headers,
            json={"confirmed": True},
        )
        assert activated_semantic.status_code == 200, activated_semantic.text

        logs = client.get(
            "/api/v1/system/logs?entity_type=detection_rule_version&page_size=200",
            headers=headers,
        )
        assert logs.status_code == 200, logs.text
        log_body = logs.text

    db.expire_all()
    audits = list(
        db.scalars(select(AuditLog).where(AuditLog.entity_type == "detection_rule_version"))
    )
    assert len(audits) >= 4
    serialized = json.dumps([entry.payload for entry in audits], ensure_ascii=False)
    for secret in (ocr_key, ocr_secret, semantic_key):
        assert secret not in serialized
        assert secret not in log_body
    assert any(
        (entry.payload.get("after") or {}).get("baidu_api_key")
        == rule_service.SECRET_MASK
        for entry in audits
    )
    assert any(
        (entry.payload.get("after") or {}).get("semantic_api_key")
        == rule_service.SECRET_MASK
        for entry in audits
    )
    # API 回传的审计日志同样必须是脱敏值
    items = logs.json()["items"]
    assert any(
        (item.get("after") or {}).get("baidu_api_key") == rule_service.SECRET_MASK
        for item in items
    )


def test_logs_fallback_masks_legacy_plaintext_secrets(db):
    legacy_secrets = ("legacy-ak", "legacy-sem", "legacy-sk", "legacy-token", "legacy-nested-sem")
    db.add(
        AuditLog(
            action="rule.update",
            entity_type="detection_rule_version",
            entity_id="hist-rule",
            actor_name="system",
            payload={
                "result": "success",
                "source": "web",
                "before": {
                    "baidu_api_key": legacy_secrets[0],
                    "semantic_api_key": legacy_secrets[1],
                },
                "after": {
                    "baidu_secret_key": legacy_secrets[2],
                    "ocr_api_token": legacy_secrets[3],
                    "nested": {"semantic_api_key": legacy_secrets[4]},
                },
            },
        )
    )
    db.commit()

    with TestClient(app) as client:
        headers = _login(client)
        response = client.get(
            "/api/v1/system/logs?entity_type=detection_rule_version", headers=headers
        )
    assert response.status_code == 200, response.text
    for secret in legacy_secrets:
        assert secret not in response.text
    item = response.json()["items"][0]
    assert item["before"] == {
        "baidu_api_key": rule_service.SECRET_MASK,
        "semantic_api_key": rule_service.SECRET_MASK,
    }
    assert item["after"]["baidu_secret_key"] == rule_service.SECRET_MASK
    assert item["after"]["ocr_api_token"] == rule_service.SECRET_MASK
    assert item["after"]["nested"] == {
        "semantic_api_key": rule_service.SECRET_MASK
    }


# ------------------------------------------------------------------ 4. OCR/语义连接测试回退凭据


def test_ocr_connection_test_falls_back_to_saved_credentials_for_mask(db, monkeypatch):
    saved_ak = "saved-baidu-ak"
    saved_sk = "saved-baidu-sk"
    rule_service.ensure_initial_version(db)
    db.commit()
    rule_service.create_version(
        db,
        "ocr",
        {"baidu_api_key": saved_ak, "baidu_secret_key": saved_sk},
        "保存 OCR 凭据",
        activate=True,
    )
    db.commit()

    calls: list[dict] = []

    def fake_fetch(api_key, secret_key, timeout=30, force=False):
        calls.append(
            {
                "api_key": api_key,
                "secret_key": secret_key,
                "timeout": timeout,
                "force": force,
            }
        )
        return "token-abcdefghijklmnop"

    monkeypatch.setattr(ocr, "fetch_access_token", fake_fetch)
    with TestClient(app) as client:
        headers = _login(client)
        for body in (
            {"api_key": rule_service.SECRET_MASK, "secret_key": rule_service.SECRET_MASK},
            {"api_key": "", "secret_key": ""},
        ):
            response = client.post(
                "/api/v1/system/ocr/test", headers=headers, json=body
            )
            assert response.status_code == 200, response.text
            assert response.json()["ok"] is True
    assert len(calls) == 2
    assert all(call["api_key"] == saved_ak for call in calls)
    assert all(call["secret_key"] == saved_sk for call in calls)


def test_semantic_connection_test_falls_back_to_saved_api_key_for_mask(db, monkeypatch):
    saved_key = "saved-semantic-key"
    rule_service.ensure_initial_version(db)
    db.commit()
    rule_service.create_version(
        db,
        "semantic",
        {
            "semantic_enabled": True,
            "semantic_provider": "http",
            "semantic_endpoint": "http://embedding.internal/v1/embeddings",
            "semantic_model": "bge-m3",
            "semantic_api_key": saved_key,
        },
        "保存语义查重配置",
        activate=True,
    )
    db.commit()

    captured: dict = {}

    class _FakeResponse:
        def __init__(self, payload: dict):
            self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse(
            {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]}
        )

    monkeypatch.setattr(semantic.urllib.request, "urlopen", fake_urlopen)
    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            "/api/v1/system/semantic/test",
            headers=headers,
            json={"api_key": rule_service.SECRET_MASK},
        )
    assert response.status_code == 200, response.text
    request = captured["request"]
    assert request.full_url == "http://embedding.internal/v1/embeddings"
    assert request.get_header("Authorization") == f"Bearer {saved_key}"


# ------------------------------------------------------------------ 5. 端点 URL 脱敏


def test_storage_test_endpoint_masks_credentials_in_endpoint(monkeypatch):
    class _FakeS3Storage:
        bucket = "bid-bucket"
        endpoint_url = "https://storage-user:storage-pass@minio.local:9000"

        def check_connection(self):
            return None

    monkeypatch.setattr(settings, "storage_backend", "s3")
    monkeypatch.setattr(settings, "s3_bucket", "bid-bucket")
    monkeypatch.setattr(system_routes, "get_storage", lambda: _FakeS3Storage())
    with TestClient(app) as client:
        headers = _login(client)
        response = client.post("/api/v1/system/storage/test", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["endpoint"] == "https://minio.local:9000"
    assert "storage-user:storage-pass" not in response.text
    assert "storage-pass" not in response.text


def test_ocr_http_test_endpoint_masks_credentials_in_endpoint(db):
    rule_service.ensure_initial_version(db)
    db.commit()
    rule_service.create_version(
        db,
        "ocr",
        {
            "ocr_enabled": True,
            "ocr_provider": "http",
            "ocr_endpoint": "https://ocr-user:ocr-pass@ocr.internal:8080/ocr",
        },
        "启用外部 OCR",
        activate=True,
    )
    db.commit()
    with TestClient(app) as client:
        headers = _login(client)
        response = client.post("/api/v1/system/ocr/test", headers=headers, json={})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert "https://ocr.internal:8080/ocr" in payload["message"]
    assert "ocr-user:ocr-pass" not in response.text
    assert "ocr-pass" not in response.text


# ------------------------------------------------------------------ 6. 语义退回空实现不重复构造


def test_prepare_semantic_engine_disables_engine_when_provider_falls_back(db, monkeypatch):
    rule_service.ensure_initial_version(db)
    db.commit()
    rule_service.create_version(
        db,
        "semantic",
        {
            "semantic_enabled": True,
            "semantic_provider": "http",
            "semantic_endpoint": "http://embedding.internal/v1/embeddings",
            "semantic_model": "bge-m3",
            "semantic_api_key": "key",
        },
        "启用语义查重",
        activate=True,
    )
    db.commit()
    project = Project(project_name="语义降级测试")
    db.add(project)
    db.commit()
    task = _task(db, project, 1)

    calls: list[dict] = []

    def fake_build(config):
        calls.append(dict(config))
        return semantic.NullSemanticProvider()

    monkeypatch.setattr(analysis_service, "build_semantic_provider", fake_build)
    config, provider = analysis_service._prepare_semantic_engine(db, task, ["text"])
    db.commit()

    assert len(calls) == 1
    assert provider is None
    assert config["semantic_enabled"] is False
    warnings = list(
        db.scalars(
            select(AnalysisTaskLog).where(
                AnalysisTaskLog.task_id == task.id,
                AnalysisTaskLog.level == "warning",
            )
        )
    )
    assert len(warnings) == 1
    assert "语义查重已启用但提供方不可用" in warnings[0].message
