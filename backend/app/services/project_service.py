from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    AnalysisTask,
    AuditLog,
    Company,
    ComparisonEvidence,
    OriginalFile,
    Project,
)
from app.models.enums import (
    CompanyStatus,
    FileKind,
    FileParseStatus,
    ProjectStatus,
    ReviewStatus,
    TaskStatus,
)

ACTIVE_TASK_STATUSES = {TaskStatus.QUEUED.value, TaskStatus.RUNNING.value}
FINISHED_TASK_STATUSES = {TaskStatus.COMPLETED.value, TaskStatus.PARTIAL.value}
ANALYZABLE_COMPANY_STATUSES = {
    CompanyStatus.ANALYZABLE.value,
    CompanyStatus.PENDING_CONFIRM.value,
}
PARSED_FILE_STATUSES = {FileParseStatus.SUCCESS.value, FileParseStatus.PARTIAL.value}
UNFINISHED_FILE_STATUSES = {
    FileParseStatus.UPLOADING.value,
    FileParseStatus.PENDING.value,
    FileParseStatus.PARSING.value,
}


def active_companies(db: Session, project_id: str) -> list[Company]:
    return list(
        db.scalars(
            select(Company)
            .where(Company.project_id == project_id, Company.deleted_at.is_(None))
            .order_by(Company.sort_order, Company.created_at)
        )
    )


def active_bid_files(db: Session, project_id: str) -> list[OriginalFile]:
    return list(
        db.scalars(
            select(OriginalFile).where(
                OriginalFile.project_id == project_id,
                OriginalFile.kind == FileKind.BID.value,
                OriginalFile.is_active.is_(True),
            )
        )
    )


def active_tender_files(db: Session, project_id: str) -> list[OriginalFile]:
    return list(
        db.scalars(
            select(OriginalFile)
            .where(
                OriginalFile.project_id == project_id,
                OriginalFile.kind == FileKind.TENDER.value,
                OriginalFile.is_active.is_(True),
            )
            .order_by(OriginalFile.uploaded_at)
        )
    )


def project_stats(db: Session, project: Project) -> dict:
    companies = active_companies(db, project.id)
    bid_files = active_bid_files(db, project.id)
    tender_files = active_tender_files(db, project.id)

    parsed_files = [f for f in bid_files if f.parse_status in PARSED_FILE_STATUSES]
    problem_files = [
        f for f in bid_files if f.parse_status in {FileParseStatus.FAILED.value, FileParseStatus.PARTIAL.value}
    ]
    pending_files = [f for f in bid_files if f.parse_status in UNFINISHED_FILE_STATUSES]
    analyzable_companies = [
        c for c in companies if c.status in ANALYZABLE_COMPANY_STATUSES and c.participate_analysis
    ]
    abnormal_companies = [c for c in companies if c.status == CompanyStatus.ABNORMAL.value]

    last_task = db.scalars(
        select(AnalysisTask)
        .where(AnalysisTask.project_id == project.id)
        .order_by(AnalysisTask.created_at.desc())
        .limit(1)
    ).first()

    tasks_total = db.scalar(
        select(func.count()).select_from(AnalysisTask).where(AnalysisTask.project_id == project.id)
    ) or 0

    stages = {
        "tender": {
            "uploaded": bool(tender_files),
            "file_count": len(tender_files),
        },
        "companies": {
            "total": len(companies),
            "analyzable": len(analyzable_companies),
            "abnormal": len(abnormal_companies),
            "pending_confirm": sum(
                1 for c in companies if c.status == CompanyStatus.PENDING_CONFIRM.value
            ),
        },
        "files": {
            "total": len(bid_files),
            "parsed": len(parsed_files),
            "pending": len(pending_files),
            "partial": sum(1 for f in bid_files if f.parse_status == FileParseStatus.PARTIAL.value),
            "failed": sum(1 for f in bid_files if f.parse_status == FileParseStatus.FAILED.value),
            "pages": sum(f.page_count for f in bid_files),
        },
        "analysis": {
            "started": tasks_total > 0,
            "task_count": tasks_total,
            "last_status": last_task.status if last_task else None,
            "last_task_id": last_task.id if last_task else None,
            "last_analysis_at": last_task.finished_at or last_task.created_at if last_task else None,
            # 价格维度覆盖情况：供项目概览显著提示「哪些企业未识别到报价」
            "price_coverage": (
                ((last_task.progress or {}).get("price") or {}).get("coverage")
                if last_task
                else None
            ),
        },
    }

    # 待审核口径与结果页一致：只看最新任务、尚未审核的证据；没有任务时为 None
    pending_review_count = None
    if last_task is not None:
        pending_review_count = (
            db.scalar(
                select(func.count())
                .select_from(ComparisonEvidence)
                .where(
                    ComparisonEvidence.analysis_task_id == last_task.id,
                    ComparisonEvidence.is_current.is_(True),
                    ComparisonEvidence.review_status == ReviewStatus.PENDING.value,
                )
            )
            or 0
        )

    todo = summarize_todo(
        {
            "companies": companies,
            "bid_files": bid_files,
            "pending_files": pending_files,
            "problem_files": problem_files,
            "analyzable_companies": analyzable_companies,
            "last_task": last_task,
        }
    )

    return {
        "company_count": len(companies),
        "company_limit": 20,
        "file_count": len(bid_files),
        "parsed_file_count": len(parsed_files),
        "analyzable_company_count": len(analyzable_companies),
        # 「待处理」拆成两个互不重叠的口径，避免与结果页的「待审核」数字互相矛盾：
        # - pending_issue_count：资料层面的问题（解析失败/部分成功、企业资料异常）
        # - pending_review_count：最新任务中尚待人工审核的证据条数
        "pending_issue_count": len(problem_files) + len(abnormal_companies),
        "pending_review_count": pending_review_count,
        "pending_issue_breakdown": {
            "files": len(problem_files),
            "companies": len(abnormal_companies),
        },
        "tender_file_count": len(tender_files),
        "todo": todo,
        "stages": stages,
    }


