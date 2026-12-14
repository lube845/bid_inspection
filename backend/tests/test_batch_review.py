"""三栏证据批量审核（`POST /evidences/batch-review`）的回归测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.security import hash_password
from app.db.session import SessionLocal
from app.main import app
from app.models import (
    ComparisonEvidence,
    Project,
    ProjectMember,
    ReviewRecord,
    User,
)
from app.models.enums import UserRole


def _evidence(db, project: Project, *, is_current: bool = True) -> ComparisonEvidence:
    item = ComparisonEvidence(
        project_id=project.id,
        analysis_task_id="task-1",
        evidence_type="text",
        evidence_subtype="text_duplicate",
        severity="high",
        summary="相似段落",
        is_current=is_current,
        review_status="pending",
    )
    db.add(item)
    db.flush()
    return item


def _login(client: TestClient, account: str, password: str) -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": account, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_batch_review_applies_status_and_comment(db):
    project = Project(project_name="批量审核项目")
    db.add(project)
    db.flush()
    evidences = [_evidence(db, project), _evidence(db, project)]
    db.commit()
    evidence_ids = [item.id for item in evidences]

    with TestClient(app) as client:
        headers = _login(client, "admin", "admin123")
        response = client.post(
            "/api/v1/evidences/batch-review",
            json={
                "evidence_ids": evidence_ids,
                "status": "excluded",
                "comment": "三家报价雷同，但属于同一套定额，排除",
            },
            headers=headers,
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["updated"] == 2
    assert payload["skipped"] == 0
    assert payload["evidence_ids"] == evidence_ids

    with SessionLocal() as verify:
        rows = (
            verify.query(ComparisonEvidence)
            .filter(ComparisonEvidence.id.in_(evidence_ids))
            .all()
        )
        assert {row.review_status for row in rows} == {"excluded"}
        records = (
            verify.query(ReviewRecord)
            .filter(ReviewRecord.evidence_id.in_(evidence_ids))
            .all()
        )
        assert len(records) == 2
        assert {record.new_status for record in records} == {"excluded"}
        assert all(record.comment for record in records)


def test_batch_review_rejects_confirmation_without_comment(db):
    project = Project(project_name="缺说明项目")
    db.add(project)
    db.flush()
    evidence = _evidence(db, project)
    db.commit()

    with TestClient(app) as client:
        headers = _login(client, "admin", "admin123")
        response = client.post(
            "/api/v1/evidences/batch-review",
            json={
                "evidence_ids": [evidence.id],
                "status": "confirmed",
                "comment": "   ",
            },
            headers=headers,
        )

    assert response.status_code == 400
    assert "说明" in response.json()["detail"]

    with SessionLocal() as verify:
        row = verify.get(ComparisonEvidence, evidence.id)
        assert row.review_status == "pending"
        assert verify.query(ReviewRecord).count() == 0


def test_batch_review_rejects_cross_project_access(db):
    """只有审批权限的项目可以审核；任一证据越权时整批拒绝，不产生部分成功。"""
    user = User(
        username="outsider",
        employee_no="OUT001",
        password_hash=hash_password("outsider-pass"),
        display_name="外部用户",
        role=UserRole.USER.value,
        is_active=True,
    )
    allowed = Project(project_name="有权限项目")
    forbidden = Project(project_name="无审批权限项目")
    db.add_all([user, allowed, forbidden])
    db.flush()
    db.add_all(
        [
            ProjectMember(project_id=allowed.id, user_id=user.id, role="reviewer"),
            # 只有查看权限：能看到项目，但不能审核
            ProjectMember(project_id=forbidden.id, user_id=user.id, role="viewer"),
        ]
    )
    own_evidence = _evidence(db, allowed)
    foreign_evidence = _evidence(db, forbidden)
    db.commit()

    with TestClient(app) as client:
        headers = _login(client, "OUT001", "outsider-pass")
        response = client.post(
            "/api/v1/evidences/batch-review",
            json={
                "evidence_ids": [own_evidence.id, foreign_evidence.id],
                "status": "excluded",
                "comment": "批量排除",
            },
            headers=headers,
        )

    assert response.status_code == 403
    with SessionLocal() as verify:
        rows = {
            row.id: row.review_status
            for row in verify.query(ComparisonEvidence)
            .filter(
                ComparisonEvidence.id.in_(
                    [own_evidence.id, foreign_evidence.id]
                )
            )
            .all()
        }
        # 整批拒绝：有权限的那条也不能被提前写入
        assert rows == {
            own_evidence.id: "pending",
            foreign_evidence.id: "pending",
        }
        assert verify.query(ReviewRecord).count() == 0


def test_batch_review_skips_historical_evidence(db):
    """历史版本证据不再接受新结论，跳过并如实计数。"""
    project = Project(project_name="历史证据项目")
    db.add(project)
    db.flush()
    current = _evidence(db, project)
    historical = _evidence(db, project, is_current=False)
    db.commit()

    with TestClient(app) as client:
        headers = _login(client, "admin", "admin123")
        response = client.post(
            "/api/v1/evidences/batch-review",
            json={
                "evidence_ids": [current.id, historical.id],
                "status": "undecided",
                "comment": "暂不判断",
            },
            headers=headers,
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["updated"] == 1
    assert payload["skipped"] == 1
    assert payload["evidence_ids"] == [current.id]
