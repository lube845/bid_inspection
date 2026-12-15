import logging
from io import BytesIO
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_export_user, get_project
from app.core.config import settings
from app.core.security import create_scoped_ticket
from app.db.session import get_db
from app.models import AnalysisTask, ComparisonEvidence, ComparisonPair, Project, User
from app.schemas.analysis import (
    BatchReviewRequest,
    ClusterReviewRequest,
    ReviewRequest,
)
from app.services import (
    access_service,
    audit,
    docx_report,
    pdf_report,
    results_service,
    risk_graph,
    template_service,
)

router = APIRouter(tags=["results"])
logger = logging.getLogger(__name__)


def _get_evidence(
    db: Session, evidence_id: str, user: User, role: str = access_service.VIEW
) -> ComparisonEvidence:
    """证据、企业组合都挂在项目下，权限一律以所属项目为准。"""
    evidence = db.get(ComparisonEvidence, evidence_id)
    if not evidence:
        raise HTTPException(404, "证据不存在")
    get_project(db, evidence.project_id, user, role)
    return evidence


def _get_pair(db: Session, pair_id: str, user: User, role: str = access_service.VIEW) -> ComparisonPair:
    pair = db.get(ComparisonPair, pair_id)
    if not pair:
        raise HTTPException(404, "企业组合不存在")
    _get_task_project(db, pair.analysis_task_id, user, role)
    return pair


def _get_task_project(
    db: Session, task_id: str, user: User, role: str = access_service.VIEW
) -> Project:
    task = db.get(AnalysisTask, task_id)
    if not task:
        raise HTTPException(404, "分析任务不存在")
    return get_project(db, task.project_id, user, role)


def _guard_batch(db: Session, evidence_ids: list[str], user: User) -> None:
    """按线索审核等批量操作逐条校验所属项目权限。

    两条规则都必要：
    - 不存在的证据直接 404——否则传一批伪造 id 就能绕过校验；
    - 只要有一条越权就整体拒绝，不做「部分成功」，避免用户以为全都生效。
    """
    wanted = list(dict.fromkeys(evidence_ids))
    found = dict(
        db.execute(
            select(ComparisonEvidence.id, ComparisonEvidence.project_id).where(
                ComparisonEvidence.id.in_(wanted)
            )
        ).all()
    ) if wanted else {}
    missing = [item for item in wanted if item not in found]
    if missing:
        raise HTTPException(404, f"证据不存在：{missing[0]}")
    for project_id in set(found.values()):
        get_project(db, project_id, user, access_service.REVIEW)


@router.get("/projects/{project_id}/results/overview")
def results_overview(
    project_id: str,
    task_id: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user)
    return results_service.overview(db, project, task_id)