def summarize_todo(ctx: dict) -> dict:
    companies = ctx["companies"]
    bid_files = ctx["bid_files"]
    pending_files = ctx["pending_files"]
    problem_files = ctx["problem_files"]
    analyzable = ctx["analyzable_companies"]
    last_task = ctx["last_task"]

    def item(code: str, label: str) -> dict:
        return {"code": code, "label": label}

    if not companies:
        return item("add_company", "添加投标企业")
    if not bid_files:
        return item("upload_files", "上传企业文件")
    if pending_files:
        return item("parse_files", "开始解析")
    if last_task and last_task.status in ACTIVE_TASK_STATUSES:
        return item("view_progress", "查看分析进度")
    if last_task and last_task.status in FINISHED_TASK_STATUSES:
        return item("view_results", "查看分析结果")
    if problem_files:
        return item("check_parse", "检查解析结果")
    if len(analyzable) < 2:
        return item("confirm_companies", "至少需要 2 家可分析的企业")
    return item("auto_compare", "等待系统自动开始比对")


def _as_timestamp(value: datetime | None) -> float | None:
    """兼容 SQLite（naive）与 PostgreSQL（aware）时间比较。"""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def collect_todos(db: Session, project: Project, ctx: dict | None = None) -> list[dict]:
    """返回该项目的全部待办事项（可能多条），供全局工作台聚合。

    与 summarize_todo 并存：
    - summarize_todo 只给项目概览页一个「下一步」建议；
    - collect_todos 给出工作台用的完整待办清单。

    ctx 可传入工作台预取的聚合数据，避免逐项目查询造成 N+1；不传时自行查询。

    待办规则（唯一真源，工作台与项目页共用）：

    | code              | 类型           | 条件                                                       | 入口          |
    |-------------------|----------------|------------------------------------------------------------|---------------|
    | parse_failed      | 解析失败       | 有有效投标文件解析失败                                      | ?tab=parse    |
    | parse_partial     | 部分解析成功   | 有有效投标文件部分成功                                      | ?tab=parse    |
    | confirm_scope     | 未确认分析范围 | ≥2 家企业文件已可用但未确认，且没有运行中的分析任务          | ?tab=files    |
    | analysis_failed   | 分析任务失败   | 最近一个分析任务失败                                        | ?tab=task     |
    | pending_review    | 证据待审核     | 项目内存在待审核证据                                        | ?tab=results  |
    | report_not_exported | 报告未导出   | 有已完成任务但没有导出过报告                                | ?tab=report   |
    """
    if ctx is None:
        ctx = _todo_context(db, project)

    todos: list[dict] = []

    def item(
        code: str,
        type_label: str,
        title: str,
        detail: str,
        severity: str,
        link: str,
        created_at=None,
        status: str = "pending",
    ) -> None:
        todos.append(
            {
                "code": code,
                "type_label": type_label,
                "project_id": project.id,
                "project_name": project.project_name,
                "title": title,
                "detail": detail,
                "created_at": created_at,
                "status": status,
                "severity": severity,
                "link": link,
                "entity_type": "project",
                "entity_id": project.id,
            }
        )

    failed_files = ctx["failed_files"]
    if failed_files:
        item(
            "parse_failed",
            "解析失败",
            f"{len(failed_files)} 份投标文件解析失败",
            "、".join(file.file_name for file in failed_files[:5]),
            "high",
            f"#/projects/{project.id}?tab=parse",
            created_at=min((file.uploaded_at for file in failed_files if file.uploaded_at), default=None),
            status="failed",
        )

    partial_files = ctx["partial_files"]
    if partial_files:
        item(
            "parse_partial",
            "部分解析成功",
            f"{len(partial_files)} 份投标文件仅部分解析成功",
            "、".join(file.file_name for file in partial_files[:5]),
            "medium",
            f"#/projects/{project.id}?tab=parse",
            created_at=min((file.uploaded_at for file in partial_files if file.uploaded_at), default=None),
        )

    last_task = ctx["last_task"]
    running = last_task is not None and last_task.status in ACTIVE_TASK_STATUSES

    unconfirmed = ctx["unconfirmed_companies"]
    if len(unconfirmed) >= 2 and not running:
        item(
            "confirm_scope",
            "尚未确认分析范围",
            f"{len(unconfirmed)} 家企业资料尚未确认",
            "、".join(company.company_name for company in unconfirmed[:5]),
            "medium",
            f"#/projects/{project.id}?tab=files",
        )

    if last_task is not None and last_task.status == TaskStatus.FAILED.value:
        item(
            "analysis_failed",
            "分析任务失败",
            f"分析任务 #{last_task.task_no} 执行失败",
            last_task.error_message or "请到分析任务页查看执行日志",
            "high",
            f"#/projects/{project.id}?tab=task",
            created_at=last_task.created_at,
            status="failed",
        )

    pending_review = ctx["pending_review_count"]
    if pending_review:
        item(
            "pending_review",
            "证据待审核",
            f"{pending_review} 条异常证据待审核",
            "请到项目内的「比对结果」页集中审核",
            "medium",
            f"#/projects/{project.id}?tab=results",
            created_at=ctx.get("pending_review_at"),
        )

    reappeared = ctx.get("reappeared_evidence_count") or 0
    if reappeared:
        item(
            "evidence_reappeared",
            "结论需复核",
            f"上次已排除的 {reappeared} 条证据在最近一次分析中重新出现",
            "文件或规则变更后结论发生了变化，请复核",
            "high",
            f"#/projects/{project.id}?tab=results",
            created_at=(last_task.finished_at or last_task.created_at) if last_task else None,
        )

    finished = last_task is not None and last_task.status in FINISHED_TASK_STATUSES
    if finished and not ctx["exported"]:
        item(
            "report_not_exported",
            "报告尚未导出",
            f"分析任务 #{last_task.task_no} 已完成，报告尚未导出",
            "请到分析报告页导出 Excel 报告",
            "low",
            f"#/projects/{project.id}?tab=report",
        )

    return todos


