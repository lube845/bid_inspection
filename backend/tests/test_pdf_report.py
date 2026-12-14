"""离线 PDF 核查报告导出的回归测试。"""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

from app.core.config import settings
from app.main import app
from app.models import AnalysisTask, Company, ComparisonEvidence, ComparisonPair, Project
from app.services import pdf_report


def _world(db, *, algorithm_version: str | None = None, description: str = "") -> AnalysisTask:
    project = Project(
        project_name="PDF 报告项目",
        project_code="PDF-001",
        description=description,
    )
    db.add(project)
    db.flush()
    company_a = Company(project_id=project.id, company_name="甲公司", sort_order=1)
    company_b = Company(project_id=project.id, company_name="乙公司", sort_order=2)
    db.add_all([company_a, company_b])
    db.flush()

    task = AnalysisTask(
        project_id=project.id,
        task_no=7,
        status="completed",
        analysis_config={"dimensions": ["text", "personnel", "price"], "thresholds": {}},
        company_snapshot={
            "companies": [
                {
                    "company_id": company_a.id,
                    "company_name": company_a.company_name,
                    "files": [],
                },
                {
                    "company_id": company_b.id,
                    "company_name": company_b.company_name,
                    "files": [],
                },
            ]
        },
        input_snapshot={"companies": [company_a.id, company_b.id], "documents": {}},
        algorithm_version=algorithm_version or settings.algorithm_version,
        finished_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
        progress={},
    )
    db.add(task)
    db.flush()

    pair = ComparisonPair(
        analysis_task_id=task.id,
        company_a_id=company_a.id,
        company_b_id=company_b.id,
        weighted_similarity=0.91,
        text_risk="high",
        personnel_risk="medium",
        price_risk="low",
        forensic_risk="none",
        overall_risk="high",
        risk_reasons=["文本高度相似"],
        status="completed",
    )
    db.add(pair)
    db.flush()
    db.add(
        ComparisonEvidence(
            project_id=project.id,
            analysis_task_id=task.id,
            comparison_pair_id=pair.id,
            evidence_type="text",
            evidence_subtype="text_duplicate",
            severity="high",
            summary="两家投标文件的施工组织设计段落高度重合",
            evidence_data={"matched_text": "施工组织设计应当遵循安全第一的原则。"},
            source_a={"file_name": "甲公司.pdf", "page_index": 3},
            source_b={"file_name": "乙公司.pdf", "page_index": 4},
            review_status="confirmed",
            is_current=True,
        )
    )
    db.commit()
    return task


def _login(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_build_report_returns_offline_pdf_with_watermark_and_pages(db):
    task = _world(db, description="用于验证分页与页码的说明。" * 120)
    project = db.get(Project, task.project_id)

    content, filename = pdf_report.build_report(db, project, task_id=task.id)

    assert content.startswith(b"%PDF-")
    assert filename.endswith(".pdf")
    assert "PDF 报告项目" in filename

    reader = PdfReader(BytesIO(content))
    # 长说明应产生多页，证明分页与每页页码绘制生效
    assert len(reader.pages) >= 2

    streams = [page.get_contents().get_data() for page in reader.pages]
    joined = b"\n".join(streams)
    # 浅灰（0.84）与 45° 旋转矩阵是水印的行为特征（reportlab 输出紧凑写法）
    assert b".84 .84 .84 rg" in joined
    assert b".707107" in joined


def test_build_report_raises_when_result_is_stale(db):
    task = _world(db, algorithm_version="legacy-algorithm-v1")
    project = db.get(Project, task.project_id)

    with pytest.raises(pdf_report.ReportStaleError):
        pdf_report.build_report(db, project, task_id=task.id)


def test_export_pdf_route_returns_pdf(db):
    task = _world(db)
    project = db.get(Project, task.project_id)

    with TestClient(app) as client:
        headers = _login(client)
        response = client.get(
            f"/api/v1/projects/{project.id}/export-pdf",
            params={"task_id": task.id},
            headers=headers,
        )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert "attachment" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF-")


def test_export_pdf_route_returns_409_when_stale(db):
    task = _world(db, algorithm_version="legacy-algorithm-v1")
    project = db.get(Project, task.project_id)

    with TestClient(app) as client:
        headers = _login(client)
        response = client.get(
            f"/api/v1/projects/{project.id}/export-pdf",
            params={"task_id": task.id},
            headers=headers,
        )

    assert response.status_code == 409
    assert "过期" in response.json()["detail"]
