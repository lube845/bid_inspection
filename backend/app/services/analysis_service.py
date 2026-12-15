from __future__ import annotations

import hashlib
import logging
from itertools import combinations

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.analysis.anomalies import (
    DEFAULT_TYPO_TERMS,
    build_anomaly_evidences,
    extract_anomalies,
    _batch_common_terms,
)
from app.analysis.base import EvidenceDraft
from app.analysis.clustering import assign_clusters
from app.analysis.structure import (
    build_structure_evidence,
    build_structure_fingerprint_with_images,
    compare_structures,
)
from app.analysis.baseline import TenderBaseline
from app.analysis.chunking import TextChunk, build_chunks
from app.analysis.personnel import (
    PersonOccurrence,
    build_personnel_evidences,
    extract_people,
)
from app.analysis.price import (
    QUALITY_RULES,
    Quote,
    analyze_prices,
    analyze_quote_quality,
    analyze_total_sum_mismatch,
    build_price_evidences,
    extract_quote,
    quote_from_snapshot,
)
from app.analysis.forensics import (
    build_file_fingerprint_evidence,
    build_image_evidence,
    build_metadata_evidence,
    build_rsid_evidence,
)
from app.analysis import image_hash
from app.analysis.facts import build_fact_conflict_evidences, extract_facts
from app.analysis.line_items import (
    build_line_item_evidence,
    build_proportional_evidence,
    compare_line_items,
    compare_proportional,
    extract_line_items,
    price_rows_to_line_items,
)
from app.analysis.risk import max_risk, personnel_risk, price_risk, text_risk
from app.analysis.sources import BlockRef, load_company_blocks
from app.analysis.template import TemplateProfile, build_template_profile
from app.analysis.text_similarity import (
    TextIndex,
    summarize_drafts,
    build_semantic_evidences,
    build_tender_baseline,
    build_text_evidences,
    match_chunks,
    supplement_semantic_matches,
)
from app.analysis.thresholds import price_thresholds, text_thresholds
from app.core.config import settings
from app.models import (
    AnalysisCompanySnapshot,
    AnalysisPairResult,
    AnalysisTask,
    AnalysisTaskLog,
    Company,
    ComparisonEvidence,
    ComparisonPair,
    EvidenceParticipant,
    OriginalFile,
    PriceQuote,
    Project,
    TemplateFragment,
    TextSimilarityResult,
    User,
)
from app.models.base import utcnow
from app.models.enums import (
    CompanyStatus,
    Dimension,
    EvidenceType,
    FileParseStatus,
    PairStatus,
    ProjectStatus,
    ReviewStatus,
    RiskLevel,
    TaskStatus,
)
from app.schemas.analysis import StartAnalysisRequest
from app.services import (
    audit,
    document_forensics,
    document_metadata,
    logical_document_service,
    project_service,
    quote_service,
    rule_service,
    staleness,
    template_service,
)
from app.services.project_service import FINISHED_TASK_STATUSES
from app.services.semantic import NullSemanticProvider, build_semantic_provider
from app.storage import get_storage
from app.workers import dispatch


class AnalysisValidationError(Exception):
    def __init__(self, message: str, errors: list[dict] | None = None, warnings: list[dict] | None = None):
        super().__init__(message)
        self.errors = errors or [{"code": "invalid", "message": message}]
        self.warnings = warnings or []


logger = logging.getLogger(__name__)

PARSED_STATUSES = {FileParseStatus.SUCCESS.value, FileParseStatus.PARTIAL.value}
PENDING_STATUSES = {
    FileParseStatus.UPLOADING.value,
    FileParseStatus.PENDING.value,
    FileParseStatus.PARSING.value,
}
ALL_DIMENSIONS = [d.value for d in Dimension]


def _validation(code: str, message: str, level: str = "error") -> dict:
    return {"code": code, "message": message, "level": level}


def prepare(db: Session, project: Project, company_ids: list[str] | None = None) -> dict:
    companies = project_service.active_companies(db, project.id)
    files_by_company: dict[str, list[OriginalFile]] = {}
    for file in project_service.active_bid_files(db, project.id):
        files_by_company.setdefault(file.company_id, []).append(file)
    for files in files_by_company.values():
        files.sort(key=lambda f: (f.sort_order, f.uploaded_at))

    tender_files = project_service.active_tender_files(db, project.id)
    errors: list[dict] = []
    warnings: list[dict] = []

    company_rows = []
    default_selected: list[str] = []
    for company in companies:
        files = files_by_company.get(company.id, [])
        usable = [f for f in files if f.parse_status in PARSED_STATUSES]
        pending = [f for f in files if f.parse_status in PENDING_STATUSES]
        failed = [f for f in files if f.parse_status == FileParseStatus.FAILED.value]
        partial = [f for f in files if f.parse_status == FileParseStatus.PARTIAL.value]
        company_warnings: list[str] = []
        if pending:
            company_warnings.append(f"{len(pending)} 份文件尚未解析完成")
        if failed:
            company_warnings.append(f"{len(failed)} 份文件解析失败，将不参与分析")
        if partial:
            company_warnings.append(f"{len(partial)} 份文件部分解析成功，结果可能不完整")
        if not usable:
            company_warnings.append("没有可用于分析的文件")
        if not company.confirmed_at and usable:
            company_warnings.append("企业资料尚未人工确认")

        selectable = bool(usable) and not pending
        if selectable and company.participate_analysis and company.status in {
            CompanyStatus.ANALYZABLE.value,
            CompanyStatus.PENDING_CONFIRM.value,
        }:
            default_selected.append(company.id)

        company_rows.append(
            {
                "id": company.id,
                "company_name": company.company_name,
                "status": company.status,
                "participate_analysis": company.participate_analysis,
                "confirmed": company.confirmed_at is not None,
                "file_count": len(files),
                "usable_file_count": len(usable),
                "total_pages": sum(f.page_count for f in files),
                "selectable": selectable,
                "warnings": company_warnings,
            }
        )

    selectable_ids = {row["id"] for row in company_rows if row["selectable"]}
    if company_ids is not None:
        selected_ids = [cid for cid in company_ids if cid in selectable_ids]
    else:
        selected_ids = default_selected
        if len(selected_ids) < 2:
            selected_ids = [row["id"] for row in company_rows if row["selectable"] and row["participate_analysis"]]

    selected_companies = [c for c in companies if c.id in set(selected_ids)]
    selected_files = [f for cid in selected_ids for f in files_by_company.get(cid, []) if f.parse_status in PARSED_STATUSES]

    if len(selected_companies) < 2:
        errors.append(_validation("min_companies", "至少需要选择 2 家资料完整的投标企业"))
    for company in selected_companies:
        files = files_by_company.get(company.id, [])
        if any(f.parse_status in PENDING_STATUSES for f in files):
            errors.append(
                _validation("files_unstable", f"企业“{company.company_name}”仍有文件处于上传或解析中")
            )
        if not any(f.parse_status in PARSED_STATUSES for f in files):
            errors.append(
                _validation("no_usable_file", f"企业“{company.company_name}”没有可用于分析的文件")
            )
        failed_count = sum(
            1 for f in files if f.parse_status == FileParseStatus.FAILED.value
        )
        if failed_count:
            warnings.append(
                _validation(
                    "failed_files",
                    f"企业“{company.company_name}”有 {failed_count} 份文件解析失败，这些文件将不参与本次分析",
                    "warning",
                )
            )
        if any(f.parse_status == FileParseStatus.PARTIAL.value for f in files):
            warnings.append(
                _validation(
                    "partial_parse",
                    f"企业“{company.company_name}”存在部分解析成功的文件，继续分析可能导致结果不完整",
                    "warning",
                )
            )
    if not tender_files:
        warnings.append(
            _validation(
                "no_tender",
                "当前未上传招标文件，本次分析不执行招标文件公共内容排除",
                "info",
            )
        )

    pair_count = len(selected_companies) * (len(selected_companies) - 1) // 2
    return {
        "project_id": project.id,
        "tender": {
            "uploaded": bool(tender_files),
            "files": [
                {
                    "id": f.id,
                    "file_name": f.file_name,
                    "page_count": f.page_count,
                    "parse_status": f.parse_status,
                }
                for f in tender_files
            ],
            "exclusion_default": bool(tender_files),
        },
        "companies": company_rows,
        "selected_company_ids": [c.id for c in selected_companies],
        "dimensions": ALL_DIMENSIONS,
        "summary": {
            "participant_count": len(selected_companies),
            "file_count": len(selected_files),
            "pair_count": pair_count,
            "dimension_count": len(ALL_DIMENSIONS),
        },
        "errors": errors,
        "warnings": warnings,
        "can_start": not errors,
    }


