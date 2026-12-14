"""P1 专家复核体验：Word 报告、关系图谱与 PDF 原件预览。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from docx import Document as DocxDocument
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.models import (
    AnalysisTask,
    Company,
    ComparisonEvidence,
    ComparisonPair,
    OriginalFile,
    Project,
    ReviewRecord,
)
from app.models.enums import TaskStatus
from app.services import docx_report, risk_graph, staleness


def _seed_project(db):
    project = Project(
        project_name="某市公共资源交易围标线索核查",
        project_code="TEST-2026-001",
        description="用于 P1 复核体验测试",
    )
    db.add(project)
    db.commit()
    company_a = Company(project_id=project.id, company_name="甲公司", sort_order=0)
    company_b = Company(project_id=project.id, company_name="乙公司", sort_order=1)
    db.add_all([company_a, company_b])
    db.commit()
    task = AnalysisTask(
        project_id=project.id,
        task_no=3,
        status=TaskStatus.COMPLETED.value,
        analysis_config={"dimensions": ["text", "personnel", "price"]},
        company_snapshot={
            "companies": [
                {"company_id": company_a.id, "company_name": "甲公司"},
                {"company_id": company_b.id, "company_name": "乙公司"},
            ]
        },
        algorithm_version=settings.algorithm_version,
    )
    db.add(task)
    db.commit()
    pair = ComparisonPair(
        analysis_task_id=task.id,
        company_a_id=company_a.id,
        company_b_id=company_b.id,
        weighted_similarity=0.86,
        max_similarity=0.94,
        matched_chars=880,
        text_risk="high",
        personnel_risk="medium",
        price_risk="none",
        forensic_risk="low",
        overall_risk="high",
        risk_reasons=["正文存在 880 字高度相似", "项目经理姓名重复"],
        status="completed",
    )
    db.add(pair)
    db.commit()
    evidence = ComparisonEvidence(
        project_id=project.id,
        analysis_task_id=task.id,
        comparison_pair_id=pair.id,
        evidence_type="text",
        evidence_subtype="text_similarity",
        severity="high",
        summary="甲公司《技术标.pdf》与乙公司《技术方案.pdf》存在 880 字高度相似",
        evidence_data={
            "matched_chars": 880,
            "matched_text": "本项目施工组织设计采用……（甲侧原文）",
            "matched_text_b": "本项目施工组织设计采用……（乙侧原文）",
        },
        source_a={
            "company_name": "甲公司",
            "file_name": "技术标.pdf",
            "page_index": 12,
            "page_start": 12,
            "page_end": 13,
            "section_path": "第三章 施工组织设计",
        },
        source_b={
            "company_name": "乙公司",
            "file_name": "技术方案.pdf",
            "page_index": 8,
            "page_start": 8,
            "page_end": 8,
            "section_path": "第三章 施工组织设计",
        },
        review_status="confirmed",
    )
    db.add(evidence)
    db.commit()
    db.add(
        ReviewRecord(
            evidence_id=evidence.id,
            reviewer_id=None,
            reviewer_name="王复核",
            old_status="pending",
            new_status="confirmed",
            comment="已核对原件，确认高度雷同",
        )
    )
    task.input_snapshot = staleness.project_snapshot(db, project.id)
    db.commit()
    db.refresh(task)
    db.refresh(pair)
    db.refresh(evidence)
    return project, task, pair, evidence


def _report_text(content: bytes) -> str:
    document = DocxDocument(BytesIO(content))
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
    return "\n".join(parts)


def _login(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _write_storage_file(file_id: str, suffix: str, content: bytes) -> str:
    key = f"tests/{file_id}.{suffix}"
    path = Path(settings.storage_root) / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return key


def test_docx_report_roundtrip_contains_overview_evidence_and_signature(db):
    project, task, pair, evidence = _seed_project(db)

    content, filename = docx_report.build_report(db, project, task_id=task.id)
    assert filename.endswith(".docx")
    assert "正式核查报告" in filename
    assert content[:2] == b"PK"  # 合法的 OOXML（zip）文件

    text = _report_text(content)
    assert "投标文件围标串标疑似线索核查报告" in text
    assert project.project_name in text
    assert "一、项目概况" in text
    assert "二、综合风险总览" in text
    assert "甲公司" in text and "乙公司" in text
    assert "86.0%" in text
    assert "TEXT-0001" in text
    assert evidence.summary in text
    assert "已核对原件，确认高度雷同" in text
    assert "王复核" in text
    assert "核查人（签字）" in text
    assert "复核人（签字）" in text
    assert "结论意见：" in text


def test_docx_export_endpoint_supports_bearer_and_scoped_ticket(db):
    project, task, pair, _evidence = _seed_project(db)
    with TestClient(app) as client:
        headers = _login(client)
        response = client.get(
            f"/api/v1/projects/{project.id}/export-docx?task_id={task.id}",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.content[:2] == b"PK"
        assert "wordprocessingml.document" in response.headers["content-type"]
        assert "attachment" in response.headers["content-disposition"]

        ticket_response = client.post(
            f"/api/v1/projects/{project.id}/export-docx/ticket", headers=headers
        )
        assert ticket_response.status_code == 200
        ticket = ticket_response.json()["ticket"]
        # 票据下载不依赖 Authorization，供浏览器原生下载/新窗口使用
        ticket_download = client.get(
            f"/api/v1/projects/{project.id}/export-docx?task_id={task.id}&ticket={ticket}"
        )
        assert ticket_download.status_code == 200
        assert ticket_download.content[:2] == b"PK"

        # 清掉登录 Cookie，确保这里验证的是票据本身而不是 Cookie 认证
        client.cookies.clear()
        invalid = client.get(
            f"/api/v1/projects/{project.id}/export-docx?ticket=not-a-ticket"
        )
        assert invalid.status_code == 401


def test_docx_export_rejects_stale_result(db):
    project, task, _pair, _evidence = _seed_project(db)
    task.algorithm_version = "legacy-0"
    db.commit()
    with TestClient(app) as client:
        headers = _login(client)
        response = client.get(
            f"/api/v1/projects/{project.id}/export-docx?task_id={task.id}",
            headers=headers,
        )
        assert response.status_code == 400
        assert "过期" in response.json()["detail"]


def test_risk_graph_returns_nodes_edges_and_clusters(db):
    project, task, pair, _evidence = _seed_project(db)

    graph = risk_graph.build(db, project, task.id)
    assert graph["task"]["id"] == task.id
    assert {node["name"] for node in graph["nodes"]} == {"甲公司", "乙公司"}
    for node in graph["nodes"]:
        assert {"company_id", "name", "max_risk", "evidence_count", "cluster_id"} <= set(node)
    assert len(graph["edges"]) == 1
    edge = graph["edges"][0]
    assert edge["pair_id"] == pair.id
    assert {"source", "target", "overall_risk", "weighted_similarity", "text_risk",
            "personnel_risk", "price_risk", "forensic_risk", "evidence_counts", "summary"} <= set(edge)
    assert edge["overall_risk"] == "high"
    assert edge["evidence_counts"]["text"] == 1
    assert graph["clusters"] and graph["clusters"][0]["company_ids"] == sorted(
        [pair.company_a_id, pair.company_b_id]
    )

    with TestClient(app) as client:
        headers = _login(client)
        response = client.get(
            f"/api/v1/projects/{project.id}/risk-graph?task_id={task.id}", headers=headers
        )
        assert response.status_code == 200
        payload = response.json()
        assert len(payload["nodes"]) == 2
        assert len(payload["edges"]) == 1
        assert payload["clusters"][0]["name"] == "疑似团伙 1"

        # 清掉登录 Cookie，验证未认证请求会被拒绝
        client.cookies.clear()
        assert client.get(f"/api/v1/projects/{project.id}/risk-graph").status_code == 401
        assert client.get("/api/v1/projects/not-found/risk-graph", headers=headers).status_code == 404


def test_pdf_preview_uses_file_ticket_and_inline_headers(db):
    project, _task, _pair, _evidence = _seed_project(db)
    pdf = OriginalFile(
        project_id=project.id,
        company_id=None,
        kind="bid",
        file_name="技术标.pdf",
        file_type="pdf",
        storage_key="",
        file_size=8,
    )
    docx = OriginalFile(
        project_id=project.id,
        company_id=None,
        kind="bid",
        file_name="技术标.docx",
        file_type="docx",
        storage_key="",
        file_size=8,
    )
    db.add_all([pdf, docx])
    db.commit()
    pdf.storage_key = _write_storage_file(pdf.id, "pdf", b"%PDF-1.4")
    docx.storage_key = _write_storage_file(docx.id, "docx", b"PK\x03\x04")
    db.commit()

    with TestClient(app) as client:
        headers = _login(client)
        pdf_ticket = client.post(f"/api/v1/files/{pdf.id}/ticket", headers=headers).json()["ticket"]
        preview = client.get(f"/api/v1/files/{pdf.id}/preview?ticket={pdf_ticket}")
        assert preview.status_code == 200
        assert preview.headers["content-type"].startswith("application/pdf")
        assert preview.headers["content-disposition"] == "inline"
        assert preview.content == b"%PDF-1.4"

        docx_ticket = client.post(f"/api/v1/files/{docx.id}/ticket", headers=headers).json()["ticket"]
        refused = client.get(f"/api/v1/files/{docx.id}/preview?ticket={docx_ticket}")
        assert refused.status_code == 400
        assert "仅 PDF" in refused.json()["detail"]

        # 票据用途绑定：导出票据不能拿来预览文件
        export_ticket = client.post(
            f"/api/v1/projects/{project.id}/export-docx/ticket", headers=headers
        ).json()["ticket"]
        # 清掉登录 Cookie，确保验证的是票据用途而不是 Cookie 认证
        client.cookies.clear()
        wrong_purpose = client.get(f"/api/v1/files/{pdf.id}/preview?ticket={export_ticket}")
        assert wrong_purpose.status_code == 401

        assert client.get(f"/api/v1/files/{pdf.id}/preview").status_code == 401
