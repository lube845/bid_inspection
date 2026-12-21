from io import BytesIO
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_export_user, get_project
from app.db.session import get_db
from app.models import ComplianceResult, ComplianceRule, User
from app.schemas.compliance import (
    ComplianceReviewRequest,
    ComplianceRuleCreate,
    ComplianceRuleUpdate,
)
from app.services import access_service, audit, compliance_service

router = APIRouter(tags=["compliance"])


def _get_rule(db: Session, project_id: str, rule_id: str) -> ComplianceRule:
    rule = db.get(ComplianceRule, rule_id)
    if not rule or rule.project_id != project_id:
        raise HTTPException(404, "审查项不存在")
    return rule


def _get_result(db: Session, project_id: str, result_id: str) -> ComplianceResult:
    result = db.get(ComplianceResult, result_id)
    if not result or result.project_id != project_id:
        raise HTTPException(404, "审查结果不存在")
    return result


@router.get("/projects/{project_id}/compliance")
def get_compliance(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.VIEW)
    compliance_service.ensure_default_rules(db, project)
    return compliance_service.build_compliance_view(db, project)


@router.post("/projects/{project_id}/compliance/run")
def run_compliance(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.MANAGE)
    summary = compliance_service.run_compliance_check(db, project, user)
    return {**compliance_service.build_compliance_view(db, project), "run": summary}


@router.post("/projects/{project_id}/compliance/extract-tender")
def extract_tender_rules(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.MANAGE)
    result = compliance_service.extract_rules_from_tender(db, project, user)
    return {**compliance_service.build_compliance_view(db, project), "extract": result}


@router.post("/projects/{project_id}/compliance/rules", status_code=201)
def create_compliance_rule(
    project_id: str,
    payload: ComplianceRuleCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.MANAGE)
    rule = compliance_service.create_rule(db, project, payload.model_dump(), user)
    return compliance_service.rule_payload(rule)


@router.patch("/projects/{project_id}/compliance/rules/{rule_id}")
def update_compliance_rule(
    project_id: str,
    rule_id: str,
    payload: ComplianceRuleUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.MANAGE)
    rule = _get_rule(db, project.id, rule_id)
    rule = compliance_service.update_rule(
        db, project, rule, payload.model_dump(exclude_unset=True), user
    )
    return compliance_service.rule_payload(rule)


@router.delete("/projects/{project_id}/compliance/rules/{rule_id}")
def delete_compliance_rule(
    project_id: str,
    rule_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.MANAGE)
    rule = _get_rule(db, project.id, rule_id)
    compliance_service.delete_rule(db, project, rule, user)
    return {"ok": True}


@router.put("/projects/{project_id}/compliance/results/{result_id}/review")
def review_compliance_result(
    project_id: str,
    result_id: str,
    payload: ComplianceReviewRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.REVIEW)
    result = _get_result(db, project.id, result_id)
    result = compliance_service.review_result(
        db, project, result, payload.manual_status, payload.manual_note, user
    )
    reviewer = user.display_name or user.employee_no or user.username
    return compliance_service.result_payload(result, reviewer)


@router.get("/projects/{project_id}/compliance/export")
def export_compliance(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_export_user),
) -> StreamingResponse:
    project = get_project(db, project_id, user, access_service.VIEW)
    compliance_service.ensure_default_rules(db, project)
    content, filename = compliance_service.export_compliance_excel(db, project)
    audit.log_audit(
        db,
        "compliance.export",
        "project",
        project.id,
        user,
        {"scope": "compliance"},
        entity_name=project.project_name,
    )
    db.commit()
    headers = {
        "Content-Disposition": (
            f"attachment; filename=compliance-review.xlsx; "
            f"filename*=UTF-8''{quote(filename, safe='')}"
        )
    }
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )
