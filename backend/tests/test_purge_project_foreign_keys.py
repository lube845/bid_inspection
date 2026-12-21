"""彻底删除项目的外键完整性回归测试。

生产 PostgreSQL 在删除 ``original_file`` 时触发
``logical_document_item_original_file_id_fkey``，说明 ``purge_project`` 的删除
顺序遗漏了子表。SQLite 默认不校验外键，因此这里显式 ``PRAGMA foreign_keys=ON``，
构造覆盖全部关联模型的完整项目，确保在严格外键模式下也能一次删干净。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from app.core.config import settings
from app.models import (
    AnalysisCompanySnapshot,
    AnalysisPairResult,
    AnalysisTask,
    AnalysisTaskLog,
    Company,
    ComplianceResult,
    ComplianceRule,
    ComparisonEvidence,
    ComparisonPair,
    DocumentBlock,
    DocumentPage,
    EvidenceParticipant,
    LogicalDocument,
    LogicalDocumentItem,
    LogicalDocumentVersion,
    OriginalFile,
    PriceItem,
    PriceQuote,
    Project,
    ProjectMember,
    ReviewRecord,
    TemplateFragment,
    TextSimilarityResult,
    User,
)
from app.models.enums import FileKind, FileParseStatus
from app.storage import get_storage


@pytest.fixture()
def enforce_sqlite_foreign_keys():
    """让测试库与生产 PostgreSQL 一样严格校验外键。"""
    from app.db.session import engine

    if engine.dialect.name != "sqlite":
        yield
        return

    def _enable(dbapi_connection, _record) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    # 清空连接池，保证后续连接（含 API 请求的连接）都执行上面的 PRAGMA。
    engine.dispose()
    event.listen(engine, "connect", _enable)
    try:
        yield
    finally:
        event.remove(engine, "connect", _enable)
        engine.dispose()


def _client() -> TestClient:
    from app.main import app

    return TestClient(app)


def _login(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _write_storage_file(key: str) -> None:
    path = Path(settings.storage_root) / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"purge-me")


def _file(project_id: str, company_id: str | None, name: str, key: str, kind: FileKind):
    _write_storage_file(key)
    return OriginalFile(
        project_id=project_id,
        company_id=company_id,
        kind=kind.value,
        file_name=name,
        file_type="pdf",
        storage_key=key,
        file_size=7,
        file_hash="hash",
        parse_status=FileParseStatus.SUCCESS.value,
    )


def test_purge_project_clears_every_foreign_key_table(
    db, enforce_sqlite_foreign_keys
):
    # 显式开启严格外键校验（PRAGMA 必须在事务写入前执行）。
    db.execute(text("PRAGMA foreign_keys=ON"))
    assert db.execute(text("PRAGMA foreign_keys")).scalar() == 1

    project = Project(project_name="外键完整性项目")
    member_user = User(
        username="purge-member",
        employee_no="purge-member",
        password_hash="x",
        display_name="成员",
    )
    db.add_all([project, member_user])
    db.commit()

    company_a = Company(project_id=project.id, company_name="甲公司", sort_order=0)
    company_b = Company(project_id=project.id, company_name="乙公司", sort_order=1)
    db.add_all([company_a, company_b])
    db.commit()

    # 招标文件 + 两家投标文件；甲公司的旧投标文件被新版本替换。
    tender = _file(project.id, None, "招标文件.pdf", f"{project.id}/tender.pdf", FileKind.TENDER)
    bid_a_old = _file(
        project.id, company_a.id, "甲公司旧投标.pdf", f"{project.id}/a-old.pdf", FileKind.BID
    )
    bid_a = _file(
        project.id, company_a.id, "甲公司投标.pdf", f"{project.id}/a.pdf", FileKind.BID
    )
    bid_b = _file(
        project.id, company_b.id, "乙公司投标.pdf", f"{project.id}/b.pdf", FileKind.BID
    )
    db.add_all([tender, bid_a_old, bid_a, bid_b])
    db.commit()
    bid_a_old.is_active = False
    bid_a_old.superseded_by_id = bid_a.id
    storage_keys = [tender.storage_key, bid_a_old.storage_key, bid_a.storage_key, bid_b.storage_key]

    # 每个文件一页一块，覆盖 document_page / document_block。
    pages: list[DocumentPage] = []
    blocks: list[DocumentBlock] = []
    for file in (tender, bid_a_old, bid_a, bid_b):
        page = DocumentPage(
            original_file_id=file.id,
            page_index=1,
            page_text="正文",
        )
        db.add(page)
        db.flush()
        block = DocumentBlock(
            document_page_id=page.id,
            block_index=0,
            content="正文",
            normalized_content="正文",
        )
        db.add(block)
        pages.append(page)
        blocks.append(block)
    db.commit()

    # 逻辑标书 → 版本 → 条目，条目外键引用 original_file。
    doc_a = LogicalDocument(project_id=project.id, company_id=company_a.id)
    doc_b = LogicalDocument(project_id=project.id, company_id=company_b.id)
    db.add_all([doc_a, doc_b])
    db.commit()
    version_a = LogicalDocumentVersion(logical_document_id=doc_a.id, version_no=1)
    version_b = LogicalDocumentVersion(logical_document_id=doc_b.id, version_no=1)
    db.add_all([version_a, version_b])
    db.commit()
    item_a = LogicalDocumentItem(
        logical_document_version_id=version_a.id,
        original_file_id=bid_a.id,
        sort_order=0,
    )
    item_b = LogicalDocumentItem(
        logical_document_version_id=version_b.id,
        original_file_id=bid_b.id,
        sort_order=0,
    )
    db.add_all([item_a, item_b])
    doc_a.current_version_id = version_a.id
    doc_b.current_version_id = version_b.id
    db.commit()

    # 分析任务（含 tender_file_version_id 与各类下级结果）。
    task = AnalysisTask(
        project_id=project.id,
        task_no=1,
        status="completed",
        analysis_config={"dimensions": ["text", "price"]},
        tender_file_version_id=tender.id,
        company_snapshot={"companies": [company_a.id, company_b.id]},
        algorithm_version="test",
        progress={},
    )
    db.add(task)
    db.commit()
    log = AnalysisTaskLog(task_id=task.id, level="info", message="完成")
    snapshot = AnalysisCompanySnapshot(
        task_id=task.id,
        company_id=company_a.id,
        company_name=company_a.company_name,
        file_ids=[bid_a.id],
        files=[],
        total_pages=1,
    )
    db.add_all([log, snapshot])
    db.commit()

    pair = ComparisonPair(
        analysis_task_id=task.id,
        company_a_id=company_a.id,
        company_b_id=company_b.id,
    )
    db.add(pair)
    db.commit()

    pair_result = AnalysisPairResult(
        pair_id=pair.id,
        dimension="text",
        status="completed",
        metrics={},
    )
    similarity = TextSimilarityResult(
        analysis_task_id=task.id,
        pair_id=pair.id,
        company_a_id=company_a.id,
        company_b_id=company_b.id,
        chunk_a_id="chunk-a",
        chunk_b_id="chunk-b",
        file_a_id=bid_a.id,
        file_b_id=bid_b.id,
    )
    db.add_all([pair_result, similarity])
    db.commit()

    # 证据聚类：lead 是代表证据，member 的 cluster_lead_id 指向 lead。
    lead = ComparisonEvidence(
        project_id=project.id,
        analysis_task_id=task.id,
        comparison_pair_id=pair.id,
        evidence_type="text",
        severity="high",
        summary="线索代表",
        evidence_data={},
        review_status="pending",
        is_current=True,
        cluster_id="cluster-1",
        cluster_size=2,
        cluster_index=0,
    )
    db.add(lead)
    db.commit()
    member = ComparisonEvidence(
        project_id=project.id,
        analysis_task_id=task.id,
        comparison_pair_id=pair.id,
        evidence_type="text",
        severity="medium",
        summary="线索成员",
        evidence_data={},
        review_status="pending",
        is_current=True,
        cluster_id="cluster-1",
        cluster_size=2,
        cluster_index=1,
        cluster_lead_id=lead.id,
    )
    db.add(member)
    db.commit()

    review = ReviewRecord(
        evidence_id=lead.id,
        reviewer_name="审核人",
        old_status="pending",
        new_status="confirmed",
    )
    participant = EvidenceParticipant(
        evidence_id=lead.id,
        company_id=company_a.id,
        company_name=company_a.company_name,
    )
    fragment = TemplateFragment(
        scope="project",
        project_id=project.id,
        normalized_text="本项目范本",
        content_hash="fragment-hash",
        shingle_size=5,
        shingle_hashes=[1, 2],
        source_project_id=project.id,
        source_evidence_id=lead.id,
    )
    db.add_all([review, participant, fragment])
    db.commit()

    quote_a = PriceQuote(
        project_id=project.id,
        company_id=company_a.id,
        amount="1000000.00",
    )
    quote_b = PriceQuote(
        project_id=project.id,
        company_id=company_b.id,
        amount="900000.00",
    )
    item_price = PriceItem(
        project_id=project.id,
        company_id=company_a.id,
        item_key="土方",
        item_name="土方",
        unit_price=12.5,
    )
    member_row = ProjectMember(project_id=project.id, user_id=member_user.id, role="manager")
    compliance_rule = ComplianceRule(
        project_id=project.id,
        category="qualification",
        name="营业执照",
        check_kind="keyword_presence",
    )
    db.add_all([quote_a, quote_b, item_price, member_row, compliance_rule])
    db.commit()
    compliance_result = ComplianceResult(
        project_id=project.id,
        rule_id=compliance_rule.id,
        company_id=company_a.id,
        auto_status="warn",
        summary="待核实",
        reviewed_by=member_user.id,
    )
    db.add(compliance_result)
    db.commit()

    ids = {
        Project: [project.id],
        Company: [company_a.id, company_b.id],
        OriginalFile: [tender.id, bid_a_old.id, bid_a.id, bid_b.id],
        DocumentPage: [page.id for page in pages],
        DocumentBlock: [block.id for block in blocks],
        LogicalDocument: [doc_a.id, doc_b.id],
        LogicalDocumentVersion: [version_a.id, version_b.id],
        LogicalDocumentItem: [item_a.id, item_b.id],
        AnalysisTask: [task.id],
        AnalysisTaskLog: [log.id],
        AnalysisCompanySnapshot: [snapshot.id],
        ComparisonPair: [pair.id],
        AnalysisPairResult: [pair_result.id],
        TextSimilarityResult: [similarity.id],
        ComparisonEvidence: [lead.id, member.id],
        ReviewRecord: [review.id],
        EvidenceParticipant: [participant.id],
        TemplateFragment: [fragment.id],
        PriceQuote: [quote_a.id, quote_b.id],
        PriceItem: [item_price.id],
        ProjectMember: [member_row.id],
        ComplianceRule: [compliance_rule.id],
        ComplianceResult: [compliance_result.id],
    }
    project_id = project.id
    storage = get_storage()
    assert all(storage.exists(key) for key in storage_keys)

    with _client() as client:
        headers = _login(client)
        response = client.delete(f"/api/v1/projects/{project_id}?purge=true", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["purged"] is True
        assert body["files"] == 4
        assert body["evidence"] == 2
        assert body["tasks"] == 1
        assert body["companies"] == 2
        assert body["quotes"] == 2
        assert body["price_items"] == 1
        assert body["members"] == 1

    # 所有关联表记录都应被清零。
    db.rollback()
    db.expire_all()
    for model, model_ids in ids.items():
        for model_id in model_ids:
            assert db.get(model, model_id) is None, f"{model.__tablename__} 未清理: {model_id}"

    # 磁盘文件也已清理。
    assert not any(storage.exists(key) for key in storage_keys)

    # 审计日志保留（没有外键，用于事后追溯）。
    from app.models import AuditLog

    logs = db.query(AuditLog).filter(AuditLog.action == "project.purge").all()
    assert len(logs) == 1
    assert logs[0].entity_id == project_id
