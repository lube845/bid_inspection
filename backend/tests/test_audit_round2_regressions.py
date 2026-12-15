"""第二轮深度审计 8 项问题的回归测试。"""

from __future__ import annotations

import io
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.core.config import settings
from app.main import app
from app.models import (
    AnalysisTask,
    Company,
    ComparisonEvidence,
    ComparisonPair,
    Project,
)
from app.models.base import utcnow
from app.models.enums import FileParseStatus, TaskStatus
from app.services import (
    archive,
    company_price_service,
    pdf_report,
    quote_service,
    staleness,
    task_recovery,
)
from app.services.excel_export import export_excel

# --------------------------------------------------------------------------- 工具


def _login(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _world(db, evidences: list[ComparisonEvidence]):
    project = Project(project_name="审计回归项目", project_code="AUDIT-R2")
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
        analysis_config={"dimensions": ["price"]},
        company_snapshot={
            "companies": [
                {"company_id": company_a.id, "company_name": "甲公司"},
                {"company_id": company_b.id, "company_name": "乙公司"},
            ]
        },
        algorithm_version=settings.algorithm_version,
        finished_at=utcnow(),
        progress={},
    )
    db.add(task)
    db.commit()
    pair = ComparisonPair(
        analysis_task_id=task.id,
        company_a_id=company_a.id,
        company_b_id=company_b.id,
        weighted_similarity=0.5,
        overall_risk="high",
        status="completed",
    )
    db.add(pair)
    db.commit()
    for evidence in evidences:
        evidence.project_id = project.id
        evidence.analysis_task_id = task.id
        db.add(evidence)
    db.commit()
    task.input_snapshot = staleness.project_snapshot(db, project.id)
    db.commit()
    return project, task, pair, company_a, company_b


# --------------------------------------------------------------------------- 1


def test_excel_export_includes_proportional_items_and_total_sum_mismatch(db):
    proportional = ComparisonEvidence(
        evidence_type="price",
        evidence_subtype="line_item_proportional",
        severity="high",
        summary="整表按 1.1 倍缩放",
        evidence_data={
            "rule": "line_item_proportional",
            "rule_label": "清单等比例系数浮动",
            "ratio_median": 1.1,
            "matched_count": 6,
            "shared_count": 6,
            "matched_ratio": 1.0,
            "tolerance": 0.01,
            "items": [
                {
                    "name": "土方开挖",
                    "ratio": 1.1,
                    "matched": True,
                    "unit_price_a": 10.0,
                    "unit_price_b": 11.0,
                }
            ],
            "note": "等比例系数浮动说明",
        },
        source_a={"file_name": "a.xlsx"},
        source_b={"file_name": "b.xlsx"},
        review_status="pending",
        is_current=True,
    )
    total_sum = ComparisonEvidence(
        evidence_type="price",
        evidence_subtype="total_sum_mismatch",
        severity="low",
        summary="申报总价与分项汇总不一致",
        evidence_data={
            "rule": "total_sum_mismatch",
            "rule_label": "分项合价与总价不一致（质量提示）",
            "metrics": {
                "declared_total": 1000.0,
                "item_sum": 800.0,
                "difference": 200.0,
                "deviation_ratio": 0.2,
                "tolerance": 0.02,
            },
            "note": "需人工核对",
            "quality_only": True,
        },
        source_a={
            "company_name": "甲公司",
            "file_name": "a.xlsx",
            "sheet_name": "报价单",
        },
        review_status="pending",
        is_current=True,
    )
    project, task, _pair, _a, _b = _world(db, [proportional, total_sum])

    content, _filename = export_excel(db, project, task_id=task.id)
    workbook = load_workbook(io.BytesIO(content))

    assert "逐项单价对比表" in workbook.sheetnames
    line_sheet = workbook["逐项单价对比表"]
    row = [cell.value for cell in line_sheet[2]]
    assert row[2] == "土方开挖"
    assert row[3] == 10.0 and row[4] == 11.0
    assert row[5] == pytest.approx(10.0)
    assert row[6] == "同系数"
    assert "推算系数 1.1000" in row[11]
    assert "命中 6/6" in row[11]

    price_sheet = workbook["价格异常分析表"]
    rows = [[cell.value for cell in line] for line in price_sheet.iter_rows(min_row=2)]
    mismatch_rows = [r for r in rows if r[8] == "分项合价与总价不一致（质量提示）"]
    assert len(mismatch_rows) == 1
    assert mismatch_rows[0][2] == "甲公司"
    assert mismatch_rows[0][3] == 1000.0
    assert "分项汇总 800.00 元" in mismatch_rows[0][11]


# --------------------------------------------------------------------------- 2


def test_excel_export_sanitizes_control_chars_and_truncates_cells(db):
    long_text = "长" * 40000
    dirty = ComparisonEvidence(
        evidence_type="price",
        evidence_subtype="price_outlier",
        severity="medium",
        summary="含控制字符",
        evidence_data={
            "rule": "price_outlier",
            "rule_label": "报价异常",
            "mean": 1000.0,
            "quotes": [
                {
                    "company_name": "\x00=SUM(1)\x0b",
                    "amount": 1000.0,
                    "amount_upper": "壹仟元整",
                    "deviation_rate": 0.1,
                    "source": {"file_name": "a.xlsx", "page_index": 1},
                }
            ],
            "note": "坏\x00字符\x0b" + long_text,
        },
        source_a={"file_name": "a.xlsx"},
        review_status="pending",
        is_current=True,
    )
    project, task, _pair, _a, _b = _world(db, [dirty])

    content, _filename = export_excel(db, project, task_id=task.id)
    workbook = load_workbook(io.BytesIO(content))
    sheet = workbook["价格异常分析表"]
    company_value = sheet.cell(row=2, column=3).value
    note_value = sheet.cell(row=2, column=12).value
    assert company_value == "'=SUM(1)"
    assert "\x00" not in note_value and "\x0b" not in note_value
    assert len(note_value) <= 32767
    assert note_value.endswith("…（原文过长，已截断）")


# --------------------------------------------------------------------------- 3


def test_pdf_report_sanitizes_control_chars_in_kv(db):
    project = Project(
        project_name="控制字符\x00项目",
        project_code="PDF-\x0bCTRL",
        description="描述\x00包含\x0b非法控制字符",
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
        analysis_config={"dimensions": ["text"], "thresholds": {}},
        company_snapshot={
            "companies": [
                {"company_id": company_a.id, "company_name": "甲公司"},
                {"company_id": company_b.id, "company_name": "乙公司"},
            ]
        },
        input_snapshot={"companies": [company_a.id, company_b.id], "documents": {}},
        algorithm_version=settings.algorithm_version,
        finished_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
        progress={},
    )
    db.add(task)
    db.commit()
    pair = ComparisonPair(
        analysis_task_id=task.id,
        company_a_id=company_a.id,
        company_b_id=company_b.id,
        weighted_similarity=0.8,
        overall_risk="high",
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
            evidence_subtype="text_duplicate",
            severity="high",
            summary="摘要\x00含控制\x0b字符",
            evidence_data={"matched_text": "正文\x00内容\x0b"},
            source_a={"file_name": "甲.pdf", "page_index": 1},
            source_b={"file_name": "乙.pdf", "page_index": 2},
            review_status="pending",
            is_current=True,
        )
    )
    db.commit()

    content, _filename = pdf_report.build_report(db, project, task_id=task.id)
    assert content.startswith(b"%PDF-")


# --------------------------------------------------------------------------- 4


