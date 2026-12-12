from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_project
from app.db.session import get_db
from app.models import AnalysisTask, ComparisonPair, User
from app.models.enums import Dimension
from app.schemas.analysis import StartAnalysisRequest
from app.services import (
    access_service,
    analysis_service,
    audit,
    project_service,
    results_service,
)
from app.workers import dispatch

router = APIRouter(tags=["analysis"])


def _get_task(db: Session, task_id: str, user: User, role: str = access_service.VIEW) -> AnalysisTask:
    task = db.get(AnalysisTask, task_id)
    if not task:
        raise HTTPException(404, "分析任务不存在")
    # 任务本身没有权限模型，一律回落到所属项目
    get_project(db, task.project_id, user, role)
    return task


@router.get("/projects/{project_id}/analysis/prepare")
def prepare_analysis(
    project_id: str,
    company_ids: list[str] | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user)
    return analysis_service.prepare(db, project, company_ids)


@router.post("/projects/{project_id}/analysis/tasks", status_code=201)
def start_analysis(
    project_id: str,
    payload: StartAnalysisRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.MANAGE)
    task = analysis_service.create_task(db, project, payload, user)
    dispatch.enqueue_analysis(task.id)
    db.expire_all()
    task = _get_task(db, task.id, user)
    return analysis_service.task_detail(db, task)


@router.post("/projects/{project_id}/analysis/rerun", status_code=201)
def rerun_analysis(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """按当前报价与文件重新发起一次完整分析。

    用于「报价在任务启动后被修改」「文件替换后需要重算」这类场景：前端只需
    一个按钮，不必再让用户重新选择企业与维度。
    """
    project = get_project(db, project_id, user, access_service.MANAGE)
    companies = [
        company.id
        for company in project_service.active_companies(db, project.id)
        if company.participate_analysis
    ]
    if len(companies) < 2:
        raise HTTPException(400, "至少需要 2 家参与分析的投标企业")
    request = StartAnalysisRequest(
        company_ids=companies,
        dimensions=[
            Dimension.TEXT.value,
            Dimension.PERSONNEL.value,
            Dimension.PRICE.value,
        ],
        exclude_tender_public_content=True,
        confirm_partial=True,
    )
    task = analysis_service.create_task(db, project, request, user)
    dispatch.enqueue_analysis(task.id)
    db.expire_all()
    task = _get_task(db, task.id, user)
    return analysis_service.task_detail(db, task)


@router.get("/projects/{project_id}/tasks")
def list_tasks(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user)
    return {"items": results_service.task_history(db, project.id)}


@router.get("/tasks/{task_id}")
def get_task(
    task_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    task = _get_task(db, task_id, user)
    return analysis_service.task_detail(db, task)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(
    task_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    task = _get_task(db, task_id, user, access_service.MANAGE)
    task = analysis_service.cancel_task(db, task, user)
    return analysis_service.task_detail(db, task)


@router.post("/projects/{project_id}/analysis-tasks/{task_id}/cancel")
def cancel_project_task(
    project_id: str,
    task_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """按项目路径取消分析任务（与旧的 /tasks/{id}/cancel 等价）。

    先校验项目权限，再确认任务确实属于该项目，避免通过其他项目 id 越权操作。
    """
    get_project(db, project_id, user, access_service.MANAGE)
    task = db.get(AnalysisTask, task_id)
    if not task or task.project_id != project_id:
        raise HTTPException(404, "分析任务不存在")
    task = analysis_service.cancel_task(db, task, user)
    return analysis_service.task_detail(db, task)


@router.post("/tasks/{task_id}/pairs/{pair_id}/retry")
def retry_pair(
    task_id: str,
    pair_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    task = _get_task(db, task_id, user, access_service.MANAGE)
    pair = db.get(ComparisonPair, pair_id)
    if not pair or pair.analysis_task_id != task.id:
        raise HTTPException(404, "企业组合不存在")
    audit.log_audit(
        db,
        "analysis.retry_pair",
        "analysis_task",
        task.id,
        user,
        {"pair_id": pair.id, "task_no": task.task_no},
        entity_name=f"任务 #{task.task_no}",
    )
    db.commit()
    dispatch.enqueue_retry_pair(task.id, pair.id)
    db.expire_all()
    task = _get_task(db, task.id, user)
    return analysis_service.task_detail(db, task)
