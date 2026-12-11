"""结果过期检测与导出拦截。"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.models import AnalysisTask, Company, DocumentPage, OriginalFile, Project
from app.models.enums import TaskStatus
from app.services import results_service, staleness


def _make_project(db, *, page_text: str = "招标文件正文内容" * 20):
    project = Project(project_name="过期检测项目")
    db.add(project)
    db.commit()
    company = Company(project_id=project.id, company_name="甲公司", sort_order=0)
    db.add(company)
    db.commit()
    file = OriginalFile(
        project_id=project.id,
        company_id=company.id,
        kind="bid",
        file_name="投标文件.pdf",
        file_type="pdf",
        storage_key="k1",
        file_size=100,
        version=1,
        page_count=1,
        parse_status="success",
        is_active=True,
    )
    db.add(file)
    db.commit()
    db.add(
        DocumentPage(
            original_file_id=file.id,
            page_index=1,
            page_text=page_text,
            parse_status="success",
        )
    )
    db.commit()
    task = AnalysisTask(
        project_id=project.id,
        task_no=1,
        status=TaskStatus.COMPLETED.value,
        analysis_config={"dimensions": ["text"]},
        company_snapshot={"companies": [{"company_id": company.id, "company_name": "甲公司"}]},
        algorithm_version=settings.algorithm_version,
        input_snapshot=staleness.project_snapshot(db, project.id),
    )
    db.add(task)
    db.commit()
    return project, company, file, task


def test_fresh_result_has_no_stale_reason(db):
    _, _, _, task = _make_project(db)
    assert staleness.stale_reasons(db, task) == []
    assert staleness.is_stale(db, task) is False


def test_added_company_marks_result_stale(db):
    project, _, _, task = _make_project(db)
    db.add(Company(project_id=project.id, company_name="乙公司", sort_order=1))
    db.commit()
    reasons = staleness.stale_reasons(db, task)
    assert any("新增" in reason and "公司" in reason for reason in reasons)


def test_added_file_marks_result_stale(db):
    project, company, _, task = _make_project(db)
    db.add(
        OriginalFile(
            project_id=project.id,
            company_id=company.id,
            kind="bid",
            file_name="补充材料.pdf",
            file_type="pdf",
            storage_key="k2",
            file_size=100,
            version=1,
            page_count=0,
            parse_status="success",
            is_active=True,
        )
    )
    db.commit()
    assert any("新增" in reason and "文件" in reason for reason in staleness.stale_reasons(db, task))


def test_reparsed_content_change_marks_result_stale(db):
    project, company, file, task = _make_project(db)
    page = file.pages[0]
    page.page_text = "重新解析后完全不同的正文" * 5
    db.commit()
    reasons = staleness.stale_reasons(db, task)
    assert any("重新解析" in reason for reason in reasons)


def test_algorithm_version_change_marks_result_stale(db, monkeypatch):
    _, _, _, task = _make_project(db)
    monkeypatch.setattr(settings, "algorithm_version", "another-version")
    reasons = staleness.stale_reasons(db, task)
    assert any("算法已升级" in reason for reason in reasons)


def test_export_is_blocked_for_stale_task(db):
    project, _, file, task = _make_project(db)
    page = file.pages[0]
    page.page_text = "内容变化" * 10
    db.commit()
    with pytest.raises(ValueError, match="已过期"):
        results_service.export_excel(db, project, task_id=task.id)