def _todo_context(db: Session, project: Project) -> dict:
    """collect_todos 在没有预取数据时自行查询所需的聚合结果。"""
    bid_files = active_bid_files(db, project.id)
    companies = active_companies(db, project.id)
    last_task = db.scalars(
        select(AnalysisTask)
        .where(AnalysisTask.project_id == project.id)
        .order_by(AnalysisTask.created_at.desc())
        .limit(1)
    ).first()
    # 待办只统计最新任务的证据，历史任务的证据不再进入审核队列（见 task_scope）
    latest_task_id = last_task.id if last_task is not None else None
    pending_review = db.scalar(
        select(func.count())
        .select_from(ComparisonEvidence)
        .where(
            ComparisonEvidence.project_id == project.id,
            ComparisonEvidence.is_current.is_(True),
            ComparisonEvidence.analysis_task_id == latest_task_id,
            ComparisonEvidence.review_status == ReviewStatus.PENDING.value,
        )
    ) or 0
    pending_review_at = db.scalar(
        select(func.max(ComparisonEvidence.created_at)).where(
            ComparisonEvidence.project_id == project.id,
            ComparisonEvidence.is_current.is_(True),
            ComparisonEvidence.analysis_task_id == latest_task_id,
            ComparisonEvidence.review_status == ReviewStatus.PENDING.value,
        )
    )
    exported = bool(
        db.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "report.export", AuditLog.entity_id == project.id)
        )
    )
    reappeared = 0
    if last_task is not None and last_task.status in FINISHED_TASK_STATUSES:
        # 只在有历史任务时计算；task_diff 只读，失败不影响待办生成
        from app.services import results_service

        try:
            diff = results_service.task_diff(db, project, last_task.id)
            reappeared = len(diff["evidences"]["reappeared"])
        except Exception:
            reappeared = 0

    return {
        "failed_files": [
            f for f in bid_files if f.parse_status == FileParseStatus.FAILED.value
        ],
        "partial_files": [
            f for f in bid_files if f.parse_status == FileParseStatus.PARTIAL.value
        ],
        "unconfirmed_companies": [
            c
            for c in companies
            if c.confirmed_at is None
            and any(
                f.parse_status in PARSED_FILE_STATUSES
                for f in bid_files
                if f.company_id == c.id
            )
        ],
        "last_task": last_task,
        "pending_review_count": pending_review,
        "pending_review_at": pending_review_at,
        "reappeared_evidence_count": reappeared,
        "exported": exported,
    }