@router.get("/projects/{project_id}/tasks/{task_id}/diff")
def task_diff(
    project_id: str,
    task_id: str,
    against: str | None = Query(default=None, description="对比的上一次任务 id，缺省取上一任务"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user)
    try:
        return results_service.task_diff(db, project, task_id, against)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/pairs/{pair_id}")
def pair_detail(
    pair_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    pair = _get_pair(db, pair_id, user)
    return results_service.pair_detail(db, pair)


@router.get("/pairs/{pair_id}/evidences")
def pair_evidences(
    pair_id: str,
    evidence_type: str | None = None,
    review_status: str | None = None,
    severity: str | None = None,
    tender: str | None = None,
    cluster_lead_only: bool = False,
    min_cluster_size: int | None = Query(default=None, ge=1),
    review_queue: str | None = Query(default=None, pattern="^(pending|reviewed)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    before: int = Query(default=100, ge=0, le=2000),
    after: int = Query(default=100, ge=0, le=2000),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """按需返回证据及默认上下文。

    比对分析页首屏只拉取这一份数据，左右两列不再默认加载完整原文。
    """
    pair = _get_pair(db, pair_id, user)
    return results_service.pair_evidences(
        db,
        pair,
        evidence_type=evidence_type,
        review_status=review_status,
        severity=severity,
        tender=tender,
        cluster_lead_only=cluster_lead_only,
        min_cluster_size=min_cluster_size,
        review_queue=review_queue,
        page=page,
        page_size=page_size,
        before=before,
        after=after,
    )


@router.get("/evidences/{evidence_id}")
def evidence_detail(
    evidence_id: str,
    include_code: bool = Query(default=False, description="是否附带全系统一致的证据编号"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    evidence = _get_evidence(db, evidence_id, user)
    return results_service.evidence_detail(db, evidence, include_code=include_code)


@router.get("/evidences/{evidence_id}/context")
def evidence_context(
    evidence_id: str,
    side: str = Query(default="a", pattern="^[ab]$"),
    before: int = Query(default=100, ge=0, le=2000),
    after: int = Query(default=100, ge=0, le=2000),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """按需读取证据某一侧的扩展上下文。"""
    evidence = _get_evidence(db, evidence_id, user)
    try:
        return results_service.evidence_context_payload(db, evidence, side, before, after)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/evidences/{evidence_id}/review")
def review_evidence(
    evidence_id: str,
    payload: ReviewRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    evidence = _get_evidence(db, evidence_id, user, access_service.REVIEW)
    template_fragment_id = None
    if payload.learn_as_template:
        if payload.status != "excluded":
            raise HTTPException(400, "只有「正常 / 排除」的结论才能同时记为模板")
        if payload.template_scope == "global":
            # 不同部门 / 招标项目的数据严禁互通：保留参数以兼容旧客户端，
            # 但不再把本项目命中片段写入跨项目共享模板库。
            logger.warning(
                "拒绝跨项目模板学习：evidence=%s user=%s", evidence.id, user.id
            )
        else:
            try:
                fragment = template_service.learn_from_evidence(
                    db,
                    evidence,
                    user,
                    scope="project",
                )
            except template_service.TemplateError as exc:
                raise HTTPException(400, detail=str(exc)) from exc
            template_fragment_id = fragment.id
    results_service.apply_review(
        db,
        evidence,
        payload.status,
        payload.comment,
        user,
        template_fragment_id=template_fragment_id,
    )
    return results_service.evidence_detail(db, evidence)


@router.post("/evidences/cluster-review")
def cluster_review(
    payload: ClusterReviewRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """按线索审核：一次操作覆盖整条线索的证据（比对分析页使用）。"""
    _guard_batch(db, payload.evidence_ids, user)
    try:
        result = results_service.review_cluster(
            db,
            payload.evidence_ids,
            payload.status,
            payload.comment,
            user,
            skip_reviewed=payload.skip_reviewed,
        )
    except results_service.ReviewError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    return result


@router.post("/evidences/batch-review")
def batch_review(
    payload: BatchReviewRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """三栏证据批量审核：逐条写审核记录，权限按所属项目逐项校验。

    与单条审核共用 :func:`results_service.apply_review`，因此审核记录、
    状态变更与审计日志的口径完全一致；不提供任何跨项目模板学习入口。
    """
    if payload.status == "confirmed" and not (payload.comment or "").strip():
        raise HTTPException(400, "确认异常线索时审核说明不能为空")
    evidence_ids = list(dict.fromkeys(payload.evidence_ids))
    # 不存在或任一越权都整体拒绝，避免「部分成功」让用户误以为全部生效。
    _guard_batch(db, evidence_ids, user)

    rows = {
        item.id: item
        for item in db.scalars(
            select(ComparisonEvidence).where(ComparisonEvidence.id.in_(evidence_ids))
        )
    }
    updated_ids: list[str] = []
    skipped = 0
    for evidence_id in evidence_ids:
        evidence = rows.get(evidence_id)
        # 历史版本证据不再接受新的审核结论，跳过并如实计数。
        if evidence is None or not evidence.is_current:
            skipped += 1
            continue
        results_service.apply_review(
            db, evidence, payload.status, payload.comment, user
        )
        updated_ids.append(evidence_id)
    return {
        "updated": len(updated_ids),
        "skipped": skipped,
        "evidence_ids": updated_ids,
    }


@router.get("/pairs/{pair_id}/reports/excel")
def export_pair_excel(
    pair_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """导出单个企业组合的证据 Excel（比对分析页使用）。"""
    pair = _get_pair(db, pair_id, user)
    task = db.get(AnalysisTask, pair.analysis_task_id)
    if not task:
        raise HTTPException(404, "分析任务不存在")
    project = get_project(db, task.project_id, user)
    try:
        content, filename = results_service.export_excel(
            db, project, task_id=task.id, pair_id=pair_id
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    headers = {
        "Content-Disposition": (
            f"attachment; filename=pair-evidence.xlsx; filename*=UTF-8''{quote(filename)}"
        )
    }
    audit.log_audit(
        db,
        "report.export",
        "project",
        project.id,
        user,
        {"task_id": task.id, "scope": "pair", "pair_id": pair_id},
        entity_name=project.project_name,
    )
    db.commit()
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


@router.get("/projects/{project_id}/risk-graph")
def project_risk_graph(
    project_id: str,
    task_id: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """企业关系图谱：节点、异常连线与疑似团伙分组。"""
    project = get_project(db, project_id, user)
    return risk_graph.build(db, project, task_id)


@router.post("/projects/{project_id}/export-docx/ticket")
def export_docx_ticket(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """签发限定到该项目的报告导出票据，供浏览器原生下载使用。"""
    get_project(db, project_id, user)
    ttl = settings.scoped_ticket_expire_seconds
    return {
        "ticket": create_scoped_ticket(
            user.id, "export", project_id, ttl, token_version=user.token_version or 0
        ),
        "expires_in": ttl,
    }


@router.get("/projects/{project_id}/export-docx")
def export_docx(
    project_id: str,
    task_id: str | None = None,
    pair_id: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_export_user),
) -> StreamingResponse:
    """导出正式 Word 核查报告；结果过期时与 Excel 一致直接拦截。"""
    project = get_project(db, project_id, user)
    try:
        content, filename = docx_report.build_report(
            db, project, task_id=task_id, pair_id=pair_id
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    headers = {
        "Content-Disposition": (
            "attachment; filename=report.docx; "
            f"filename*=UTF-8''{quote(filename)}"
        )
    }
    audit.log_audit(
        db,
        "report.export",
        "project",
        project.id,
        user,
        {
            "task_id": task_id,
            "scope": "pair" if pair_id else "project",
            "pair_id": pair_id,
            "format": "docx",
        },
        entity_name=project.project_name,
    )
    db.commit()
    return StreamingResponse(
        BytesIO(content),
        media_type=(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
        headers=headers,
    )


@router.get("/projects/{project_id}/export-pdf")
def export_pdf(
    project_id: str,
    task_id: str | None = None,
    pair_id: str | None = None,
    watermark: str | None = Query(default=None, max_length=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_export_user),
) -> StreamingResponse:
    """导出离线 PDF 核查报告：带页码与水印，结果过期时返回 409。"""
    project = get_project(db, project_id, user)
    try:
        content, filename = pdf_report.build_report(
            db,
            project,
            task_id=task_id,
            pair_id=pair_id,
            watermark=watermark,
        )
    except pdf_report.ReportStaleError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    headers = {
        "Content-Disposition": (
            "attachment; filename=report.pdf; "
            f"filename*=UTF-8''{quote(filename)}"
        )
    }
    audit.log_audit(
        db,
        "report.export",
        "project",
        project.id,
        user,
        {
            "task_id": task_id,
            "scope": "pair" if pair_id else "project",
            "pair_id": pair_id,
            "format": "pdf",
        },
        entity_name=project.project_name,
    )
    db.commit()
    return StreamingResponse(
        BytesIO(content),
        media_type="application/pdf",
        headers=headers,
    )


@router.get("/projects/{project_id}/reports/excel")
def export_excel(
    project_id: str,
    task_id: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    project = get_project(db, project_id, user)
    try:
        content, filename = results_service.export_excel(db, project, task_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    headers = {
        "Content-Disposition": (
            f"attachment; filename=report.xlsx; filename*=UTF-8''{quote(filename)}"
        )
    }
    audit.log_audit(
        db,
        "report.export",
        "project",
        project.id,
        user,
        {"task_id": task_id, "scope": "project"},
        entity_name=project.project_name,
    )
    db.commit()
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )
