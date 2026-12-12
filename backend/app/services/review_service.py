from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ComparisonEvidence, ReviewRecord, User
from app.models.enums import ReviewStatus
from app.services import audit


class ReviewError(Exception):
    """审核相关的业务校验错误（按线索审核、越权批量操作等）。"""


def _write_review(
    db: Session,
    evidence: ComparisonEvidence,
    new_status: str,
    comment: str | None,
    reviewer: User,
    *,
    template_fragment_id: str | None = None,
    action: str = "evidence.review",
) -> ReviewRecord:
    """写一条审核记录的**唯一入口**（单条 / 批量 / 按线索都走这里）。

    审核是单级的：一次审核即结论，没有二审。``review_status`` 就是当前结论，
    ``pending`` 表示撤回审核、回到待审核队列。
    """
    record = ReviewRecord(
        evidence_id=evidence.id,
        reviewer_id=reviewer.id,
        reviewer_name=reviewer.display_name or reviewer.employee_no or reviewer.username,
        old_status=evidence.review_status,
        new_status=new_status,
        comment=comment,
        template_fragment_id=template_fragment_id,
    )
    db.add(record)
    evidence.review_status = new_status

    audit.log_audit(
        db,
        action,
        "comparison_evidence",
        evidence.id,
        reviewer,
        {"old_status": record.old_status, "new_status": new_status},
    )
    return record


def apply_review(
    db: Session,
    evidence: ComparisonEvidence,
    new_status: str,
    comment: str | None,
    reviewer: User,
    *,
    template_fragment_id: str | None = None,
) -> ComparisonEvidence:
    _write_review(
        db,
        evidence,
        new_status,
        comment,
        reviewer,
        template_fragment_id=template_fragment_id,
    )
    db.commit()
    db.refresh(evidence)
    return evidence


def review_cluster(
    db: Session,
    evidence_ids: list[str],
    new_status: str,
    comment: str | None,
    reviewer: User,
    *,
    skip_reviewed: bool = False,
) -> dict:
    """按线索审核：一条操作覆盖同一线索下的全部证据。

    每条成员仍各自写一条 ``review_record``（与单条审核同构），只是入口不同。
    """
    if new_status not in {"confirmed", "excluded", "undecided"}:
        raise ReviewError("按线索审核只支持确认 / 排除 / 暂不判断")
    if not evidence_ids:
        raise ReviewError("请先选择要处理的线索")
    rows = list(
        db.scalars(
            select(ComparisonEvidence).where(
                ComparisonEvidence.id.in_(evidence_ids),
                ComparisonEvidence.is_current.is_(True),
            )
        )
    )
    if not rows:
        raise ReviewError("没有可处理的证据")
    updated = 0
    skipped: list[str] = []
    for evidence in rows:
        if skip_reviewed and evidence.review_status != ReviewStatus.PENDING.value:
            skipped.append(evidence.id)
            continue
        _write_review(
            db,
            evidence,
            new_status,
            comment,
            reviewer,
            action="evidence.review_cluster",
        )
        updated += 1
    return {"updated": updated, "skipped_reviewed": skipped, "status": new_status}