def _analysis_coverage_incomplete(task: AnalysisTask) -> bool:
    """任务是否「跑完了但某个维度没有完整覆盖」。

    目前只有价格维度存在这种情形：没识别到任何报价（no_quote）或部分企业
    未识别（recognized < expected）。文本/人员维度的进度有 total/done，
    部分失败会体现在任务状态 partial 上，不需要在这里重复判断。
    """
    progress = task.progress or {}
    coverage = ((progress.get("price") or {}).get("coverage")) or {}
    if not coverage:
        return False
    expected = int(coverage.get("expected") or 0)
    recognized = int(coverage.get("recognized") or 0)
    if coverage.get("status") == "no_quote":
        return True
    return expected > 0 and recognized < expected


def refresh_project_status(db: Session, project: Project) -> str:
    if project.status == ProjectStatus.ARCHIVED.value:
        return project.status

    tasks = list(
        db.scalars(
            select(AnalysisTask)
            .where(AnalysisTask.project_id == project.id)
            .order_by(AnalysisTask.created_at.desc())
        )
    )
    bid_files = active_bid_files(db, project.id)
    companies = active_companies(db, project.id)

    if any(t.status in ACTIVE_TASK_STATUSES for t in tasks):
        project.status = ProjectStatus.ANALYZING.value
        return project.status

    latest_finished = next((t for t in tasks if t.status in FINISHED_TASK_STATUSES), None)
    has_parse_work = any(f.parse_status in UNFINISHED_FILE_STATUSES for f in bid_files)

    if latest_finished and not has_parse_work:
        finished_at = _as_timestamp(latest_finished.finished_at)
        changed_after_analysis = any(
            _as_timestamp(f.updated_at) is not None
            and finished_at is not None
            and _as_timestamp(f.updated_at) > finished_at
            for f in bid_files
        )
        if not changed_after_analysis:
            project.status = (
                ProjectStatus.ANALYZED_PARTIAL.value
                if _analysis_coverage_incomplete(latest_finished)
                else ProjectStatus.ANALYZED.value
            )
            return project.status

    ready_companies = sum(
        1
        for c in companies
        if c.status in ANALYZABLE_COMPANY_STATUSES and c.participate_analysis
    )
    all_files_parsed = bool(bid_files) and all(
        f.parse_status in PARSED_FILE_STATUSES | {FileParseStatus.FAILED.value} for f in bid_files
    )
    if ready_companies >= 2 and all_files_parsed:
        project.status = ProjectStatus.READY.value
    else:
        project.status = ProjectStatus.PENDING.value
    return project.status


def refresh_company_status(db: Session, company: Company) -> str:
    files = list(
        db.scalars(
            select(OriginalFile).where(
                OriginalFile.company_id == company.id,
                OriginalFile.kind == FileKind.BID.value,
                OriginalFile.is_active.is_(True),
            )
        )
    )
    if not files:
        company.status = CompanyStatus.INCOMPLETE.value
        return company.status

    statuses = {f.parse_status for f in files}
    if statuses & {FileParseStatus.UPLOADING.value, FileParseStatus.PENDING.value}:
        company.status = CompanyStatus.PENDING_PARSE.value
    elif FileParseStatus.PARSING.value in statuses:
        company.status = CompanyStatus.PARSING.value
    elif statuses & {FileParseStatus.FAILED.value}:
        company.status = CompanyStatus.ABNORMAL.value
    elif statuses <= PARSED_FILE_STATUSES:
        if company.confirmed_at:
            company.status = CompanyStatus.ANALYZABLE.value
        else:
            company.status = CompanyStatus.PENDING_CONFIRM.value
    else:
        company.status = CompanyStatus.PENDING_PARSE.value
    return company.status


def company_summary(company: Company, files: list[OriginalFile]) -> dict:
    parsed = [f for f in files if f.parse_status in PARSED_FILE_STATUSES]
    return {
        "id": company.id,
        "project_id": company.project_id,
        "company_name": company.company_name,
        "credit_code": company.credit_code,
        "credit_code_type": company.credit_code_type or "uscc",
        "remark": company.remark,
        "status": company.status,
        "participate_analysis": company.participate_analysis,
        "confirmed": company.confirmed_at is not None,
        "file_count": len(files),
        "total_pages": sum(f.page_count for f in files),
        "parsed_file_count": len(parsed),
        "failed_file_count": sum(
            1 for f in files if f.parse_status == FileParseStatus.FAILED.value
        ),
        "partial_file_count": sum(
            1 for f in files if f.parse_status == FileParseStatus.PARTIAL.value
        ),
        "logical_document_status": (
            company.logical_document.status if company.logical_document else "not_generated"
        ),
        "created_at": company.created_at,
        "updated_at": company.updated_at,
    }