def test_corrupt_xlsx_returns_400_quote_error(db):
    with TestClient(app) as client:
        headers = _login(client)
        project = client.post(
            "/api/v1/projects",
            json={"project_name": "坏文件项目", "project_code": "BAD-XLSX"},
            headers=headers,
        ).json()
        company = client.post(
            f"/api/v1/projects/{project['id']}/companies",
            json={"company_name": "甲公司"},
            headers=headers,
        ).json()
        bad = b"this is definitely not a valid xlsx file"

        import_response = client.post(
            f"/api/v1/projects/{project['id']}/quotes/import",
            files={
                "file": (
                    "quotes.xlsx",
                    bad,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            headers=headers,
        )
        assert import_response.status_code == 400, import_response.text
        assert "无法读取 Excel 文件" in import_response.json()["detail"]

        price_response = client.post(
            f"/api/v1/companies/{company['id']}/price-file",
            files={
                "file": (
                    "price.xlsx",
                    bad,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            headers=headers,
        )
        assert price_response.status_code == 400, price_response.text
        assert "无法读取 Excel 文件" in price_response.json()["detail"]

    # 服务层也统一抛 QuoteError
    with pytest.raises(quote_service.QuoteError, match="无法读取 Excel 文件"):
        quote_service.import_quotes(db, None, "quotes.xlsx", bad, dry_run=True)
    with pytest.raises(quote_service.QuoteError, match="无法读取 Excel 文件"):
        company_price_service.parse_company_price_file("price.xlsx", bad)


# --------------------------------------------------------------------------- 5


def test_replace_file_enqueues_parse(db, monkeypatch):
    from app.api.routes import files as files_route

    with TestClient(app) as client:
        headers = _login(client)
        project = client.post(
            "/api/v1/projects",
            json={"project_name": "替换项目", "project_code": "REPLACE-1"},
            headers=headers,
        ).json()
        company = client.post(
            f"/api/v1/projects/{project['id']}/companies",
            json={"company_name": "甲公司"},
            headers=headers,
        ).json()

        enqueued: list[str] = []
        monkeypatch.setattr(
            files_route.dispatch, "enqueue_parse", lambda file_id: enqueued.append(file_id)
        )

        upload = client.post(
            f"/api/v1/companies/{company['id']}/files",
            files=[("files", ("bid.txt", b"old content", "text/plain"))],
            headers=headers,
        )
        assert upload.status_code == 201, upload.text
        old_file = upload.json()["items"][0]
        enqueued.clear()

        replaced = client.post(
            f"/api/v1/files/{old_file['id']}/replace",
            files={"upload": ("bid.txt", b"new content", "text/plain")},
            headers=headers,
        )
        assert replaced.status_code == 200, replaced.text
        new_file = replaced.json()
        assert new_file["id"] != old_file["id"]
        assert new_file["version"] == 2
        assert enqueued == [new_file["id"]]


# --------------------------------------------------------------------------- 7


def test_recover_stale_tasks_reports_affected_projects(db):
    project_a = Project(project_name="回收项目A")
    project_b = Project(project_name="回收项目B")
    db.add_all([project_a, project_b])
    db.commit()
    task = AnalysisTask(
        project_id=project_a.id,
        task_no=1,
        status=TaskStatus.RUNNING.value,
        analysis_config={},
        company_snapshot={},
        input_snapshot={},
        progress={},
        algorithm_version="test",
    )
    file = _original_file(db, project_b.id)
    db.add(task)
    db.commit()
    old = utcnow()
    task.updated_at = old.replace(year=old.year - 1)
    file.updated_at = old.replace(year=old.year - 1)
    db.commit()

    summary = task_recovery.recover_stale_running_tasks(
        db, stale_after_seconds=1800, requeue=False
    )
    assert summary["affected_projects"] == sorted([project_a.id, project_b.id])


def _original_file(db, project_id: str):
    from app.models import OriginalFile

    file = OriginalFile(
        project_id=project_id,
        company_id=None,
        kind="bid",
        file_name="stale.pdf",
        file_type="pdf",
        storage_key=f"{project_id}/stale.pdf",
        file_size=10,
        version=1,
        page_count=0,
        parse_status=FileParseStatus.PARSING.value,
        is_active=True,
    )
    db.add(file)
    db.commit()
    return file


# --------------------------------------------------------------------------- 8


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def test_zip_bomb_cleans_staged_temp_files(tmp_path, monkeypatch):
    path = tmp_path / "bomb.zip"
    path.write_bytes(_zip_bytes({"a.txt": b"first", "b.txt": b"second"}))
    staged_paths: list[Path] = []
    calls = {"n": 0}

    def fake_write_stream(source, limit, consumed, total_limit, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise archive.ArchiveBombError("bomb detected")
        temp = tempfile.NamedTemporaryFile(delete=False)
        temp.write(b"first")
        temp.close()
        staged_paths.append(Path(temp.name))
        return Path(temp.name), 5, "hash"

    monkeypatch.setattr(archive, "_write_stream", fake_write_stream)

    with pytest.raises(archive.ArchiveBombError):
        archive.expand_archive(
            path,
            "zip",
            allowed={"txt"},
            max_file_bytes=1024 * 1024,
            max_total_bytes=10 * 1024 * 1024,
            max_entries=10,
            max_compression_ratio=100,
        )
    assert staged_paths and not staged_paths[0].exists()


def test_7z_bomb_cleans_staged_temp_files(tmp_path, monkeypatch):
    py7zr = pytest.importorskip("py7zr")
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_bytes(b"first")
    (source / "b.txt").write_bytes(b"second")
    path = tmp_path / "bomb.7z"
    with py7zr.SevenZipFile(path, "w") as archive_file:
        archive_file.writeall(source)
    staged_paths: list[Path] = []
    calls = {"n": 0}

    def fake_write_stream(source, limit, consumed, total_limit, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise archive.ArchiveBombError("bomb detected")
        temp = tempfile.NamedTemporaryFile(delete=False)
        temp.write(b"first")
        temp.close()
        staged_paths.append(Path(temp.name))
        return Path(temp.name), 5, "hash"

    monkeypatch.setattr(archive, "_write_stream", fake_write_stream)

    with pytest.raises(archive.ArchiveBombError):
        archive.expand_archive(
            path,
            "7z",
            allowed={"txt"},
            max_file_bytes=1024 * 1024,
            max_total_bytes=10 * 1024 * 1024,
            max_entries=10,
            max_compression_ratio=100,
        )
    assert staged_paths and not staged_paths[0].exists()