def create_task(
    db: Session,
    project: Project,
    payload,
    actor: User | None = None,
) -> AnalysisTask:
    dimensions = payload.dimensions or ALL_DIMENSIONS
    if not dimensions:
        raise AnalysisValidationError("至少选择一个分析维度")

    running = db.scalar(
        select(AnalysisTask.id)
        .where(
            AnalysisTask.project_id == project.id,
            AnalysisTask.status.in_([TaskStatus.QUEUED.value, TaskStatus.RUNNING.value]),
        )
        .limit(1)
    )
    if running:
        raise AnalysisValidationError("项目已有分析任务正在执行，请等待完成或取消后再启动")

    companies = project_service.active_companies(db, project.id)
    company_map = {c.id: c for c in companies}
    selected_ids = payload.company_ids or [
        c.id
        for c in companies
        if c.participate_analysis
        and c.status in {CompanyStatus.ANALYZABLE.value, CompanyStatus.PENDING_CONFIRM.value}
    ]
    selected_ids = list(dict.fromkeys(selected_ids))
    selected = [company_map[cid] for cid in selected_ids if cid in company_map]

    if len(selected) < 2:
        raise AnalysisValidationError("至少需要选择 2 家投标企业")

    files_by_company: dict[str, list[OriginalFile]] = {}
    for file in project_service.active_bid_files(db, project.id):
        files_by_company.setdefault(file.company_id, []).append(file)

    errors: list[dict] = []
    warnings: list[dict] = []
    snapshot_companies: list[dict] = []

    for company in selected:
        if not company.company_name.strip():
            errors.append(_validation("empty_name", f"企业 {company.id} 名称不能为空"))
        all_files = files_by_company.get(company.id, [])
        if any(f.parse_status in PENDING_STATUSES for f in all_files):
            errors.append(
                _validation("files_unstable", f"企业“{company.company_name}”仍有文件处于上传或解析中")
            )
        requested = None
        if payload.company_file_ids and company.id in payload.company_file_ids:
            requested = set(payload.company_file_ids[company.id])
        usable = [
            f
            for f in all_files
            if f.parse_status in PARSED_STATUSES and (requested is None or f.id in requested)
        ]
        usable.sort(key=lambda f: (f.sort_order, f.uploaded_at))
        if requested is not None:
            missing = requested - {f.id for f in usable}
            if missing:
                errors.append(
                    _validation("invalid_file", f"企业“{company.company_name}”选择了不可用的文件")
                )
        if not usable:
            errors.append(
                _validation("no_usable_file", f"企业“{company.company_name}”没有可参与分析的文件")
            )
            continue
        partial = [f for f in usable if f.parse_status == FileParseStatus.PARTIAL.value]
        if partial:
            warnings.append(
                _validation(
                    "partial_parse",
                    f"企业“{company.company_name}”有 {len(partial)} 份文件部分解析成功，继续分析可能导致结果不完整",
                    "warning",
                )
            )
        failed_files = [
            f for f in all_files if f.parse_status == FileParseStatus.FAILED.value
        ]
        if failed_files:
            warnings.append(
                _validation(
                    "failed_files",
                    f"企业“{company.company_name}”有 {len(failed_files)} 份文件解析失败，未纳入本次分析",
                    "warning",
                )
            )
        # 存量文件是在元数据提取功能上线前解析的，doc_metadata 还是空。
        # 这里按需补取一次并落库，用户不必为了取证维度重新解析全部文件。
        for file in usable:
            if not file.doc_metadata:
                file.doc_metadata = _extract_file_metadata(file)

        version = logical_document_service.rebuild_logical_document(db, company)
        snapshot_companies.append(
            {
                "company_id": company.id,
                "company_name": company.company_name,
                "logical_document_version_id": version.id if version else None,
                "file_ids": [f.id for f in usable],
                "files": [
                    {
                        "id": f.id,
                        "file_name": f.file_name,
                        "version": f.version,
                        "file_hash": f.file_hash,
                        "page_count": f.page_count,
                        "parse_status": f.parse_status,
                        # 元数据随任务快照固化：之后重新解析或替换文件，
                        # 本次任务的取证结论仍可复现。
                        "doc_metadata": f.doc_metadata or {},
                    }
                    for f in usable
                ],
                "total_pages": sum(f.page_count for f in usable),
                "complete": not partial,
            }
        )

    if errors:
        raise AnalysisValidationError("分析启动校验未通过", errors=errors, warnings=warnings)
    if warnings and not payload.confirm_partial:
        raise AnalysisValidationError(
            "存在部分解析成功的文件，需要确认后才能继续分析",
            errors=[_validation("needs_confirmation", "请确认部分解析结果后继续")],
            warnings=warnings,
        )

    tender_files = project_service.active_tender_files(db, project.id)
    tender_file_version_id = (
        tender_files[0].id if (payload.exclude_tender_public_content and tender_files) else None
    )
    # 固化招标正文指纹：之后重新解析（典型：开启 OCR 后扫描件识别成功）会改变
    # 正文，但文件 id 不变；只有指纹才能判断「公共内容排除基准」是否已过期。
    tender_signature = _tender_content_signature(tender_files[0]) if tender_file_version_id else None
    if payload.exclude_tender_public_content and not tender_files:
        warnings.append(
            _validation("no_tender", "未上传招标文件，跳过公共内容排除", "info")
        )

    task_no = (
        db.scalar(
            select(AnalysisTask.task_no)
            .where(AnalysisTask.project_id == project.id)
            .order_by(AnalysisTask.task_no.desc())
            .limit(1)
        )
        or 0
    ) + 1

    pair_total = len(selected) * (len(selected) - 1) // 2
    progress = {}
    for dimension in dimensions:
        if dimension == Dimension.PRICE.value:
            progress[dimension] = {"done": 0, "total": 1, "status": "pending", "failed": 0}
        else:
            progress[dimension] = {
                "done": 0,
                "total": pair_total,
                "status": "pending",
                "failed": 0,
            }

    # 固化本次分析使用的检测规则版本（PRD 5.4 / 4.13.3）：
    # 之后即使规则被修改，历史任务重跑时仍使用启动时的这一版规则。
    rule_snapshot = rule_service.active_snapshot(db)
    thresholds = rule_service.resolve_thresholds(rule_snapshot)
    # 人工报价在启动时固化：之后即使报价被改，本任务仍用启动时那一版。
    # 自动抽取的报价要等拿到文本块后才能补，由 _ensure_price_snapshot 在运行期补齐。
    price_snapshot = _build_manual_price_snapshot(db, project.id, selected)

    task = AnalysisTask(
        project_id=project.id,
        task_no=task_no,
        status=TaskStatus.QUEUED.value,
        analysis_config={
            "dimensions": dimensions,
            "exclude_tender_public_content": payload.exclude_tender_public_content,
            "confirm_partial": payload.confirm_partial,
            "thresholds": thresholds,
            "rule_versions": rule_snapshot,
            "price_snapshot": price_snapshot,
            "tender_signature": tender_signature,
        },
        tender_file_version_id=tender_file_version_id,
        company_snapshot={
            "companies": snapshot_companies,
            "dimensions": dimensions,
            "exclude_tender_public_content": payload.exclude_tender_public_content,
        },
        algorithm_version=settings.algorithm_version,
        progress=progress,
        created_by=actor.id if actor else None,
        template_snapshot=_build_template_snapshot(db, project.id),
    )
    db.add(task)
    db.flush()

    for item in snapshot_companies:
        db.add(
            AnalysisCompanySnapshot(
                task_id=task.id,
                company_id=item["company_id"],
                company_name=item["company_name"],
                logical_document_version_id=item["logical_document_version_id"],
                file_ids=item["file_ids"],
                files=item["files"],
                total_pages=item["total_pages"],
                complete=item["complete"],
            )
        )

    for company_a, company_b in combinations(selected, 2):
        db.add(
            ComparisonPair(
                analysis_task_id=task.id,
                company_a_id=company_a.id,
                company_b_id=company_b.id,
                status=PairStatus.PENDING.value,
            )
        )

    for company in selected:
        company.confirmed_at = utcnow()
        company.participate_analysis = True
        project_service.refresh_company_status(db, company)

    project.status = ProjectStatus.ANALYZING.value
    _log(db, task, f"分析任务已创建，参与企业 {len(selected)} 家，企业组合 {pair_total} 组")
    audit.log_audit(
        db,
        "analysis.create",
        "analysis_task",
        task.id,
        actor,
        {"task_no": task_no, "companies": len(selected), "dimensions": dimensions},
    )
    db.commit()
    db.refresh(task)
    return task


def _log(db: Session, task: AnalysisTask, message: str, level: str = "info") -> None:
    db.add(AnalysisTaskLog(task_id=task.id, level=level, message=message))


def _files_signature(files: list[OriginalFile]) -> tuple:
    """参与比对的文件集合签名，用于判断是否需要重新比对。"""
    return tuple(sorted((f.company_id or "", f.id, f.version or 0) for f in files))


def _task_signature(task: AnalysisTask) -> tuple:
    """从任务快照还原文件集合签名。"""
    snapshot = task.company_snapshot or {}
    items = []
    for company in snapshot.get("companies", []):
        for item in company.get("files", []):
            items.append((company.get("company_id", ""), item.get("id", ""), item.get("version", 0)))
    return tuple(sorted(items))


def auto_start_if_ready(db: Session, project: Project, actor: User | None = None) -> AnalysisTask | None:
    """投标文件全部解析完成后自动发起两两比对。

    规则是「上传即比对」：所有解析完成、且标记为参与分析的企业全部进入比对，
    不需要人工勾选企业或分析维度；比对范围与上次任务完全一致时不重复发起。
    """
    # 锁住项目行：多份文件并行解析结束时，只允许其中一个事务真正发起比对
    db.execute(select(Project.id).where(Project.id == project.id).with_for_update())
    try:
        return _auto_start_locked(db, project, actor)
    except AnalysisValidationError:
        db.rollback()
        return None
    finally:
        # create_task 内部已提交；走到这里说明没有创建任务，需要释放行锁
        db.rollback()


def _auto_start_locked(db: Session, project: Project, actor: User | None) -> AnalysisTask | None:
    bid_files = project_service.active_bid_files(db, project.id)
    if any(f.parse_status in PENDING_STATUSES for f in bid_files):
        return None  # 还有文件处于上传/解析中，等全部解析完再比对
    usable = [f for f in bid_files if f.parse_status in PARSED_STATUSES]
    company_ids = [
        company.id
        for company in project_service.active_companies(db, project.id)
        if company.participate_analysis
        and any(f.company_id == company.id for f in usable)
    ]
    if len(company_ids) < 2:
        return None

    running = db.scalar(
        select(AnalysisTask.id)
        .where(
            AnalysisTask.project_id == project.id,
            AnalysisTask.status.in_([TaskStatus.QUEUED.value, TaskStatus.RUNNING.value]),
        )
        .limit(1)
    )
    if running:
        return None

    signature = _files_signature(usable)
    last_task = db.scalar(
        select(AnalysisTask)
        .where(AnalysisTask.project_id == project.id)
        .order_by(AnalysisTask.task_no.desc())
        .limit(1)
    )
    if (
        last_task
        and last_task.status in FINISHED_TASK_STATUSES
        and _task_signature(last_task) == signature
    ):
        return None  # 与上次比对内容一致，无需重复发起

    request = StartAnalysisRequest(
        company_ids=company_ids,
        dimensions=list(ALL_DIMENSIONS),
        exclude_tender_public_content=True,
        confirm_partial=True,
    )
    task = create_task(db, project, request, actor)
    dispatch.enqueue_analysis(task.id)
    return task


def _set_progress(task: AnalysisTask, dimension: str, **values) -> None:
    """JSON 列的嵌套字段不会自动被 SQLAlchemy 跟踪，必须整体赋值。"""
    progress = dict(task.progress or {})
    entry = dict(progress.get(dimension) or {})
    entry.update(values)
    progress[dimension] = entry
    task.progress = progress