def purge_project(db: Session, project: Project) -> dict:
    """物理删除项目及其全部关联数据（不可恢复）。

    「删除项目」默认是软删除（``deleted_at``），原始资料与历史证据仍留在库里——
    这对客户注销、测试数据清理、合规删除是不够的（QA 首轮第 8 条）。

    删除顺序按外键依赖从叶子到根，**显式**覆盖模型与迁移里的全部外键
    （PostgreSQL 会严格校验，不能指望 SQLite 默认的宽松行为）：

    审核记录 / 参与企业 / 模板片段 → 证据 → 文本相似结果 / 维度结果 / 企业快照
    → 企业组合 → 分析任务日志 / 分析任务 → 逻辑标书条目 / 版本 / 标书
    → 文本块 / 页面 / 原始文件 → 报价分项 / 报价 → 项目成员 → 企业 → 项目。

    自引用与无外键的引用（``cluster_lead_id``、``superseded_by_id``、
    ``current_version_id``、``tender_file_version_id``）先置空，避免悬空。

    磁盘文件在全部数据库操作 ``flush()`` 通过后才删除；单个文件删除失败不阻断
    数据库清理。审计日志不删：``audit_log`` 没有外键，保留删除动作本身的记录，
    便于事后追溯「谁在什么时候彻底删除了哪个项目」。
    """
    from sqlalchemy import delete, or_, update

    from app.models import (
        AnalysisCompanySnapshot,
        AnalysisPairResult,
        AnalysisTaskLog,
        ComparisonPair,
        DocumentBlock,
        DocumentPage,
        EvidenceParticipant,
        LogicalDocument,
        LogicalDocumentItem,
        LogicalDocumentVersion,
        PriceItem,
        PriceQuote,
        ProjectMember,
        ReviewRecord,
        TemplateFragment,
        TextSimilarityResult,
    )
    from app.storage import get_storage

    project_id = project.id
    stats = {
        "files": 0,
        "evidence": 0,
        "tasks": 0,
        "companies": 0,
        "quotes": 0,
        "price_items": 0,
        "members": 0,
    }

    def _discard(model, condition) -> None:
        db.execute(delete(model).where(condition))
        db.flush()

    # ---- 先收集 ID 与存储键，后续按依赖顺序删除 ----
    files = list(
        db.scalars(select(OriginalFile).where(OriginalFile.project_id == project_id))
    )
    file_ids = [file.id for file in files]
    storage_keys = [file.storage_key for file in files]
    page_ids = (
        list(
            db.scalars(
                select(DocumentPage.id).where(DocumentPage.original_file_id.in_(file_ids))
            )
        )
        if file_ids
        else []
    )

    task_ids = list(
        db.scalars(select(AnalysisTask.id).where(AnalysisTask.project_id == project_id))
    )
    pair_ids = (
        list(
            db.scalars(
                select(ComparisonPair.id).where(
                    ComparisonPair.analysis_task_id.in_(task_ids)
                )
            )
        )
        if task_ids
        else []
    )

    evidence_clause = ComparisonEvidence.project_id == project_id
    if task_ids:
        evidence_clause = or_(
            evidence_clause, ComparisonEvidence.analysis_task_id.in_(task_ids)
        )
    if pair_ids:
        evidence_clause = or_(
            evidence_clause, ComparisonEvidence.comparison_pair_id.in_(pair_ids)
        )
    evidence_ids = list(
        db.scalars(select(ComparisonEvidence.id).where(evidence_clause))
    )

    doc_ids = list(
        db.scalars(select(LogicalDocument.id).where(LogicalDocument.project_id == project_id))
    )
    version_ids = (
        list(
            db.scalars(
                select(LogicalDocumentVersion.id).where(
                    LogicalDocumentVersion.logical_document_id.in_(doc_ids)
                )
            )
        )
        if doc_ids
        else []
    )
    company_ids = list(
        db.scalars(select(Company.id).where(Company.project_id == project_id))
    )
    quote_ids = list(
        db.scalars(select(PriceQuote.id).where(PriceQuote.project_id == project_id))
    )
    price_item_ids = list(
        db.scalars(select(PriceItem.id).where(PriceItem.project_id == project_id))
    )
    member_ids = list(
        db.scalars(select(ProjectMember.id).where(ProjectMember.project_id == project_id))
    )

    stats.update(
        {
            "files": len(file_ids),
            "evidence": len(evidence_ids),
            "tasks": len(task_ids),
            "companies": len(company_ids),
            "quotes": len(quote_ids),
            "price_items": len(price_item_ids),
            "members": len(member_ids),
        }
    )

    # ---- 1. 先置空自引用 / 无外键的悬空引用 ----
    if evidence_ids:
        db.execute(
            update(ComparisonEvidence)
            .where(ComparisonEvidence.id.in_(evidence_ids))
            .values(cluster_lead_id=None)
        )
    if file_ids:
        # 替换文件链：superseded_by_id 在模型里没有外键，但置空避免悬空。
        db.execute(
            update(OriginalFile)
            .where(OriginalFile.id.in_(file_ids))
            .values(superseded_by_id=None)
        )
    if doc_ids:
        db.execute(
            update(LogicalDocument)
            .where(LogicalDocument.id.in_(doc_ids))
            .values(current_version_id=None)
        )
    if task_ids:
        db.execute(
            update(AnalysisTask)
            .where(AnalysisTask.id.in_(task_ids))
            .values(tender_file_version_id=None)
        )
    db.flush()

    # ---- 2. 证据的子表：审核记录、参与企业 ----
    if evidence_ids:
        _discard(ReviewRecord, ReviewRecord.evidence_id.in_(evidence_ids))
        _discard(EvidenceParticipant, EvidenceParticipant.evidence_id.in_(evidence_ids))

    # ---- 3. 模板片段：项目级 / 来源于本项目的一并删除；全局片段解除证据引用 ----
    _discard(
        TemplateFragment,
        or_(
            TemplateFragment.project_id == project_id,
            TemplateFragment.source_project_id == project_id,
        ),
    )
    if evidence_ids:
        db.execute(
            update(TemplateFragment)
            .where(TemplateFragment.source_evidence_id.in_(evidence_ids))
            .values(source_evidence_id=None)
        )
        db.flush()

    # ---- 4. 证据 ----
    if evidence_ids:
        _discard(ComparisonEvidence, ComparisonEvidence.id.in_(evidence_ids))

    # ---- 5. 分析任务的下级结果：文本相似 / 维度结果 / 企业快照 ----
    similarity_clause = None
    if task_ids:
        similarity_clause = TextSimilarityResult.analysis_task_id.in_(task_ids)
    if pair_ids:
        pair_clause = TextSimilarityResult.pair_id.in_(pair_ids)
        similarity_clause = (
            pair_clause if similarity_clause is None else or_(similarity_clause, pair_clause)
        )
    if similarity_clause is not None:
        _discard(TextSimilarityResult, similarity_clause)
    if pair_ids:
        _discard(AnalysisPairResult, AnalysisPairResult.pair_id.in_(pair_ids))
    if task_ids:
        _discard(
            AnalysisCompanySnapshot,
            AnalysisCompanySnapshot.task_id.in_(task_ids),
        )

    # ---- 6. 企业组合 ----
    if pair_ids:
        _discard(ComparisonPair, ComparisonPair.id.in_(pair_ids))

    # ---- 7. 分析任务日志与任务 ----
    if task_ids:
        _discard(AnalysisTaskLog, AnalysisTaskLog.task_id.in_(task_ids))
        _discard(AnalysisTask, AnalysisTask.id.in_(task_ids))

    # ---- 8. 逻辑标书条目 → 版本 → 标书 ----
    if version_ids:
        _discard(
            LogicalDocumentItem,
            LogicalDocumentItem.logical_document_version_id.in_(version_ids),
        )
        _discard(LogicalDocumentVersion, LogicalDocumentVersion.id.in_(version_ids))
    if doc_ids:
        _discard(LogicalDocument, LogicalDocument.id.in_(doc_ids))

    # ---- 9. 文本块 → 页面 → 原始文件 ----
    if page_ids:
        _discard(DocumentBlock, DocumentBlock.document_page_id.in_(page_ids))
        _discard(DocumentPage, DocumentPage.id.in_(page_ids))
    if file_ids:
        _discard(OriginalFile, OriginalFile.id.in_(file_ids))

    # ---- 10. 报价分项 → 报价 → 项目成员 → 企业 ----
    if price_item_ids:
        _discard(PriceItem, PriceItem.id.in_(price_item_ids))
    if quote_ids:
        _discard(PriceQuote, PriceQuote.id.in_(quote_ids))
    if member_ids:
        _discard(ProjectMember, ProjectMember.id.in_(member_ids))
    if company_ids:
        _discard(Company, Company.id.in_(company_ids))

    # ---- 11. 项目本身 ----
    db.delete(project)
    db.flush()

    # ---- 12. 数据库全部 flush 通过后再删磁盘文件；单文件失败不阻断清理 ----
    storage = get_storage()
    for key in storage_keys:
        try:
            storage.delete(key)
        except Exception:  # 存储不可用时仍继续，数据库记录已清理
            pass

    return stats
