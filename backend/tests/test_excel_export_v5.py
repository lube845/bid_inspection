"""Excel 导出融合：概览指标、组合明细 Sheet 与内部超链接。"""

from __future__ import annotations

from io import BytesIO

from openpyxl import load_workbook

from app.core.config import settings
from app.models import AnalysisTask, Company, ComparisonEvidence, ComparisonPair, Project
from app.models.enums import TaskStatus
from app.services import results_service, staleness


def test_export_contains_weighted_metrics_and_per_pair_sheet(db):
    project = Project(project_name="导出测试项目")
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
        analysis_config={"dimensions": ["text"]},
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
        weighted_similarity=0.75,
        max_similarity=0.9,
        matched_chars=120,
        text_risk="medium",
        overall_risk="medium",
        status="completed",
    )
    db.add(pair)
    db.commit()
    db.add(
        ComparisonEvidence(
            project_id=project.id,
            analysis_task_id=task.id,
            comparison_pair_id=pair.id,
            evidence_type="text",
            evidence_subtype="text_similarity",
            severity="none",
            summary="甲公司《a.pdf》与乙公司《b.pdf》存在 120 字相似文本",
            evidence_data={
                "local_ratio": 0.8,
                "local_similarity_percent": 80.0,
                "chunk_similarity": 0.62,
                "matched_chars": 120,
                "effective_chars": 100,
                "matched_text": "甲公司原文片段",
                "matched_text_b": "乙公司原文片段",
                "excluded_by_tender": False,
                "excluded_by_template": False,
                "low_information": False,
                "public_ratio": 0.2,
            },
            source_a={
                "company_name": "甲公司",
                "file_name": "a.pdf",
                "page_index": 2,
                "page_start": 2,
                "page_end": 3,
            },
            source_b={
                "company_name": "乙公司",
                "file_name": "b.pdf",
                "page_index": 5,
                "page_start": 5,
                "page_end": 5,
            },
            review_status="pending",
        )
    )
    db.commit()
    task.input_snapshot = staleness.project_snapshot(db, project.id)
    db.commit()

    content, filename = results_service.export_excel(db, project, task_id=task.id)
    assert filename.endswith(".xlsx")
    workbook = load_workbook(BytesIO(content))
    assert "投标人比对概览" in workbook.sheetnames
    overview = workbook["投标人比对概览"]
    assert overview["D2"].value == 0.75
    assert overview["E2"].value == 0.9
    assert overview["F2"].value == 120
    assert overview["B2"].hyperlink is not None
    detail_sheets = [name for name in workbook.sheetnames if "文本明细" in name]
    assert len(detail_sheets) == 1
    detail_name = detail_sheets[0]
    assert detail_name in overview["B2"].hyperlink.location
    detail = workbook[detail_name]
    assert "加权相似度 75.0%" in detail["A2"].value
    assert detail["F5"].value == 0.8
    assert detail["G5"].value == 0.62
    assert detail["L5"].value == "甲公司原文片段"
    assert detail["M5"].value == "乙公司原文片段"
