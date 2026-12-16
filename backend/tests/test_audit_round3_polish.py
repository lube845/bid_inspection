"""第三轮审计小问题回归：企业数上限配置化与 Excel 概览控制价区清洗/空行。"""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.core.config import settings
from app.main import app
from app.models import AnalysisTask, Company, ComparisonPair, Project
from app.models.enums import TaskStatus
from app.services import project_service, staleness
from app.services.excel_export import export_excel


def _login(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_company_limit_uses_settings(db, monkeypatch):
    monkeypatch.setattr(settings, "max_companies_per_project", 7)
    project = Project(project_name="上限配置项目", status="pending")
    db.add(project)
    db.commit()

    stats = project_service.project_stats(db, project)
    assert stats["company_limit"] == 7

    with TestClient(app) as client:
        headers = _login(client)
        created = client.post(
            "/api/v1/projects",
            json={"project_name": "上限接口项目", "project_code": "LIMIT-CFG"},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        listed = client.get(
            f"/api/v1/projects/{created.json()['id']}/companies", headers=headers
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["limit"] == 7


def test_excel_control_price_block_sanitizes_and_skips_blank_rows(db):
    project = Project(
        project_name="控制价清洗项目",
        project_code="CTRL-SANITIZE",
        control_price=Decimal("1000000.00"),
    )
    db.add(project)
    db.commit()
    company_a = Company(project_id=project.id, company_name="甲公司", sort_order=0)
    company_b = Company(project_id=project.id, company_name="乙公司", sort_order=1)
    db.add_all([company_a, company_b])
    db.commit()
    task = AnalysisTask(
        project_id=project.id,
        task_no=1,
        status=TaskStatus.COMPLETED.value,
        analysis_config={
            "dimensions": ["price"],
            "price_snapshot": {
                "entries": {
                    # 甲公司未报价：控制价对比区应跳过它，且不留下空白行
                    company_a.id: {"amount": None, "source_kind": "auto"},
                    company_b.id: {"amount": 1200000.0, "source_kind": "auto"},
                }
            },
        },
        company_snapshot={
            "companies": [
                {"company_id": company_a.id, "company_name": "甲公司"},
                {"company_id": company_b.id, "company_name": "=乙\x00公司"},
            ]
        },
        algorithm_version=settings.algorithm_version,
        progress={},
    )
    db.add(task)
    db.commit()
    pair = ComparisonPair(
        analysis_task_id=task.id,
        company_a_id=company_a.id,
        company_b_id=company_b.id,
        weighted_similarity=0.1,
        overall_risk="low",
        status="completed",
    )
    db.add(pair)
    db.commit()
    task.input_snapshot = staleness.project_snapshot(db, project.id)
    db.commit()

    content, _filename = export_excel(db, project, task_id=task.id)
    workbook = load_workbook(BytesIO(content))
    overview = workbook["投标人比对概览"]
    label_cell = next(
        cell for cell in overview["A"] if cell.value == "招标控制价（元）"
    )
    headers_row = label_cell.row + 2
    first_row = headers_row + 1

    assert overview.cell(row=first_row, column=1).value == "'=乙公司"
    assert overview.cell(row=first_row, column=2).value == 1200000.0
    assert overview.cell(row=first_row, column=3).value == 200000.0
    assert overview.cell(row=first_row, column=4).value == "是"
    # 未报价企业被跳过后，不应在第 2 行留下空白行
    assert all(
        overview.cell(row=first_row + 1, column=column).value is None
        for column in range(1, 5)
    )