def _persist_text_results(
    db: Session,
    task: AnalysisTask,
    pair: ComparisonPair,
    matches: list,
) -> None:
    """按文本块对保存 Jaccard 结果（同一块对有多条局部证据时聚合为一条）。"""
    aggregated: dict[tuple[str, str], dict] = {}
    for match in matches:
        key = (match.chunk_a.chunk_id, match.chunk_b.chunk_id)
        entry = aggregated.get(key)
        if entry is None:
            aggregated[key] = {
                "match": match,
                "matched_chars": match.matched_chars,
                "max_local_ratio": match.local_ratio,
                "excluded_by_tender": match.excluded_by_tender,
            }
            continue
        entry["matched_chars"] = max(entry["matched_chars"], match.matched_chars)
        entry["max_local_ratio"] = max(entry["max_local_ratio"], match.local_ratio)
        entry["excluded_by_tender"] = entry["excluded_by_tender"] or match.excluded_by_tender

    for entry in aggregated.values():
        match = entry["match"]
        db.add(
            TextSimilarityResult(
                analysis_task_id=task.id,
                pair_id=pair.id,
                company_a_id=pair.company_a_id,
                company_b_id=pair.company_b_id,
                chunk_a_id=match.chunk_a.chunk_id,
                chunk_b_id=match.chunk_b.chunk_id,
                file_a_id=match.chunk_a.file_id,
                file_b_id=match.chunk_b.file_id,
                # 历史字段名保留：jaccard 列现在存所在的整块相似度（展示参考），
                # 真实定级使用局部一致度（max_local_ratio / evidence_data）。
                jaccard_similarity=match.chunk_similarity,
                effective_similarity=match.effective_similarity,
                containment=match.chunk_similarity,
                intersection_size=match.matched_chars,
                # 融合后的证据可以跨多个块，union 取合并片段长度，避免出现
                # intersection > union 的自相矛盾数据。
                union_size=max(
                    len(match.text),
                    len(match.text_b),
                    match.matched_chars,
                ),
                effective_intersection_size=entry["matched_chars"],
                effective_union_size=max(
                    len(match.text),
                    len(match.text_b),
                    entry["matched_chars"],
                ),
                baseline_ratio=match.public_ratio,
                matched_chars=entry["matched_chars"],
                max_local_ratio=entry["max_local_ratio"],
                excluded_by_tender=entry["excluded_by_tender"],
                localization_status=match.localization_status,
                algorithm_version=settings.algorithm_version,
            )
        )


def _draft_to_evidence(
    db: Session,
    task: AnalysisTask,
    pair: ComparisonPair | None,
    draft: EvidenceDraft,
    participants: list[tuple[str, str, str, dict | None]],
) -> ComparisonEvidence:
    evidence = ComparisonEvidence(
        project_id=task.project_id,
        analysis_task_id=task.id,
        comparison_pair_id=pair.id if pair else None,
        evidence_type=draft.evidence_type,
        evidence_subtype=draft.subtype,
        severity=draft.severity,
        summary=draft.summary,
        evidence_data=draft.evidence_data,
        source_a=draft.source_a,
        source_b=draft.source_b,
        algorithm_version=settings.algorithm_version,
        review_status=ReviewStatus.PENDING.value,
    )
    db.add(evidence)
    db.flush()
    for company_id, company_name, role, source in participants:
        db.add(
            EvidenceParticipant(
                evidence_id=evidence.id,
                company_id=company_id,
                company_name=company_name,
                role=role,
                source=source,
            )
        )
    return evidence


def _extract_file_metadata(file: OriginalFile) -> dict:
    """按需补取存量文件的元数据（含图片指纹与 rsid）；不可读时返回空字典。"""
    try:
        path = get_storage().local_path(file.storage_key)
    except (FileNotFoundError, ValueError):
        return {}
    return {
        **document_metadata.extract_metadata(path, file.file_type),
        **document_forensics.build_metadata_extras(path, file.file_type),
    }


def _blocks_for_snapshot(db: Session, company: dict) -> list[BlockRef]:
    return load_company_blocks(
        db,
        company["company_id"],
        company["company_name"],
        company["file_ids"],
        limit=settings.max_blocks_per_company,
    )


def _prepare_forensic_context(
    db: Session,
    task: AnalysisTask,
    blocks_by_company: dict[str, list[BlockRef]],
    snapshot: dict[str, dict],
) -> dict:
    """批次级取证上下文：招标标题基准、批次共性错字、结构指纹。

    这些都要「跨企业」统计才有意义（例如同一错字 3 家企业都有 → 行业通病），
    所以放在 pair 循环之前算一次，各组合复用。
    """
    tender_headings: set[str] = set()
    if task.tender_file_version_id:
        tender_blocks = load_company_blocks(
            db, "tender", "招标文件", [task.tender_file_version_id], limit=10000
        )
        if tender_blocks:
            tender_headings = set(
                build_structure_fingerprint_with_images(tender_blocks).headings
            )

    anomalies_by_company = {
        company_id: extract_anomalies(blocks, DEFAULT_TYPO_TERMS)
        for company_id, blocks in blocks_by_company.items()
    }
    # 3 家及以上共有同一错字时，视为行业通病，不抬风险
    batch_common_terms = _batch_common_terms(anomalies_by_company, min_companies=3)

    structures = {}
    for company in snapshot.values():
        company_id = company["company_id"]
        images = []
        for file in company.get("files") or []:
            images.extend((file.get("doc_metadata") or {}).get("images") or [])
        structures[company_id] = build_structure_fingerprint_with_images(
            blocks_by_company.get(company_id, []), images
        )

    return {
        "tender_headings": tender_headings,
        "anomalies": anomalies_by_company,
        "batch_common_terms": batch_common_terms,
        "structures": structures,
    }


def _prepare_text_engine(
    db: Session,
    task: AnalysisTask,
    blocks_by_company: dict[str, list[BlockRef]],
    thresholds: dict,
) -> tuple[dict, dict[str, list[TextChunk]], TextIndex, TenderBaseline | None, TemplateProfile]:
    """构建本次任务复用的分块、3-gram 倒排索引、招标文件基准和模板画像。"""
    rules = text_thresholds(thresholds)
    chunks_by_company = {
        company_id: build_chunks(blocks, rules)
        for company_id, blocks in blocks_by_company.items()
    }
    index = TextIndex(rules)
    index.add_chunks(
        [chunk for chunks in chunks_by_company.values() for chunk in chunks]
    )
    # 批次共同模板：统计每个文本块在几家企业的标书里同时出现。
    # 一次任务只算一次，各企业组合复用同一份画像。
    template = build_template_profile(
        chunks_by_company,
        similarity=float(rules["text_similarity"]),
        shingle_size=int(rules["text_shingle_size"]),
        index=index,
    )

    tender_baseline = None
    snapshot = task.company_snapshot or {}
    if task.tender_file_version_id and snapshot.get("exclude_tender_public_content"):
        tender_blocks = load_company_blocks(
            db, "tender", "招标文件", [task.tender_file_version_id], limit=10000
        )
        if tender_blocks:
            tender_baseline = build_tender_baseline(
                build_chunks(tender_blocks, rules), thresholds=thresholds
            )
    return rules, chunks_by_company, index, tender_baseline, template


