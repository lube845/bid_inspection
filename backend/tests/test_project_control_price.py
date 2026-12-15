"""招标控制价：项目 CRUD / 清除 / 导出可见性的回归测试。"""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.core.config import settings
from app.models import (
    AnalysisTask,
    Company,
    ComparisonEvidence,
    ComparisonPair,
    Project,
)
from app.models.enums import TaskStatus
from app.services import staleness
from app.services.excel_export import export_excel


def _client() -> TestClient:
    from app.main import app

    return TestClient(app)


def _login(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_project_control_price_create_update_and_clear():
    with _client() as client:
        headers = _login(client)
        created = client.post(
            "/api/v1/projects",
            headers=headers,
            json={"project_name": "控制价测试项目", "control_price": 1234567.89},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        project_id = body["id"]
        assert body["control_price"] == 1234567.89

        fetched = client.get(f"/api/v1/projects/{project_id}", headers=headers)
        assert fetched.status_code == 200
        assert fetched.json()["control_price"] == 1234567.89

        patched = client.patch(
            f"/api/v1/projects/{project_id}",
            headers=headers,
            json={"control_price": 2000000.5},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["control_price"] == 2000000.5

        # 显式传 null 清除控制价
        cleared = client.patch(
            f"/api/v1/projects/{project_id}",
            headers=headers,
            json={"control_price": None},
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["control_price"] is None

        # 不传 control_price 时不应被清空
        client.patch(
            f"/api/v1/projects/{project_id}",
            headers=headers,
            json={"control_price": 880000},
        )
        renamed = client.patch(
            f"/api/v1/projects/{project_id}",
            headers=headers,
            json={"project_name": "控制价测试项目（改名）"},
        )
        assert renamed.json()["control_price"] == 880000.0

        bad = client.patch(
            f"/api/v1/projects/{project_id}",
            headers=headers,
            json={"control_price": -1},
        )
        assert bad.status_code == 422

        bad_create = client.post(
            "/api/v1/projects",
            headers=headers,
            json={"project_name": "负数控制价", "control_price": -0.01},
        )
        assert bad_create.status_code == 422


def test_excel_export_shows_control_price_and_over_control_status(db):
    project = Project(
        project_name="控制价导出项目",
        project_code="CTRL-EXPORT",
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
                    company_a.id: {"amount": 900000.0, "source_kind": "auto"},
                    company_b.id: {"amount": 1200000.0, "source_kind": "auto"},
                }
            },
        },
        company_snapshot={
            "companies": [
                {"company_id": company_a.id, "company_name": "甲公司"},
                {"company_id": company_b.id, "company_name": "乙公司"},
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
    evidence = ComparisonEvidence(
        project_id=project.id,
        analysis_task_id=task.id,
        evidence_type="price",
        evidence_subtype="price_outlier",
        severity="medium",
        summary="报价偏离",
        evidence_data={
            "rule_label": "报价异常",
            "quotes": [
                {
                    "company_name": "乙公司",
                    "amount": 1200000.0,
                    "amount_upper": "壹佰贰拾万元整",
                    "deviation_rate": 0.1,
                    "source": {"file_name": "b.xlsx", "page_index": 1},
                }
            ],
            "note": "原始备注",
        },
        source_a={"file_name": "b.xlsx"},
        review_status="pending",
        is_current=True,
    )
    db.add(evidence)
    db.commit()
    task.input_snapshot = staleness.project_snapshot(db, project.id)
    db.commit()

    content, _filename = export_excel(db, project, task_id=task.id)
    workbook = load_workbook(BytesIO(content))

    overview = workbook["投标人比对概览"]
    label_cell = next(
        cell for cell in overview["A"] if cell.value == "招标控制价（元）"
    )
    assert overview.cell(row=label_cell.row, column=2).value == 1000000.0
    # 状态块位于控制价行下方：表头 + 每家企业一行
    headers_row = label_cell.row + 2
    assert overview.cell(row=headers_row, column=4).value == "是否超控制价"
    statuses = {
        overview.cell(row=headers_row + index, column=1).value: overview.cell(
            row=headers_row + index, column=4
        ).value
        for index in (1, 2)
    }
    assert statuses["甲公司"] == "否"
    assert statuses["乙公司"] == "是"

    price_sheet = workbook["价格异常分析表"]
    row = [cell.value for cell in price_sheet[2]]
    assert "原始备注" in row[11]
    assert "控制价 1,000,000.00 元" in row[11]
    assert "超控制价 200,000.00 元" in row[11]
