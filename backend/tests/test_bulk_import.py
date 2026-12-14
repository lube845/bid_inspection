"""压缩包一键批量建企导入的回归测试。"""

from __future__ import annotations

import io
import json
import zipfile

from fastapi.testclient import TestClient

from app.api.routes import files as files_route
from app.db.session import SessionLocal
from app.main import app
from app.models import Company, OriginalFile, Project
from app.services import bulk_import_service


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _login(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _create_project(client: TestClient, headers: dict) -> dict:
    response = client.post(
        "/api/v1/projects",
        json={"project_name": "批量导入项目", "project_code": "BULK-001"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_group_name_rules():
    assert bulk_import_service._company_name_for("甲公司/投标文件.pdf") == "甲公司"
    assert bulk_import_service._company_name_for("乙公司_投标.pdf") == "乙公司"
    assert bulk_import_service._company_name_for("丙公司-报价.pdf") == "丙公司"
    assert bulk_import_service._company_name_for("丁公司.pdf") == "丁公司"


def test_parse_mapping_validation():
    assert bulk_import_service.parse_mapping(None) == {}
    assert bulk_import_service.parse_mapping("null") == {}
    assert bulk_import_service.parse_mapping('{"甲": "甲集团", "乙": null}') == {
        "甲": "甲集团",
        "乙": None,
    }
    try:
        bulk_import_service.parse_mapping("[1, 2]")
    except bulk_import_service.BulkImportError as exc:
        assert "JSON 对象" in str(exc)
    else:  # pragma: no cover - 未抛错即失败
        raise AssertionError("非对象 mapping 应被拒绝")


def test_preview_lists_candidate_companies_without_writing(db):
    project = Project(project_name="预览项目")
    db.add(project)
    db.commit()

    archive = _zip_bytes(
        {
            "甲公司/投标文件.txt": "甲公司投标正文".encode(),
            "甲公司/报价说明.txt": "报价".encode(),
            "乙公司_投标.txt": "乙公司正文".encode(),
        }
    )

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            f"/api/v1/projects/{project.id}/bulk-import/preview",
            files={"file": ("bundle.zip", archive, "application/zip")},
            headers=headers,
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    companies = {item["company_name"]: item for item in payload["companies"]}
    assert set(companies) == {"甲公司", "乙公司"}
    assert companies["甲公司"]["exists"] is False
    assert {item["file_name"] for item in companies["甲公司"]["files"]} == {
        "投标文件.txt",
        "报价说明.txt",
    }
    assert payload["total_files"] == 3
    with SessionLocal() as verify:
        assert verify.query(Company).count() == 0


def test_bulk_import_creates_companies_and_files(db, monkeypatch):
    project = Project(project_name="导入项目")
    db.add(project)
    db.commit()

    enqueued: list[str] = []
    monkeypatch.setattr(files_route.dispatch, "enqueue_parse", enqueued.append)

    archive = _zip_bytes(
        {
            "甲公司/投标文件.txt": "甲公司投标正文".encode(),
            "甲公司/报价说明.txt": "报价".encode(),
            "乙公司_投标.txt": "乙公司正文".encode(),
        }
    )

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            f"/api/v1/projects/{project.id}/bulk-import",
            files={"file": ("bundle.zip", archive, "application/zip")},
            headers=headers,
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["created_companies"] == 2
    assert payload["reused_companies"] == 0
    assert payload["imported_files"] == 3
    assert len(payload["file_ids"]) == 3
    assert sorted(item["company_name"] for item in payload["companies"]) == [
        "乙公司",
        "甲公司",
    ]

    with SessionLocal() as verify:
        companies = {
            row.company_name: row
            for row in verify.query(Company)
            .filter(Company.project_id == project.id)
            .all()
        }
        assert set(companies) == {"甲公司", "乙公司"}
        rows = (
            verify.query(OriginalFile)
            .filter(OriginalFile.project_id == project.id)
            .all()
        )
        assert len(rows) == 3
        assert {row.company_id for row in rows} == {
            companies["甲公司"].id,
            companies["乙公司"].id,
        }
        assert all(row.kind == "bid" for row in rows)
    # 每份文件都要排队解析
    assert len(enqueued) == 3
    assert set(enqueued) == set(payload["file_ids"])


def test_bulk_import_mapping_skips_group_and_reuses_existing_company(db, monkeypatch):
    project = Project(project_name="复用项目")
    db.add(project)
    db.flush()
    existing = Company(project_id=project.id, company_name="甲公司")
    db.add(existing)
    db.commit()

    monkeypatch.setattr(files_route.dispatch, "enqueue_parse", lambda file_id: None)

    archive = _zip_bytes(
        {
            "甲公司/投标文件.txt": "甲".encode(),
            "乙公司/投标文件.txt": "乙".encode(),
        }
    )

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            f"/api/v1/projects/{project.id}/bulk-import",
            files={"file": ("bundle.zip", archive, "application/zip")},
            data={"mapping": json.dumps({"乙公司": None})},
            headers=headers,
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["created_companies"] == 0
    assert payload["reused_companies"] == 1
    assert payload["imported_files"] == 1
    assert payload["companies"][0]["company_id"] == existing.id
    assert any(item["company_name"] == "乙公司" for item in payload["skipped"])


def test_bulk_import_rejects_non_archive(db):
    project = Project(project_name="非法上传项目")
    db.add(project)
    db.commit()

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            f"/api/v1/projects/{project.id}/bulk-import/preview",
            files={"file": ("not-an-archive.txt", b"hello", "text/plain")},
            headers=headers,
        )

    assert response.status_code == 400
    assert "压缩包" in response.json()["detail"]