def _prepare_semantic_engine(
    db: Session, task: AnalysisTask, dimensions: list[str]
) -> tuple[dict, object | None]:
    """读取当前生效的「语义查重」配置并按需构造提供方。

    默认关闭时只做一次规则读取，随后完全不遍历文本块、不发起网络请求。
    构造失败或未注册提供方时退回空实现，分析主流程不受影响。
    """
    if Dimension.TEXT.value not in dimensions:
        return {"semantic_enabled": False}, None
    config = rule_service.active_semantic_config(db)
    enabled = config.get("semantic_enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return config, None
    provider = build_semantic_provider(config)
    if isinstance(provider, NullSemanticProvider):
        _log(db, task, "语义查重已启用但提供方不可用，本次分析跳过语义召回", "warning")
        return {**config, "semantic_enabled": False}, None
    _log(
        db,
        task,
        f"语义查重已启用：{provider.describe()}，最低相似度 "
        f"{config.get('semantic_min_score', 0.85)}，最多召回 "
        f"{config.get('semantic_top_k', 20)} 条",
    )
    return config, provider


def _load_template_library(db: Session, task: AnalysisTask, thresholds: dict):
    """按任务快照加载经验模板库（快照之后新增的片段不参与本次任务）。"""
    fragment_ids = (task.template_snapshot or {}).get("fragment_ids") or []
    if not fragment_ids:
        return None
    rules = text_thresholds(thresholds)
    return template_service.load_library(
        db,
        fragment_ids,
        shingle_size=int(rules["text_shingle_size"]),
    )


def _cancelled(db: Session, task: AnalysisTask) -> bool:
    """重新读取任务状态，判断是否已被用户取消。

    Worker 持有的是长事务里的 ORM 对象，取消请求来自另一个会话；必须显式
    ``refresh`` 才能看到最新状态，不能只读内存里的 ``task.status``。
    """
    db.refresh(task)
    return task.status == TaskStatus.CANCELLED.value


def run_task(db: Session, task_id: str) -> AnalysisTask:
    task = db.get(AnalysisTask, task_id)
    if task is None:
        raise ValueError("分析任务不存在")
    if task.status == TaskStatus.COMPLETED.value:
        return task
    if task.status == TaskStatus.RUNNING.value and not settings.allow_rerun_running_tasks:
        return task
    if task.status == TaskStatus.CANCELLED.value:
        return task

    recovering = task.status == TaskStatus.RUNNING.value
    task.status = TaskStatus.RUNNING.value
    task.started_at = utcnow()
    task.error_message = None
    dimensions = task.analysis_config.get("dimensions", ALL_DIMENSIONS)
    # 本次分析使用的阈值快照（来自启动时生效的检测规则版本）
    task_thresholds = task.analysis_config.get("thresholds") or {}

    # 重跑时清理本任务旧结果，避免产生重复证据
    for evidence in list(
        db.scalars(
            select(ComparisonEvidence).where(
                ComparisonEvidence.analysis_task_id == task.id,
                ComparisonEvidence.is_current.is_(True),
            )
        )
    ):
        evidence.is_current = False
    for result in list(
        db.scalars(
            select(AnalysisPairResult).where(
                AnalysisPairResult.pair_id.in_(
                    select(ComparisonPair.id).where(ComparisonPair.analysis_task_id == task.id)
                )
            )
        )
    ):
        db.delete(result)
    for text_result in list(
        db.scalars(
            select(TextSimilarityResult).where(
                TextSimilarityResult.analysis_task_id == task.id
            )
        )
    ):
        db.delete(text_result)
    for pair in db.scalars(
        select(ComparisonPair).where(ComparisonPair.analysis_task_id == task.id)
    ):
        pair.status = PairStatus.PENDING.value
        pair.text_risk = RiskLevel.NONE.value
        pair.personnel_risk = RiskLevel.NONE.value
        pair.price_risk = RiskLevel.NONE.value
        pair.forensic_risk = RiskLevel.NONE.value
        pair.overall_risk = RiskLevel.NONE.value
        pair.risk_reasons = []
        pair.error_message = None
    for dimension in dimensions:
        _set_progress(
            task,
            dimension,
            done=0,
            status="running",
            failed=0,
            message=None,
        )
    if recovering:
        _log(db, task, "检测到上次中断的 running 任务，开发模式重新执行", "warning")
    _log(db, task, "分析任务开始执行")
    db.commit()

    project = db.get(Project, task.project_id)
    snapshot = task.company_snapshot or {}
    companies = snapshot.get("companies", [])

    blocks_by_company: dict[str, list[BlockRef]] = {}
    people_by_company: dict[str, list[PersonOccurrence]] = {}
    # 「关键岗位范围」参数真正接入检测引擎（此前只记录不生效）
    key_positions = (task_thresholds or {}).get("key_positions") or []
    try:
        for company in companies:
            if _cancelled(db, task):
                return task
            blocks = _blocks_for_snapshot(db, company)
            blocks_by_company[company["company_id"]] = blocks
            if Dimension.PERSONNEL.value in dimensions:
                people_by_company[company["company_id"]] = extract_people(
                    blocks, key_positions=key_positions
                )
            _log(
                db,
                task,
                f"已加载 {company['company_name']} 的 {len(blocks)} 个文本文块",
            )
        db.commit()
        if _cancelled(db, task):
            return task

        # 语义查重配置在准备阶段解析一次，所有企业组合复用同一提供方。
        # 默认关闭时不构造实现、不遍历文本块、不发网络请求。
        semantic_config, semantic_provider = _prepare_semantic_engine(
            db, task, dimensions
        )

        # 批次级取证上下文（招标标题基准、批次共性错字、结构指纹）只算一次
        forensic_context = _prepare_forensic_context(
            db, task, blocks_by_company, {c["company_id"]: c for c in companies}
        )

        # 结构化分块 + 项目级 MinHash/LSH 索引只构建一次，所有企业组合复用
        if Dimension.TEXT.value in dimensions:
            (
                text_rules,
                chunks_by_company,
                text_index,
                tender_baseline,
                template_profile,
            ) = _prepare_text_engine(db, task, blocks_by_company, task_thresholds)
        else:
            text_rules, chunks_by_company, text_index, tender_baseline = (
                text_thresholds(task_thresholds),
                {},
                None,
                None,
            )
            template_profile = TemplateProfile()
        # 经验模板库按任务快照加载；文本维度关闭时没有匹配点，直接跳过
        template_library = (
            _load_template_library(db, task, task_thresholds)
            if Dimension.TEXT.value in dimensions
            else None
        )
        template_hits: dict[str, int] = {}
        if Dimension.TEXT.value in dimensions:
            for company in companies:
                _log(
                    db,
                    task,
                    f"{company['company_name']} 生成 {len(chunks_by_company.get(company['company_id'], []))} 个比较文本块",
                )
            _log(
                db,
                task,
                f"文本索引已建立：{len(text_index.chunks)} 个文本块，"
                f"字符级 {int(text_rules['text_shingle_size'])}-gram 精确倒排召回",
            )
            if tender_baseline:
                _log(
                    db,
                    task,
                    f"已建立招标文件公共内容基准（{len(tender_baseline.hashes)} 个指纹）",
                )
            shared_templates = sum(
                1
                for count in template_profile.presence.values()
                if count >= int(text_rules["template_min_companies"])
            )
            if shared_templates:
                _log(
                    db,
                    task,
                    f"识别到 {shared_templates} 个跨企业共同模板文本块，"
                    f"命中这些模板的证据会标记为「共同模板」并排除出风险计数",
                )

        pairs = list(
            db.scalars(
                select(ComparisonPair)
                .where(ComparisonPair.analysis_task_id == task.id)
                .order_by(ComparisonPair.created_at)
            )
        )
        failed_pairs = 0
        for pair in pairs:
            # 每个企业组合开始前重新读取状态：取消请求可能在别的会话里提交
            if _cancelled(db, task):
                return task
            try:
                _run_pair(
                    db,
                    task,
                    pair,
                    people_by_company,
                    blocks_by_company,
                    chunks_by_company,
                    text_index,
                    tender_baseline,
                    text_rules,
                    template_profile,
                    forensic_context=forensic_context,
                    template_library=template_library,
                    template_hits=template_hits,
                    semantic_provider=semantic_provider,
                    semantic_config=semantic_config,
                )
                db.commit()
            except Exception as exc:  # 单个企业组合失败不影响其他组合
                db.rollback()
                failed_pairs += 1
                pair = db.get(ComparisonPair, pair.id)
                if pair:
                    pair.status = PairStatus.FAILED.value
                    pair.error_message = str(exc)
                task = db.get(AnalysisTask, task_id)
                _log(db, task, f"企业组合分析失败: {exc}", "error")
                _bump_progress(task, dimensions, failed=True)
                db.commit()

        # 组合循环结束后再做一次检查：最后一个组合执行期间可能收到取消请求，
        # 此时不应继续证据聚类、价格阶段或把任务改写成完成态。
        if _cancelled(db, task):
            return task

        if template_hits:
            template_service.bump_hits(db, template_hits)
            db.commit()

        # 所有企业组合的证据都落库后再聚类：线索要跨「同一组合内的多条证据」计算，
        # 不能放在 _run_pair 里逐条判断。
        try:
            cluster_summary = assign_clusters(db, task.id)
            if cluster_summary:
                merged = sum(1 for size in cluster_summary.values() if size > 1)
                _log(
                    db,
                    task,
                    f"证据聚类完成：{len(cluster_summary)} 条线索，其中 {merged} 条由多处命中合并",
                )
                db.commit()
        except Exception as exc:  # 聚类失败不影响检测结论
            db.rollback()
            task = db.get(AnalysisTask, task_id)
            _log(db, task, f"证据聚类失败: {exc}", "warning")
            db.commit()

        if _cancelled(db, task):
            return task

        price_failed = False
        if Dimension.PRICE.value in dimensions:
            try:
                _ensure_price_snapshot(db, task, companies, blocks_by_company)
                coverage = _run_price_stage(db, task, companies, blocks_by_company)
                _set_progress(
                    task,
                    Dimension.PRICE.value,
                    done=1,
                    status="completed",
                    coverage=coverage,
                )
                db.commit()
            except Exception as exc:
                db.rollback()
                price_failed = True
                task = db.get(AnalysisTask, task_id)
                if task:
                    _set_progress(
                        task, Dimension.PRICE.value, status="failed", message=str(exc)
                    )
                    _log(db, task, f"价格异常分析失败: {exc}", "error")
                    db.commit()

        task = db.get(AnalysisTask, task_id)
        _apply_price_risk_to_pairs(db, task)
        db.commit()
        if _cancelled(db, task):
            return task

        for dimension in dimensions:
            entry = (task.progress or {}).get(dimension) or {}
            if entry.get("status") == "running":
                _set_progress(task, dimension, status="completed")
        task.finished_at = utcnow()
        total_pairs = len(pairs)
        price_coverage = ((task.progress or {}).get(Dimension.PRICE.value) or {}).get(
            "coverage"
        ) or {}
        price_incomplete = (
            Dimension.PRICE.value in dimensions
            and (
                price_coverage.get("status") == "no_quote"
                or (
                    int(price_coverage.get("expected") or 0)
                    > int(price_coverage.get("recognized") or 0)
                )
            )
        )
        if total_pairs and failed_pairs >= total_pairs:
            task.status = TaskStatus.FAILED.value
            task.error_message = "全部企业组合分析失败"
        elif failed_pairs or price_failed or price_incomplete:
            # 价格维度没覆盖全也属于「部分完成」：不能报告为全部维度完成
            task.status = TaskStatus.PARTIAL.value
            reasons = []
            if failed_pairs:
                reasons.append(f"{failed_pairs} 个企业组合失败")
            if price_failed:
                reasons.append("价格异常分析失败")
            if price_incomplete:
                missing = int(price_coverage.get("expected") or 0) - int(
                    price_coverage.get("recognized") or 0
                )
                reasons.append(
                    "未识别到投标总报价"
                    if price_coverage.get("status") == "no_quote"
                    else f"价格维度有 {missing} 家企业未识别到报价"
                )
            task.error_message = "，".join(reasons)
        else:
            task.status = TaskStatus.COMPLETED.value
        # 输入快照：之后增删公司/文件、重新解析或算法升级都会据此判定过期
        task.input_snapshot = staleness.project_snapshot(db, task.project_id)
        _log(db, task, f"分析任务结束：{task.status}")
        if project:
            project_service.refresh_project_status(db, project)
        audit.log_audit(
            db,
            "analysis.finish",
            "analysis_task",
            task.id,
            None,
            {"status": task.status, "failed_pairs": failed_pairs},
        )
        db.commit()
        return task
    except Exception as exc:
        db.rollback()
        task = db.get(AnalysisTask, task_id)
        if task:
            # 取消与异常可能同时发生：用户已经取消的任务保持 cancelled，
            # 不因后续清理步骤的错误改写成 failed。
            if task.status == TaskStatus.CANCELLED.value:
                return task
            task.status = TaskStatus.FAILED.value
            task.error_message = str(exc)
            task.finished_at = utcnow()
            _log(db, task, f"分析任务异常终止: {exc}", "error")
            if project:
                project_service.refresh_project_status(db, project)
            db.commit()
        raise


def mark_task_failed(db: Session, task_id: str, message: str) -> AnalysisTask | None:
    """把分析任务干净地标记为失败（供 Celery 超时熔断复用）。

    除了任务本身，还把仍停留在 running 的企业组合一起收尾，避免前端
    一直显示「分析中」。已有终态的任务不会被改写。
    """
    task = db.get(AnalysisTask, task_id)
    if task is None:
        return None
    if task.status in {TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value}:
        return task
    task.status = TaskStatus.FAILED.value
    task.error_message = message
    task.finished_at = utcnow()
    for pair in db.scalars(
        select(ComparisonPair).where(
            ComparisonPair.analysis_task_id == task.id,
            ComparisonPair.status == PairStatus.RUNNING.value,
        )
    ):
        pair.status = PairStatus.FAILED.value
        pair.error_message = message
    _log(db, task, f"分析任务异常终止: {message}", "error")
    project = db.get(Project, task.project_id)
    if project:
        project_service.refresh_project_status(db, project)
    db.commit()
    return task


def _bump_progress(
    task: AnalysisTask,
    dimensions: list[str],
    failed: bool = False,
    record_progress: bool = True,
) -> None:
    if not record_progress:
        return
    progress = dict(task.progress or {})
    for dimension in dimensions:
        if dimension == Dimension.PRICE.value or dimension not in progress:
            continue
        entry = dict(progress.get(dimension) or {})
        entry["done"] = entry.get("done", 0) + 1
        if failed:
            entry["failed"] = entry.get("failed", 0) + 1
        entry["status"] = "running"
        progress[dimension] = entry
    task.progress = progress


def _run_pair(
    db: Session,
    task: AnalysisTask,
    pair: ComparisonPair,
    people_by_company: dict[str, list[PersonOccurrence]],
    blocks_by_company: dict[str, list[BlockRef]],
    chunks_by_company: dict[str, list[TextChunk]],
    text_index: TextIndex | None,
    tender_baseline: TenderBaseline | None,
    text_rules: dict,
    template_profile: TemplateProfile | None = None,
    record_progress: bool = True,
    forensic_context: dict | None = None,
    template_library=None,
    # 模板命中计数由调用方持有并在任务结束时批量写回，因此逐组累加的是同一个 dict。
    # 必须显式传入：此前这里直接引用外层局部变量，只在「恰好有模板命中」时抛
    # NameError，异常又被 per-pair 的兜底捕获，表现为整组静默失败。
    template_hits: dict[str, int] | None = None,
    # 语义查重：由 run_task / retry_pair 在准备阶段构造，逐组复用。
    semantic_provider=None,
    semantic_config: dict | None = None,
) -> None:
    dimensions = task.analysis_config.get("dimensions", ALL_DIMENSIONS)
    # 本次分析使用的阈值快照（来自启动时生效的检测规则版本）
    thresholds = task.analysis_config.get("thresholds") or {}
    snapshot = {c["company_id"]: c for c in task.company_snapshot.get("companies", [])}
    company_a = snapshot.get(pair.company_a_id, {"company_name": pair.company_a_id})
    company_b = snapshot.get(pair.company_b_id, {"company_name": pair.company_b_id})

    pair.status = PairStatus.RUNNING.value
    pair.error_message = None
    db.flush()

    text_level = RiskLevel.NONE.value
    personnel_level = RiskLevel.NONE.value
    risk_reasons: list[str] = []
    # 批次共性 rsid：同一批文件里「每家都有」的修订标识来自工具链或模板，
    # 不代表同源。先算出这批文档的公共 ID 集合，比对时扣除。
    batch_common_rsid = _batch_common_rsid(snapshot)

    if Dimension.TEXT.value in dimensions:
        started = utcnow()
        chunks_a = chunks_by_company.get(pair.company_a_id, [])
        chunks_b = chunks_by_company.get(pair.company_b_id, [])
        candidates = (
            text_index.candidates_between(chunks_a, chunks_b) if text_index is not None else []
        )
        matches, match_stats = match_chunks(
            candidates, tender_baseline, thresholds=thresholds
        )
        # 二阶段语义召回：默认关闭时立即返回，不改变主链路任何行为。
        # 外部 Embedding 服务异常 / 超时只记录任务日志告警，绝不让整次分析失败。
        semantic_matches = []
        if (
            semantic_config
            and semantic_config.get("semantic_enabled")
            and semantic_provider is not None
        ):
            try:
                semantic_matches = supplement_semantic_matches(
                    blocks_by_company.get(pair.company_a_id, []),
                    blocks_by_company.get(pair.company_b_id, []),
                    provider=semantic_provider,
                    enabled=True,
                    top_k=int(semantic_config.get("semantic_top_k") or 20),
                    config=semantic_config,
                )
            except Exception as exc:  # noqa: BLE001 - 语义增强失败必须安全降级
                _log(
                    db,
                    task,
                    f"{company_a['company_name']} ↔ {company_b['company_name']} "
                    f"语义召回失败，已跳过：{exc}",
                    "warning",
                )
                semantic_matches = []
        if match_stats["candidate_count"] >= 5000:
            _log(
                db,
                task,
                f"{company_a['company_name']} ↔ {company_b['company_name']} "
                f"候选文本块 {match_stats['candidate_count']} 对，已按 LSH 命中数排序并截断",
                "warning",
            )
        _persist_text_results(db, task, pair, matches)
        drafts = build_text_evidences(
            matches,
            tender_baseline,
            thresholds=thresholds,
            template=template_profile,
            library=template_library,
        )
        # 模板命中的片段要计入片段统计；一次任务结束时批量写回
        if template_hits is not None:
            for draft in drafts:
                fragment_id = draft.evidence_data.get("template_fragment_id")
                if fragment_id:
                    template_hits[fragment_id] = template_hits.get(fragment_id, 0) + 1
        excluded = [
            d
            for d in drafts
            if d.evidence_data.get("excluded_by_tender")
            or d.evidence_data.get("excluded_by_template")
        ]
        # v5：组合等级与展示同源，完全按加权相似度定级
        (
            weighted_similarity,
            max_similarity,
            matched_chars,
            effective_count,
        ) = summarize_drafts(drafts)
        for draft in drafts:
            _draft_to_evidence(
                db,
                task,
                pair,
                draft,
                [
                    (pair.company_a_id, company_a["company_name"], "a", draft.source_a),
                    (pair.company_b_id, company_b["company_name"], "b", draft.source_b),
                ],
            )
        # 语义命中转成 text / semantic_similarity 证据：与字符级命中同块对时跳过。
        semantic_evidence_count = 0
        if semantic_matches:
            try:
                semantic_drafts = build_semantic_evidences(
                    semantic_matches, matches, thresholds=thresholds
                )
                for draft in semantic_drafts:
                    _draft_to_evidence(
                        db,
                        task,
                        pair,
                        draft,
                        [
                            (
                                pair.company_a_id,
                                company_a["company_name"],
                                "a",
                                draft.source_a,
                            ),
                            (
                                pair.company_b_id,
                                company_b["company_name"],
                                "b",
                                draft.source_b,
                            ),
                        ],
                    )
                semantic_evidence_count = len(semantic_drafts)
            except Exception as exc:  # noqa: BLE001 - 证据生成失败同样只告警
                _log(
                    db,
                    task,
                    f"{company_a['company_name']} ↔ {company_b['company_name']} "
                    f"语义证据生成失败，已跳过：{exc}",
                    "warning",
                )
        text_level, text_reasons = text_risk(
            weighted_similarity, effective_count, thresholds
        )
        risk_reasons.extend(text_reasons)
        pair.text_risk = text_level
        pair.weighted_similarity = weighted_similarity
        pair.max_similarity = max_similarity
        pair.matched_chars = matched_chars
        db.add(
            AnalysisPairResult(
                pair_id=pair.id,
                dimension=Dimension.TEXT.value,
                status="completed",
                metrics={
                    "candidate_count": match_stats["candidate_count"],
                    "local_match_count": match_stats["local_match_count"],
                    "block_level_count": match_stats["block_level_count"],
                    "merged_group_count": match_stats.get("merged_group_count", 0),
                    "evidence_count": len(drafts),
                    "effective_count": effective_count,
                    "excluded_count": len(excluded),
                    "weighted_similarity": weighted_similarity,
                    "max_similarity": max_similarity,
                    "matched_chars": matched_chars,
                    "semantic_match_count": len(semantic_matches),
                    "semantic_evidence_count": semantic_evidence_count,
                    "chunk_count_a": len(chunks_a),
                    "chunk_count_b": len(chunks_b),
                    "shingle_size": int(text_rules["text_shingle_size"]),
                    "min_shared_shingles": 8,
                    "min_shared_ratio": 0.08,
                    "merge_gap_chars": int(
                        text_rules.get("merge_gap_chars", settings.merge_gap_chars)
                    ),
                },
                algorithm_version=settings.algorithm_version,
                started_at=started,
                finished_at=utcnow(),
            )
        )

    if Dimension.PERSONNEL.value in dimensions:
        started = utcnow()
        drafts = build_personnel_evidences(
            people_by_company.get(pair.company_a_id, []),
            people_by_company.get(pair.company_b_id, []),
            thresholds=thresholds,
        )
        for draft in drafts:
            _draft_to_evidence(
                db,
                task,
                pair,
                draft,
                [
                    (pair.company_a_id, company_a["company_name"], "a", draft.source_a),
                    (pair.company_b_id, company_b["company_name"], "b", draft.source_b),
                ],
            )
        exact = sum(
            1 for d in drafts if d.subtype in {"exact_name", "exact_with_anchor"}
        )
        similar = sum(1 for d in drafts if d.subtype == "similar_name")
        strong_anchor = sum(
            1
            for d in drafts
            if d.evidence_data.get("match_confidence") == "strong_anchor"
        )
        personnel_level, personnel_reasons = personnel_risk(
            exact, similar, thresholds, strong_anchor_count=strong_anchor
        )
        risk_reasons.extend(personnel_reasons)
        pair.personnel_risk = personnel_level
        db.add(
            AnalysisPairResult(
                pair_id=pair.id,
                dimension=Dimension.PERSONNEL.value,
                status="completed",
                metrics={
                    "evidence_count": len(drafts),
                    "exact_count": exact,
                    "similar_count": similar,
                    "strong_anchor_count": strong_anchor,
                },
                algorithm_version=settings.algorithm_version,
                started_at=started,
                finished_at=utcnow(),
            )
        )

    # 价格维度补充：逐项单价雷同（清单明细）。归在价格维度下，
    # 因为它的证据类型与价格异常一致，审核与报告的展示路径完全复用。
    if Dimension.PRICE.value in dimensions:
        _run_line_item_stage(
            db, task, pair, company_a, company_b, blocks_by_company, thresholds
        )

    # 关键事实冲突：共用联系方式、非常规工期一致、项目班子整组一致。
    # 与人员维度互补（人员维度看单人重复，这里看「整组安排」）。
    _run_fact_conflicts(
        db, task, pair, company_a, company_b, blocks_by_company
    )

    # 文件级取证：文件指纹与文档元数据。它不依赖文本内容，因此不归入
    # 任何「分析维度」，只要该企业组存在就执行。
    forensics_level = _run_file_forensics(
        db, task, pair, company_a, company_b, snapshot, batch_common_rsid
    )
    # 结构相似与错字一致：与文件取证同属「不依赖文本相似度」的独立信号，
    # 结果合并进 forensic_risk，避免为它新增一个分析维度与一对列。
    structure_level = _run_structure_stage(
        db, task, pair, company_a, company_b, forensic_context
    )
    anomaly_level = _run_anomaly_stage(
        db, task, pair, company_a, company_b, forensic_context
    )
    forensic_for_pair = max_risk(forensics_level, structure_level, anomaly_level)
    pair.forensic_risk = forensic_for_pair
    if forensics_level != RiskLevel.NONE.value:
        risk_reasons.append("文件指纹或文档元数据存在同源迹象")
    if structure_level != RiskLevel.NONE.value:
        risk_reasons.append("文档结构高度相似（章节、表格或图片顺序一致）")
    if anomaly_level != RiskLevel.NONE.value:
        risk_reasons.append("相同上下文出现同一处非规范写法")

    pair.overall_risk = max_risk(
        pair.text_risk,
        pair.personnel_risk,
        pair.price_risk,
        pair.forensic_risk,
    )
    pair.risk_reasons = risk_reasons
    pair.status = PairStatus.COMPLETED.value
    _bump_progress(task, dimensions, record_progress=record_progress)
    _log(db, task, f"{company_a['company_name']} ↔ {company_b['company_name']} 比对完成")
    db.flush()


def _run_line_item_stage(
    db: Session,
    task: AnalysisTask,
    pair: ComparisonPair,
    company_a: dict,
    company_b: dict,
    blocks_by_company: dict[str, list[BlockRef]],
    thresholds: dict,
) -> None:
    """逐项单价比对（清单明细）。

    数据源优先取导入的价格 Excel（``PriceItem``），没有导入时再回落到正文
    文本块；两者都统一成 ``LineItem``，逐项单价雷同与等比例系数浮动共用同一
    份对齐结果，不重复实现抽取逻辑。
    """
    project = db.get(Project, task.project_id)
    imported = quote_service.list_price_items(db, project) if project else {}

    def items_for(company_id: str):
        rows = imported.get(company_id)
        if rows:
            company_name = (
                company_a.get("company_name", "")
                if company_id == pair.company_a_id
                else company_b.get("company_name", "")
            )
            return price_rows_to_line_items(company_id, company_name, rows)
        return extract_line_items(blocks_by_company.get(company_id, []))

    items_a = items_for(pair.company_a_id)
    items_b = items_for(pair.company_b_id)
    if not items_a or not items_b:
        return
    rules = price_thresholds(thresholds)
    drafts: list[EvidenceDraft] = []
    report = compare_line_items(
        items_a, items_b, tolerance=float(rules["price_line_item_identical_tolerance"])
    )
    duplicate = build_line_item_evidence(
        report,
        min_shared=int(rules["price_line_item_min_shared"]),
        min_identical=int(rules["price_line_item_min_identical"]),
        min_ratio=float(rules["price_line_item_min_ratio"]),
    )
    if duplicate is not None:
        drafts.append(duplicate)

    proportional_report = compare_proportional(
        items_a,
        items_b,
        tolerance=float(rules["price_proportional_tolerance"]),
    )
    proportional = build_proportional_evidence(
        proportional_report,
        min_shared=int(rules["price_proportional_min_shared"]),
        min_ratio_diff=float(rules["price_proportional_min_ratio_diff"]),
        min_count=int(rules["price_proportional_min_count"]),
        min_ratio=float(rules["price_proportional_min_ratio"]),
    )
    if proportional is not None:
        drafts.append(proportional)
    if not drafts:
        return
    for draft in drafts:
        _draft_to_evidence(
            db,
            task,
            pair,
            draft,
            [
                (pair.company_a_id, company_a.get("company_name", ""), "a", draft.source_a),
                (pair.company_b_id, company_b.get("company_name", ""), "b", draft.source_b),
            ],
        )


def _run_structure_stage(
    db: Session,
    task: AnalysisTask,
    pair: ComparisonPair,
    company_a: dict,
    company_b: dict,
    forensic_context: dict | None,
) -> str:
    """结构指纹比对（章节树 / 表格骨架 / 图片顺序）。"""
    if not forensic_context:
        return RiskLevel.NONE.value
    structures = forensic_context.get("structures") or {}
    fingerprint_a = structures.get(pair.company_a_id)
    fingerprint_b = structures.get(pair.company_b_id)
    if fingerprint_a is None or fingerprint_b is None:
        return RiskLevel.NONE.value
    rules = task.analysis_config.get("thresholds") or {}
    comparison = compare_structures(
        fingerprint_a,
        fingerprint_b,
        tender_headings=forensic_context.get("tender_headings") or set(),
        min_titles=int(rules.get("structure_min_titles") or 3),
        title_ratio=float(rules.get("structure_title_ratio") or 0.5),
        min_tables=int(rules.get("structure_table_min") or 3),
    )
    draft = build_structure_evidence(
        (pair.company_a_id, company_a.get("company_name", "")),
        (pair.company_b_id, company_b.get("company_name", "")),
        comparison,
    )
    if draft is None:
        return RiskLevel.NONE.value
    _draft_to_evidence(
        db,
        task,
        pair,
        draft,
        [
            (pair.company_a_id, company_a.get("company_name", ""), "a", None),
            (pair.company_b_id, company_b.get("company_name", ""), "b", None),
        ],
    )
    return draft.severity


def _run_anomaly_stage(
    db: Session,
    task: AnalysisTask,
    pair: ComparisonPair,
    company_a: dict,
    company_b: dict,
    forensic_context: dict | None,
) -> str:
    """同一处非规范写法 + 相同上下文。"""
    if not forensic_context:
        return RiskLevel.NONE.value
    anomalies = forensic_context.get("anomalies") or {}
    drafts = build_anomaly_evidences(
        (pair.company_a_id, company_a.get("company_name", "")),
        (pair.company_b_id, company_b.get("company_name", "")),
        anomalies.get(pair.company_a_id, []),
        anomalies.get(pair.company_b_id, []),
        batch_common=forensic_context.get("batch_common_terms") or set(),
    )
    level = RiskLevel.NONE.value
    for draft in drafts:
        _draft_to_evidence(
            db,
            task,
            pair,
            draft,
            [
                (pair.company_a_id, company_a.get("company_name", ""), "a", draft.source_a),
                (pair.company_b_id, company_b.get("company_name", ""), "b", draft.source_b),
            ],
        )
        if not draft.evidence_data.get("batch_common"):
            level = max_risk(level, draft.severity)
    return level


def _run_fact_conflicts(
    db: Session,
    task: AnalysisTask,
    pair: ComparisonPair,
    company_a: dict,
    company_b: dict,
    blocks_by_company: dict[str, list[BlockRef]],
) -> None:
    """关键事实冲突：共用联系方式、非常规工期一致、项目班子整组一致。"""
    facts_a = extract_facts(blocks_by_company.get(pair.company_a_id, []))
    facts_b = extract_facts(blocks_by_company.get(pair.company_b_id, []))
    if not facts_a or not facts_b:
        return
    drafts = build_fact_conflict_evidences(
        facts_a,
        facts_b,
        (pair.company_a_id, company_a.get("company_name", "")),
        (pair.company_b_id, company_b.get("company_name", "")),
    )
    for draft in drafts:
        _draft_to_evidence(
            db,
            task,
            pair,
            draft,
            [
                (pair.company_a_id, company_a.get("company_name", ""), "a", draft.source_a),
                (pair.company_b_id, company_b.get("company_name", ""), "b", draft.source_b),
            ],
        )


def _batch_common_rsid(snapshot: dict[str, dict]) -> set[str]:
    """本批文件中「每家企业都有」的 rsid，比对时扣除。

    办公工具链会给所有导入的文档写入同一套固定 rsid（实测 python-docx
    生成的三个互不相关文档，交集是全部 9 个）。这类 ID 不携带任何编写者信息，
    必须从交集里扣掉，否则每一对企业都会被判成同源。只有两家企业参与时无法
    区分「共性」与「共享」，此时返回空集合，由证据的说明字段提示人工核实。
    """
    per_company: list[set[str]] = []
    for company in snapshot.values():
        ids: set[str] = set()
        for file in company.get("files") or []:
            ids.update((file.get("doc_metadata") or {}).get("rsid_ids") or [])
        if ids:
            per_company.append(ids)
    # 少于 3 家企业时没有「多数派」可比，不做扣除
    if len(per_company) < 3:
        return set()
    return set.intersection(*per_company)


def _run_file_forensics(
    db: Session,
    task: AnalysisTask,
    pair: ComparisonPair,
    company_a: dict,
    company_b: dict,
    snapshot: dict[str, dict],
    batch_common_rsid: set[str] | None = None,
) -> str:
    """文件级取证：同一份文件被两家提交、或元数据指向同一编写环境。

    返回该组合的取证风险等级；证据本身通过统一的 ``_draft_to_evidence``
    落库，因此风险页、三栏页和 Excel 报告都能直接看到。
    """
    files_a = (snapshot.get(pair.company_a_id) or {}).get("files") or []
    files_b = (snapshot.get(pair.company_b_id) or {}).get("files") or []
    if not files_a or not files_b:
        return RiskLevel.NONE.value

    company_a_ref = (pair.company_a_id, company_a.get("company_name", ""))
    company_b_ref = (pair.company_b_id, company_b.get("company_name", ""))
    highest = RiskLevel.NONE.value
    level_order = {
        RiskLevel.NONE.value: 0,
        RiskLevel.LOW.value: 1,
        RiskLevel.MEDIUM.value: 2,
        RiskLevel.HIGH.value: 3,
    }

    def emit(draft: EvidenceDraft | None) -> None:
        nonlocal highest
        if draft is None:
            return
        if level_order.get(draft.severity, 0) > level_order.get(highest, 0):
            highest = draft.severity
        _draft_to_evidence(
            db,
            task,
            pair,
            draft,
            [
                (pair.company_a_id, company_a_ref[1], "a", draft.source_a),
                (pair.company_b_id, company_b_ref[1], "b", draft.source_b),
            ],
        )

    for file_a in files_a:
        for file_b in files_b:
            ref_a = {
                "file_id": file_a.get("id"),
                "file_name": file_a.get("file_name"),
                "file_hash": file_a.get("file_hash"),
                "metadata": file_a.get("doc_metadata") or {},
            }
            ref_b = {
                "file_id": file_b.get("id"),
                "file_name": file_b.get("file_name"),
                "file_hash": file_b.get("file_hash"),
                "metadata": file_b.get("doc_metadata") or {},
            }
            # 同一份文件：哈希相同即字节级完全相同
            if ref_a["file_hash"] and ref_a["file_hash"] == ref_b["file_hash"]:
                emit(
                    build_file_fingerprint_evidence(
                        company_a_ref, company_b_ref, ref_a, ref_b
                    )
                )
                continue
            # 元数据同源：哈希不同（内容改过），但编写环境没变
            emit(build_metadata_evidence(company_a_ref, company_b_ref, ref_a, ref_b))

            # 图片同源：印章、证书扫描件、业绩截图在两份标书里重复出现
            images_a = ref_a["metadata"].get("images") or []
            images_b = ref_b["metadata"].get("images") or []
            if images_a and images_b:
                matches = image_hash.compare_image_sets(images_a, images_b)
                emit(
                    build_image_evidence(
                        company_a_ref, company_b_ref, ref_a, ref_b, matches
                    )
                )

            # DOCX 修订标识：两份文档共享编辑会话 ID，说明从同一底稿派生。
            # 必须扣除「批次共性 ID」——工具链（python-docx、某些模板）会给
            # 所有文档写入同一套固定 rsid，不扣掉会把毫无关系的标书全部报成
            # 同源（实测：三个完全不同的 docx 交集都是 9 个）。
            ids_a = set(ref_a["metadata"].get("rsid_ids") or [])
            ids_b = set(ref_b["metadata"].get("rsid_ids") or [])
            if ids_a and ids_b:
                trace_a = set(ref_a["metadata"].get("rsid_trace_ids") or [])
                trace_b = set(ref_b["metadata"].get("rsid_trace_ids") or [])
                common = batch_common_rsid or set()
                shared = (ids_a & ids_b) - common
                shared_trace = (trace_a & trace_b) - common
                comparison = {
                    "shared_ids": sorted(shared),
                    "shared_count": len(shared),
                    "shared_trace": sorted(shared_trace),
                    "shared_trace_count": len(shared_trace),
                    "overlap_ratio": (
                        len(shared) / min(len(ids_a), len(ids_b)) if ids_a and ids_b else 0.0
                    ),
                }
                emit(
                    build_rsid_evidence(
                        company_a_ref, company_b_ref, ref_a, ref_b, comparison
                    )
                )

    return highest


def _build_manual_price_snapshot(db: Session, project_id: str, companies: list[Company]) -> dict:
    """把当前有效的人工报价固化成任务快照的一份拷贝。"""
    if not companies:
        return {"captured_at": utcnow().isoformat(), "entries": {}}
    ids = [company.id for company in companies]
    names = {company.id: company.company_name for company in companies}
    quotes = db.scalars(
        select(PriceQuote).where(
            PriceQuote.project_id == project_id,
            PriceQuote.company_id.in_(ids),
            PriceQuote.is_active.is_(True),
        )
    )
    entries: dict[str, dict] = {}
    for quote in quotes:
        entries[quote.company_id] = {
            "company_id": quote.company_id,
            "company_name": names.get(quote.company_id, ""),
            "amount": float(quote.amount),
            "amount_upper": quote.amount_upper,
            "raw": quote.raw_text,
            "source_kind": quote.source_kind,
            "quote_id": quote.id,
            "quote_version_no": quote.version_no,
            "source": {
                "company_id": quote.company_id,
                "company_name": names.get(quote.company_id, ""),
                "locator_precision": "quote",
                "source_kind": quote.source_kind,
                "version_no": quote.version_no,
            },
        }
    return {"captured_at": utcnow().isoformat(), "entries": entries}


def _build_template_snapshot(db: Session, project_id: str) -> dict:
    """固化任务使用的模板库片段 id（全局 + 本项目）。"""
    rows = db.scalars(
        select(TemplateFragment).where(
            TemplateFragment.revoked_at.is_(None),
            or_(
                TemplateFragment.scope == "global",
                and_(
                    TemplateFragment.scope == "project",
                    TemplateFragment.project_id == project_id,
                ),
            ),
        )
    )
    ids = [row.id for row in rows]
    return {"captured_at": utcnow().isoformat(), "fragment_ids": ids}


def _ensure_price_snapshot(
    db: Session,
    task: AnalysisTask,
    companies: list[dict],
    blocks_by_company: dict[str, list[BlockRef]],
) -> None:
    """补齐任务快照里的报价来源。

    优先级：人工导入/补录 > 首次自动抽取结果 > 本次抽取。
    自动抽取只做一次并固化，重跑任务不会因为正文变化而改变历史结论。
    SQLAlchemy 不会跟踪嵌套 JSON 的修改，必须把整个 config 重新赋值回写。
    """
    config = dict(task.analysis_config or {})
    snapshot = dict(config.get("price_snapshot") or {})
    entries = dict(snapshot.get("entries") or {})

    changed = False
    for company in companies:
        company_id = company["company_id"]
        if company_id in entries:
            continue
        quote = extract_quote(
            company_id, company["company_name"], blocks_by_company.get(company_id, [])
        )
        if quote is None:
            continue
        entries[company_id] = {
            "company_id": company_id,
            "company_name": company["company_name"],
            "amount": float(quote.amount),
            "amount_upper": quote.upper,
            "raw": quote.raw,
            "source_kind": "auto",
            "quote_id": None,
            "quote_version_no": None,
            "source": quote.source,
            # 表格里的合计候选互相矛盾：保留候选值，分析阶段生成「待确认」证据
            "needs_confirmation": bool(quote.inconsistent),
            "alternative_amounts": sorted(
                {round(value, 2) for value in (quote.alternatives or [])}
            )
            if quote.inconsistent
            else [],
        }
        changed = True

    if changed:
        snapshot["entries"] = entries
        snapshot.setdefault("captured_at", utcnow().isoformat())
        config["price_snapshot"] = snapshot
        task.analysis_config = config
        db.flush()


def _stale_price_quotes(db: Session, task: AnalysisTask) -> list[dict]:
    """快照里的报价是否已经不是当前有效版本（仅用于提示，不改变结论）。

    覆盖三种情况：任务启动后报价被修改、被删除、以及任务启动时还没有报价
    （自动抽取或空快照）而之后补录了——最后一种同样意味着本次结论没有用上
    人工确认的最新报价。
    """
    snapshot = ((task.analysis_config or {}).get("price_snapshot") or {}).get("entries") or {}
    current = {
        quote.company_id: quote
        for quote in db.scalars(
            select(PriceQuote).where(
                PriceQuote.project_id == task.project_id,
                PriceQuote.is_active.is_(True),
            )
        )
    }
    companies = {
        c["company_id"]: c["company_name"]
        for c in (task.company_snapshot or {}).get("companies", [])
    }
    stale: list[dict] = []
    seen: set[str] = set()
    for company_id, entry in snapshot.items():
        seen.add(company_id)
        snapshot_version = entry.get("quote_version_no")
        now = current.get(company_id)
        if snapshot_version is None:
            # 任务启动时该企业没有人工报价（用的是正文自动抽取），之后补录了
            # 人工报价——本次结论没有用上人工确认值。
            if now is not None:
                stale.append(
                    {
                        "company_id": company_id,
                        "company_name": entry.get("company_name")
                        or companies.get(company_id)
                        or "",
                        "snapshot_version": None,
                        "current_version": now.version_no,
                        "reason": "manual_added",
                    }
                )
            continue
        if now is None:
            stale.append(
                {
                    "company_id": company_id,
                    "company_name": entry.get("company_name"),
                    "snapshot_version": snapshot_version,
                    "current_version": None,
                    "reason": "deleted",
                }
            )
        elif now.version_no != snapshot_version:
            stale.append(
                {
                    "company_id": company_id,
                    "company_name": entry.get("company_name"),
                    "snapshot_version": snapshot_version,
                    "current_version": now.version_no,
                    "reason": "updated",
                }
            )
    for company_id, quote in current.items():
        if company_id in seen:
            continue
        stale.append(
            {
                "company_id": company_id,
                "company_name": companies.get(company_id) or "",
                "snapshot_version": None,
                "current_version": quote.version_no,
                "reason": "added",
            }
        )
    return stale


def _total_sum_summaries(db: Session, task: AnalysisTask) -> dict[str, dict]:
    """按企业汇总价格 Excel 的分项金额，供「申报总价 vs 分项汇总」校验。

    只有所有分项都能用 ``quantity * unit_price`` 计算时才返回汇总；覆盖不完整
    的清单不参与比较，避免把未纳入的分项误判成总价偏差。
    """
    project = db.get(Project, task.project_id)
    if project is None:
        return {}
    summaries: dict[str, dict] = {}
    for company_id, rows in quote_service.list_price_items(db, project).items():
        if len(rows) < 2:
            continue
        amounts: list[float] = []
        for row in rows:
            try:
                quantity = float(row.get("quantity"))
                unit_price = float(row.get("unit_price"))
            except (TypeError, ValueError):
                amounts = []
                break
            if quantity <= 0 or unit_price <= 0:
                amounts = []
                break
            amounts.append(quantity * unit_price)
        if not amounts:
            continue
        summaries[company_id] = {
            "item_sum": round(sum(amounts), 2),
            "item_count": len(rows),
            "covered_count": len(amounts),
            "covered": True,
        }
    return summaries


def _run_price_stage(
    db: Session,
    task: AnalysisTask,
    companies: list[dict],
    blocks_by_company: dict[str, list[BlockRef]],
) -> dict:
    """执行价格维度并返回覆盖情况。

    返回的 coverage 会写入任务进度，结果页据此提示「哪些企业未识别到报价」，
    避免识别失败被静默当作「没有异常」。
    """
    # 报价只从任务快照读取（人工 > 抽取，见 _ensure_price_snapshot）。
    snapshot = (task.analysis_config or {}).get("price_snapshot") or {}
    entries = snapshot.get("entries") or {}
    quotes: list[Quote] = []
    missing: list[str] = []
    source_counts = {"manual": 0, "import": 0, "auto": 0}
    for company in companies:
        entry = entries.get(company["company_id"])
        quote = quote_from_snapshot(entry) if entry else None
        if quote:
            quotes.append(quote)
            origin = quote.origin if quote.origin in source_counts else "auto"
            source_counts[origin] += 1
        else:
            missing.append(company["company_name"])

    coverage = {
        "expected": len(companies),
        "recognized": len(quotes),
        "missing_companies": missing,
        "status": "completed",
        "manual_count": source_counts["manual"] + source_counts["import"],
        "imported_count": source_counts["import"],
        "auto_count": source_counts["auto"],
    }
    if not quotes:
        _log(db, task, "未识别到结构化投标总报价，价格异常分析无结果", "warning")
        coverage["status"] = "no_quote"
        return coverage

    thresholds = task.analysis_config.get("thresholds") or {}
    findings = analyze_prices(quotes, thresholds=thresholds)
    # 单家质量项（大小写不一致、总价与分项汇总不符）与「多家串通」规则分开
    # 统计，也不参与组合风险
    quality_findings = analyze_quote_quality(quotes, thresholds=thresholds)
    quality_findings.extend(
        analyze_total_sum_mismatch(
            quotes,
            _total_sum_summaries(db, task),
            thresholds=thresholds,
        )
    )
    if not findings and not quality_findings:
        _log(db, task, f"识别到 {len(quotes)} 家总报价，未触发价格异常规则")
        coverage["finding_count"] = 0
        return coverage
    mean = sum(q.amount for q in quotes) / len(quotes)
    drafts = build_price_evidences(findings, mean) + build_price_evidences(
        quality_findings, mean
    )
    for draft in drafts:
        participants = [
            (
                quote["company_id"],
                quote["company_name"],
                "participant",
                quote["source"],
            )
            for quote in draft.evidence_data.get("quotes", [])
        ]
        _draft_to_evidence(db, task, None, draft, participants)
    _log(
        db,
        task,
        f"价格异常分析完成，触发 {len(findings)} 条规则"
        + (f"，另有 {len(quality_findings)} 条单家质量提示" if quality_findings else ""),
    )
    coverage["finding_count"] = len(findings) + len(quality_findings)
    coverage["quality_count"] = len(quality_findings)
    db.flush()
    return coverage


def _apply_price_risk_to_pairs(db: Session, task: AnalysisTask) -> None:
    price_evidences = list(
        db.scalars(
            select(ComparisonEvidence).where(
                ComparisonEvidence.analysis_task_id == task.id,
                ComparisonEvidence.evidence_type == EvidenceType.PRICE.value,
                ComparisonEvidence.is_current.is_(True),
            )
        )
    )
    coverage: list[tuple[set[str], str]] = []
    for evidence in price_evidences:
        # 单家质量项（大小写不一致等）不是串通线索，不计入组合价格风险
        if evidence.evidence_subtype in QUALITY_RULES:
            continue
        company_ids = {
            p.company_id
            for p in evidence.participants
        }
        coverage.append((company_ids, evidence.severity))

    pairs = list(
        db.scalars(select(ComparisonPair).where(ComparisonPair.analysis_task_id == task.id))
    )
    for pair in pairs:
        severities = [
            severity
            for company_ids, severity in coverage
            if {pair.company_a_id, pair.company_b_id} <= company_ids
        ]
        level, reasons = price_risk(severities)
        pair.price_risk = level
        # 重算综合风险时必须带上取证维度，否则 high 的文件指纹证据会被这里覆盖
        pair.overall_risk = max_risk(
            pair.text_risk, pair.personnel_risk, pair.price_risk, pair.forensic_risk
        )
        existing = [
            reason
            for reason in (pair.risk_reasons or [])
            if not reason.startswith("涉及") and "价格异常规则" not in reason
        ]
        pair.risk_reasons = existing + reasons


def retry_pair(db: Session, task: AnalysisTask, pair: ComparisonPair) -> ComparisonPair:
    if task.status == TaskStatus.RUNNING.value:
        raise AnalysisValidationError("任务正在执行中，不能重试单个企业组合")
    snapshot = {c["company_id"]: c for c in task.company_snapshot.get("companies", [])}
    companies = list(snapshot.values())
    blocks_by_company = {c["company_id"]: _blocks_for_snapshot(db, c) for c in companies}
    people_by_company = {
        company_id: extract_people(blocks)
        for company_id, blocks in blocks_by_company.items()
    }
    thresholds = task.analysis_config.get("thresholds") or {}
    if Dimension.TEXT.value in task.analysis_config.get("dimensions", ALL_DIMENSIONS):
        (
            text_rules,
            chunks_by_company,
            text_index,
            tender_baseline,
            template_profile,
        ) = _prepare_text_engine(db, task, blocks_by_company, thresholds)
    else:
        text_rules, chunks_by_company, text_index, tender_baseline = (
            text_thresholds(thresholds),
            {},
            None,
            None,
        )
        template_profile = TemplateProfile()
    # 经验模板库来自任务快照，重试时同样复用，保证同一任务前后一致
    template_library = (
        _load_template_library(db, task, thresholds)
        if Dimension.TEXT.value in task.analysis_config.get("dimensions", ALL_DIMENSIONS)
        else None
    )
    template_hits: dict[str, int] = {}
    # 单组重试同样按当前生效配置启用语义召回；默认关闭时零额外开销。
    semantic_config, semantic_provider = _prepare_semantic_engine(
        db, task, task.analysis_config.get("dimensions", ALL_DIMENSIONS)
    )

    # 结构/错字取证依赖批次上下文（招标标题、批次共性错字），重试单条也要重建
    forensic_context = _prepare_forensic_context(db, task, blocks_by_company, snapshot)

    # 保留历史证据与执行记录，只将旧证据标记为非当前，避免直接覆盖历史
    for evidence in list(pair.evidences):
        evidence.is_current = False
    for text_result in list(
        db.scalars(select(TextSimilarityResult).where(TextSimilarityResult.pair_id == pair.id))
    ):
        db.delete(text_result)
    pair.status = PairStatus.PENDING.value
    pair.text_risk = RiskLevel.NONE.value
    pair.personnel_risk = RiskLevel.NONE.value
    pair.price_risk = RiskLevel.NONE.value
    pair.forensic_risk = RiskLevel.NONE.value
    pair.overall_risk = RiskLevel.NONE.value
    pair.risk_reasons = []
    db.flush()

    _run_pair(
        db,
        task,
        pair,
        people_by_company,
        blocks_by_company,
        chunks_by_company,
        text_index,
        tender_baseline,
        text_rules,
        template_profile,
        record_progress=False,
        forensic_context=forensic_context,
        template_library=template_library,
        # 单组重试同样累加模板命中，否则重试过的组合不会计入片段使用次数
        template_hits=template_hits,
        semantic_provider=semantic_provider,
        semantic_config=semantic_config,
    )
    # 只重算本组合的聚类，其他组合不受影响
    assign_clusters(db, task.id, pair_ids=[pair.id])
    _apply_price_risk_to_pairs(db, task)
    if template_hits:
        template_service.bump_hits(db, template_hits)

    pairs = list(
        db.scalars(select(ComparisonPair).where(ComparisonPair.analysis_task_id == task.id))
    )
    if all(p.status == PairStatus.COMPLETED.value for p in pairs):
        task.status = TaskStatus.COMPLETED.value
        task.error_message = None
        task.finished_at = utcnow()
        task.input_snapshot = staleness.project_snapshot(db, task.project_id)
    _log(db, task, f"企业组合 {pair.id} 已重新执行")
    db.commit()
    db.refresh(pair)
    return pair


def cancel_task(db: Session, task: AnalysisTask, actor: User | None = None) -> AnalysisTask:
    """取消排队中或执行中的分析任务。

    只有 ``queued`` / ``running`` 可以取消；已完成、已失败或已取消的任务
    再次取消属于无效操作，返回业务错误而不是静默成功，前端才能给出准确提示。
    取消是协作式的：这里先把数据库状态置为 ``cancelled``，运行中的 Worker
    在每个企业组合开始前会重新读取状态并提前退出。
    """
    if task.status not in {TaskStatus.QUEUED.value, TaskStatus.RUNNING.value}:
        raise AnalysisValidationError("仅排队中或执行中的分析任务可以取消")
    task.status = TaskStatus.CANCELLED.value
    task.error_message = "已被用户手动取消"
    task.finished_at = utcnow()
    _log(db, task, "用户取消分析任务", "warning")
    project = db.get(Project, task.project_id)
    if project:
        project_service.refresh_project_status(db, project)
    audit.log_audit(db, "analysis.cancel", "analysis_task", task.id, actor)
    db.commit()

    # 尽力撤销尚未开始或仍在排队的 Celery 任务。同步模式没有 Celery，
    # 且 revoke 失败不应影响“已取消”这一业务结果，因此只记日志。
    if not settings.sync_tasks:
        celery_task_id = getattr(task, "celery_task_id", None) or task.id
        try:
            from app.workers.celery_app import celery_app

            celery_app.control.revoke(celery_task_id, terminate=False)
        except Exception:  # pragma: no cover - broker 不可用时的兜底
            logger.warning("撤销 Celery 任务失败：%s", celery_task_id, exc_info=True)
    return task


def _tender_content_signature(file: OriginalFile) -> str:
    """招标正文指纹：页数 + 各页文本长度 + 整体哈希。

    重新解析同一份内容不应触发过期提示，所以不能用 updated_at；只有正文真的
    变了（空页 → OCR 出正文）才需要重新分析。
    """
    pages = sorted(file.pages, key=lambda page: page.page_index)
    digest = hashlib.sha256()
    for page in pages:
        text = (page.page_text or "").strip()
        digest.update(f"{page.page_index}:{len(text)}:".encode())
        digest.update(text.encode())
    return digest.hexdigest()


def _tender_baseline_stale(db: Session, task: AnalysisTask) -> dict | None:
    """招标文件在任务启动后被重新解析/替换 → 本任务的公共内容排除已过期。

    任务把招标文件版本固化在 ``tender_file_version_id``，重新解析不会改变该
    id，但正文会变（典型场景：扫描件先解析为空页，开启 OCR 后重试成功）。
    用任务启动时固化的正文指纹对比当前正文，避免 updated_at 的假阳性。
    """
    if not task.tender_file_version_id:
        return None
    tender = db.get(OriginalFile, task.tender_file_version_id)
    if tender is None:
        return {
            "reason": "deleted",
            "file_name": None,
            "updated_at": None,
            "message": "本次分析使用的招标文件已不存在，公共内容排除结论需要重新计算",
        }
    snapshot = (task.analysis_config or {}).get("tender_signature")
    if not snapshot:
        # 旧任务没有指纹：退回时间判断，只提示、不阻断
        started = task.started_at or task.created_at
        changed = bool(tender.updated_at and started and tender.updated_at > started)
    else:
        changed = snapshot != _tender_content_signature(tender)
    if not changed:
        return None
    return {
        "reason": "reparsed",
        "file_name": tender.file_name,
        "parse_status": tender.parse_status,
        "updated_at": tender.updated_at,
        "message": (
            f"招标文件《{tender.file_name}》在本次分析后正文发生了变化（例如扫描件重新识别），"
            "公共内容排除可能已失效，请按新基准重新分析"
        ),
    }


def task_detail(db: Session, task: AnalysisTask) -> dict:
    pairs = list(
        db.scalars(select(ComparisonPair).where(ComparisonPair.analysis_task_id == task.id))
    )
    names = {
        c["company_id"]: c["company_name"]
        for c in (task.company_snapshot or {}).get("companies", [])
    }
    logs = list(
        db.scalars(
            select(AnalysisTaskLog)
            .where(AnalysisTaskLog.task_id == task.id)
            .order_by(AnalysisTaskLog.created_at)
        )
    )
    stale_reasons = staleness.stale_reasons(db, task)
    return {
        "id": task.id,
        "project_id": task.project_id,
        "task_no": task.task_no,
        "status": task.status,
        # 结果过期：可只读查看，导出接口会拦截
        "is_stale": bool(stale_reasons),
        "stale_reasons": stale_reasons,
        "analysis_config": task.analysis_config,
        "dimensions": task.analysis_config.get("dimensions", []),
        "company_snapshot": task.company_snapshot,
        "companies": [
            {
                "company_id": s.company_id,
                "company_name": s.company_name,
                "file_count": len(s.file_ids or []),
                "total_pages": s.total_pages,
                "complete": s.complete,
            }
            for s in task.company_snapshots
        ],
        "algorithm_version": task.algorithm_version,
        "progress": task.progress,
        # 报价在任务启动后又被修改时，这里提示「结论基于旧报价」
        "stale_price_quotes": _stale_price_quotes(db, task),
        # 招标文件在任务启动后重新解析/替换时，公共内容排除已过期
        "stale_tender_baseline": _tender_baseline_stale(db, task),
        "pair_count": len(pairs),
        "completed_pair_count": sum(1 for p in pairs if p.status == PairStatus.COMPLETED.value),
        "failed_pair_count": sum(1 for p in pairs if p.status == PairStatus.FAILED.value),
        "pairs": [
            {
                "id": pair.id,
                "company_a": names.get(pair.company_a_id, pair.company_a_id),
                "company_b": names.get(pair.company_b_id, pair.company_b_id),
                "status": pair.status,
                "overall_risk": pair.overall_risk,
                "error_message": pair.error_message,
            }
            for pair in pairs
        ],
        "started_at": task.started_at,
        "finished_at": task.finished_at,
        "created_at": task.created_at,
        "error_message": task.error_message,
        "logs": [
            {"level": log.level, "message": log.message, "created_at": log.created_at}
            for log in logs
        ],
    }
