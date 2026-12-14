from __future__ import annotations

from collections import Counter, defaultdict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AnalysisTask, ComparisonEvidence, ComparisonPair, Project
from app.models.enums import EvidenceType, ReviewStatus, RiskLevel, TaskStatus
from app.services import evidence_context, staleness

# 统一外观：拆分后的模块仍从这里导出，旧导入路径保持 100% 兼容。
from app.services.excel_export import (
    _display_tz as _display_tz,
    _format_display_time as _format_display_time,
    _forensics_detail as _forensics_detail,
    export_excel as export_excel,
)
from app.services.review_service import (
    ReviewError as ReviewError,
    _write_review as _write_review,
    apply_review as apply_review,
    review_cluster as review_cluster,
)
from app.services.task_diff_service import (
    _evidence_identity as _evidence_identity,
    _evidence_identity_label as _evidence_identity_label,
    task_diff as task_diff,
)

RISK_LABELS = {
    RiskLevel.NONE.value: "无",
    RiskLevel.LOW.value: "低",
    RiskLevel.MEDIUM.value: "中",
    RiskLevel.HIGH.value: "高",
}
REVIEW_LABELS = {
    ReviewStatus.PENDING.value: "待审核",
    ReviewStatus.CONFIRMED.value: "确认异常线索",
    ReviewStatus.EXCLUDED.value: "正常/排除",
    ReviewStatus.UNDECIDED.value: "暂不判断",
}
TYPE_LABELS = {
    EvidenceType.TEXT.value: "文本相似",
    EvidenceType.PERSONNEL.value: "人员重复",
    EvidenceType.PRICE.value: "价格异常",
    EvidenceType.FILE.value: "文件指纹",
    EvidenceType.METADATA.value: "文档元数据",
}
# 报价来源：报告「报价汇总表」与清单页共用同一套文案
QUOTE_SOURCE_LABELS = {
    "manual": "手工补录",
    "import": "批量导入",
    "auto": "自动识别",
}
# 取证类证据的子类型标签：Excel 报告与风险列表共用
SUBTYPE_LABELS = {
    "identical_file": "同一份文件",
    "shared_metadata": "元数据同源",
    "shared_image": "相同图片",
    "shared_rsid": "修订标识同源",
    "shared_contact": "共用联系方式",
    "unusual_duration_match": "非常规工期一致",
    "role_roster_match": "项目班子一致",
    "line_item_duplicate": "逐项单价雷同",
    "line_item_proportional": "清单等比例系数浮动",
    "total_sum_mismatch": "分项合价与总价不一致（质量提示）",
    "structure_similarity": "文档结构相似",
    "shared_anomaly": "同一处非规范写法",
    "amount_case_mismatch": "大小写金额不一致",
    "quote_needs_confirmation": "自动识别金额待确认",
}

_RISK_ORDER = {
    RiskLevel.NONE.value: 0,
    RiskLevel.LOW.value: 1,
    RiskLevel.MEDIUM.value: 2,
    RiskLevel.HIGH.value: 3,
}

TYPE_CODES = {
    EvidenceType.TEXT.value: "TEXT",
    EvidenceType.PERSONNEL.value: "PERSONNEL",
    EvidenceType.PRICE.value: "PRICE",
    EvidenceType.FILE.value: "FILE",
    EvidenceType.METADATA.value: "META",
}


def get_task(
    db: Session,
    project_id: str,
    task_id: str | None = None,
    finished_only: bool = False,
) -> AnalysisTask | None:
    if task_id:
        task = db.get(AnalysisTask, task_id)
        if not task or task.project_id != project_id:
            return None
        if finished_only and task.status not in {
            TaskStatus.COMPLETED.value,
            TaskStatus.PARTIAL.value,
        }:
            return None
        return task
    query = select(AnalysisTask).where(AnalysisTask.project_id == project_id)
    if finished_only:
        query = query.where(
            AnalysisTask.status.in_(
                [TaskStatus.COMPLETED.value, TaskStatus.PARTIAL.value]
            )
        )
    return db.scalars(query.order_by(AnalysisTask.created_at.desc()).limit(1)).first()


def _snapshot_names(task: AnalysisTask) -> dict[str, str]:
    return {
        c["company_id"]: c["company_name"]
        for c in (task.company_snapshot or {}).get("companies", [])
    }


def _price_evidences(db: Session, task: AnalysisTask) -> list[ComparisonEvidence]:
    return list(
        db.scalars(
            select(ComparisonEvidence).where(
                ComparisonEvidence.analysis_task_id == task.id,
                ComparisonEvidence.evidence_type == EvidenceType.PRICE.value,
                ComparisonEvidence.is_current.is_(True),
            )
        )
    )


def overview(db: Session, project: Project, task_id: str | None = None) -> dict:
    task = get_task(db, project.id, task_id)
    if task is None:
        return {
            "task": None,
            "is_stale": False,
            "stale_reasons": [],
            "stats": {
                "participant_count": 0,
                "pair_count": 0,
                "text_evidence_count": 0,
                "personnel_duplicate_count": 0,
                "price_abnormal_company_count": 0,
                "pending_review_count": 0,
                "risk_distribution": {},
            },
            "matrix": [],
            "pairs": [],
            "top_evidences": [],
            "tasks": task_history(db, project.id),
        }

    names = _snapshot_names(task)
    pairs = list(
        db.scalars(
            select(ComparisonPair)
            .where(ComparisonPair.analysis_task_id == task.id)
            .order_by(ComparisonPair.created_at)
        )
    )
    price_evidences = _price_evidences(db, task)
    all_evidences = list(
        db.scalars(
            select(ComparisonEvidence)
            .where(
                ComparisonEvidence.analysis_task_id == task.id,
                ComparisonEvidence.is_current.is_(True),
            )
            .order_by(ComparisonEvidence.created_at.desc())
        )
    )

    counts: dict[str, Counter] = defaultdict(Counter)
    for evidence in all_evidences:
        if evidence.comparison_pair_id:
            counts[evidence.comparison_pair_id][evidence.evidence_type] += 1

    pair_rows = []
    risk_distribution: Counter = Counter()
    for pair in pairs:
        price_for_pair = [
            evidence
            for evidence in price_evidences
            if pair.company_a_id in {p.company_id for p in evidence.participants}
            and pair.company_b_id in {p.company_id for p in evidence.participants}
        ]
        row = {
            "pair_id": pair.id,
            "company_a_id": pair.company_a_id,
            "company_b_id": pair.company_b_id,
            "company_a": names.get(pair.company_a_id, pair.company_a_id),
            "company_b": names.get(pair.company_b_id, pair.company_b_id),
            "weighted_similarity": pair.weighted_similarity,
            "max_similarity": pair.max_similarity,
            "matched_chars": pair.matched_chars,
            "text_risk": pair.text_risk,
            "personnel_risk": pair.personnel_risk,
            "price_risk": pair.price_risk,
            "forensic_risk": pair.forensic_risk,
            "overall_risk": pair.overall_risk,
            "text_count": counts[pair.id][EvidenceType.TEXT.value],
            "personnel_count": counts[pair.id][EvidenceType.PERSONNEL.value],
            # 价格证据有两类：项目级规则（报价集中/等差/尾数，挂在参与企业上）
            # 与组合级逐项单价雷同（挂在组合上）。两处口径必须合并，否则
            # 「逐项单价」证据会在价格列里凭空消失。
            "price_count": len(price_for_pair)
            + counts[pair.id][EvidenceType.PRICE.value],
            # 文件级取证：同一份文件被两家提交 / 元数据指向同一编写环境
            "file_count": counts[pair.id][EvidenceType.FILE.value],
            "metadata_count": counts[pair.id][EvidenceType.METADATA.value],
            "status": pair.status,
        }
        pair_rows.append(row)
        risk_distribution[pair.overall_risk] += 1

    text_evidences = [e for e in all_evidences if e.evidence_type == EvidenceType.TEXT.value]
    personnel_evidences = [e for e in all_evidences if e.evidence_type == EvidenceType.PERSONNEL.value]
    personnel_names = set()
    for evidence in personnel_evidences:
        if evidence.evidence_data.get("name"):
            personnel_names.add(evidence.evidence_data["name"])
        if evidence.evidence_data.get("name_a"):
            personnel_names.add(evidence.evidence_data["name_a"])
        if evidence.evidence_data.get("name_b"):
            personnel_names.add(evidence.evidence_data["name_b"])

    price_companies = {
        participant.company_id
        for evidence in price_evidences
        for participant in evidence.participants
    }
    # 价格维度的覆盖情况由分析阶段写入任务进度；这里原样下发给前端做显式提示。
    price_coverage = (
        (task.progress or {}).get("price") or {}
    ).get("coverage") or {}

    top_evidences = sorted(
        all_evidences,
        key=lambda e: (_RISK_ORDER.get(e.severity, 0), e.created_at),
        reverse=True,
    )[:10]

    top_payload = []
    for evidence in top_evidences:
        company_names = [p.company_name for p in evidence.participants]
        evidence_companies = list(dict.fromkeys(company_names))
        if evidence.comparison_pair_id:
            pair = next((p for p in pairs if p.id == evidence.comparison_pair_id), None)
            if pair:
                evidence_companies = [
                    names.get(pair.company_a_id, ""),
                    names.get(pair.company_b_id, ""),
                ]
        top_payload.append(
            {
                "id": evidence.id,
                "pair_id": evidence.comparison_pair_id,
                "evidence_type": evidence.evidence_type,
                "subtype": evidence.evidence_subtype,
                "severity": evidence.severity,
                "summary": evidence.summary,
                "review_status": evidence.review_status,
                "companies": evidence_companies,
            }
        )

    stale_reasons = staleness.stale_reasons(db, task)
    return {
        "is_stale": bool(stale_reasons),
        "stale_reasons": stale_reasons,
        "task": {
            "id": task.id,
            "task_no": task.task_no,
            "status": task.status,
            "created_at": task.created_at,
            "finished_at": task.finished_at,
            "dimensions": task.analysis_config.get("dimensions", []),
            "algorithm_version": task.algorithm_version,
            "is_stale": bool(stale_reasons),
            "stale_reasons": stale_reasons,
        },
        "stats": {
            "participant_count": len(names),
            "pair_count": len(pairs),
            "text_evidence_count": len(text_evidences),
            # 有效 = 没有命中招标公共内容、不是批次共同模板、也不是封面字段雷同
            "effective_text_count": sum(
                1
                for e in text_evidences
                if not e.evidence_data.get("excluded_by_tender")
                and not e.evidence_data.get("excluded_by_template")
                and not e.evidence_data.get("low_information")
                and not e.evidence_data.get("cover_only")
            ),
            "template_text_count": sum(
                1
                for e in text_evidences
                if e.evidence_data.get("excluded_by_template")
                or e.evidence_data.get("low_information")
            ),
            "cover_text_count": sum(
                1 for e in text_evidences if e.evidence_data.get("cover_only")
            ),
            "personnel_duplicate_count": len(personnel_names),
            "price_abnormal_company_count": len(price_companies),
            # 文件级取证：文件指纹相同 / 元数据同源
            "file_evidence_count": sum(
                1 for e in all_evidences if e.evidence_type == EvidenceType.FILE.value
            ),
            "metadata_evidence_count": sum(
                1 for e in all_evidences if e.evidence_type == EvidenceType.METADATA.value
            ),
            # 价格维度覆盖情况：识别到报价的企业数 / 应识别企业数 / 未识别的企业
            "price_coverage": price_coverage,
            "pending_review_count": sum(
                1 for e in all_evidences if e.review_status == ReviewStatus.PENDING.value
            ),
            "risk_distribution": {
                level: risk_distribution.get(level, 0)
                for level in ["high", "medium", "low", "none"]
            },
        },
        "matrix": pair_rows,
        "pairs": pair_rows,
        "top_evidences": top_payload,
        "project_level_evidences": _project_level_payload(db, all_evidences),
        "tasks": task_history(db, project.id),
    }


def _project_level_payload(db: Session, evidences: list[ComparisonEvidence]) -> list[dict]:
    """项目级证据（无企业组合，如价格/报价质量项）的完整清单。

    这类证据不会出现在任何一个企业组合的三栏视图中，审核入口只能放在
    比对结果页。这里返回全部条目（不截断），保证不会有证据「无处可审」。
    """
    project_level = [e for e in evidences if e.comparison_pair_id is None]
    if not project_level:
        return []
    codes = evidence_codes(db, project_level)
    project_level.sort(key=lambda e: (_RISK_ORDER.get(e.severity, 0), e.created_at), reverse=True)
    payload = []
    for evidence in project_level:
        item = _evidence_summary(evidence)
        payload.append(
            {
                "id": evidence.id,
                "evidence_code": codes.get(evidence.id),
                "evidence_type": evidence.evidence_type,
                "subtype": evidence.evidence_subtype,
                "severity": evidence.severity,
                "summary": evidence.summary,
                "review_status": evidence.review_status,
                "companies": item.get("companies") or [],
                "created_at": evidence.created_at,
            }
        )
    return payload


def task_history(db: Session, project_id: str) -> list[dict]:
    tasks = list(
        db.scalars(
            select(AnalysisTask)
            .where(AnalysisTask.project_id == project_id)
            .order_by(AnalysisTask.created_at.desc())
        )
    )
    return [
        {
            "id": t.id,
            "task_no": t.task_no,
            "status": t.status,
            "created_at": t.created_at,
            "finished_at": t.finished_at,
            "algorithm_version": t.algorithm_version,
            "company_count": len((t.company_snapshot or {}).get("companies", [])),
            "is_stale": bool(staleness.stale_reasons(db, t)),
            "stale_reasons": staleness.stale_reasons(db, t),
        }
        for t in tasks
    ]


def _pair_evidences(db: Session, pair: ComparisonPair) -> list[ComparisonEvidence]:
    """组合下的全部证据（含同时涉及两家企业的价格异常证据）。"""
    task = db.get(AnalysisTask, pair.analysis_task_id)
    evidences = [evidence for evidence in pair.evidences if evidence.is_current]
    if task:
        price_evidences = _price_evidences(db, task)
        for evidence in price_evidences:
            participant_ids = {p.company_id for p in evidence.participants}
            if {pair.company_a_id, pair.company_b_id} <= participant_ids:
                evidences.append(evidence)
    evidences.sort(key=lambda e: (_RISK_ORDER.get(e.severity, 0), e.created_at), reverse=True)
    return evidences


def pair_detail(db: Session, pair: ComparisonPair) -> dict:
    task = db.get(AnalysisTask, pair.analysis_task_id)
    names = _snapshot_names(task)
    evidences = _pair_evidences(db, pair)
    counts = Counter(e.evidence_type for e in evidences)
    text_evidences = [e for e in evidences if e.evidence_type == EvidenceType.TEXT.value]
    excluded = sum(
        1 for e in text_evidences if (e.evidence_data or {}).get("excluded_by_tender")
    )
    templated = sum(
        1
        for e in text_evidences
        if (e.evidence_data or {}).get("excluded_by_template")
        or (e.evidence_data or {}).get("low_information")
    )
    return {
        "pair": {
            "id": pair.id,
            "task_id": pair.analysis_task_id,
            "project_id": task.project_id if task else None,
            "company_a_id": pair.company_a_id,
            "company_b_id": pair.company_b_id,
            "company_a": names.get(pair.company_a_id, pair.company_a_id),
            "company_b": names.get(pair.company_b_id, pair.company_b_id),
            "weighted_similarity": pair.weighted_similarity,
            "max_similarity": pair.max_similarity,
            "matched_chars": pair.matched_chars,
            "text_risk": pair.text_risk,
            "personnel_risk": pair.personnel_risk,
            "price_risk": pair.price_risk,
            "forensic_risk": pair.forensic_risk,
            "overall_risk": pair.overall_risk,
            "risk_reasons": pair.risk_reasons,
            "status": pair.status,
            "error_message": pair.error_message,
        },
        "counts": {
            "text": counts[EvidenceType.TEXT.value],
            "personnel": counts[EvidenceType.PERSONNEL.value],
            "price": counts[EvidenceType.PRICE.value],
            "file": counts[EvidenceType.FILE.value],
            "metadata": counts[EvidenceType.METADATA.value],
        },
        # 统一数量口径：识别数 / 两类排除数 / 有效数。
        # 排除只针对文本证据；文件指纹与元数据证据不存在「公共内容」概念。
        "count_breakdown": {
            "text": {
                "identified": len(text_evidences),
                "excluded_by_tender": excluded,
                "excluded_by_template": templated,
                # 直接按三类排除都未命中计数，避免同一证据同时命中两类时被减两次
                "effective": sum(
                    1
                    for e in text_evidences
                    if not (e.evidence_data or {}).get("excluded_by_tender")
                    and not (e.evidence_data or {}).get("excluded_by_template")
                    and not (e.evidence_data or {}).get("low_information")
                    and not (e.evidence_data or {}).get("cover_only")
                ),
            }
        },
        "is_stale": bool(staleness.stale_reasons(db, task)),
        "stale_reasons": staleness.stale_reasons(db, task),
        "evidences": _with_group_positions([_evidence_summary(e) for e in evidences]),
    }


def pair_evidences(
    db: Session,
    pair: ComparisonPair,
    *,
    evidence_type: str | None = None,
    review_status: str | None = None,
    severity: str | None = None,
    tender: str | None = None,
    cluster_lead_only: bool = False,
    min_cluster_size: int | None = None,
    review_queue: str | None = None,
    page: int = 1,
    page_size: int = 20,
    before: int = evidence_context.DEFAULT_BEFORE_CHARS,
    after: int = evidence_context.DEFAULT_AFTER_CHARS,
) -> dict:
    """按需返回证据及其默认上下文（比对分析页首屏只加载这一份数据）。"""
    evidences = _pair_evidences(db, pair)
    counts = Counter(e.evidence_type for e in evidences)
    filtered = []
    for evidence in evidences:
        if evidence_type and evidence.evidence_type != evidence_type:
            continue
        if review_status and evidence.review_status != review_status:
            continue
        if severity and evidence.severity != severity:
            continue
        if cluster_lead_only and evidence.cluster_lead_id not in (None, evidence.id):
            continue
        if min_cluster_size and (evidence.cluster_size or 1) < min_cluster_size:
            continue
        if review_queue == "pending" and evidence.review_status != ReviewStatus.PENDING.value:
            continue
        if review_queue == "reviewed" and evidence.review_status == ReviewStatus.PENDING.value:
            continue
        data = evidence.evidence_data or {}
        excluded_tender = bool(data.get("excluded_by_tender"))
        excluded_template = bool(data.get("excluded_by_template"))
        if tender == "hit" and not excluded_tender:
            continue
        if tender == "template" and not excluded_template:
            continue
        # 「有效」= 两类排除都不命中的证据
        if tender == "effective" and (excluded_tender or excluded_template):
            continue
        filtered.append(evidence)

    total = len(filtered)
    # 聚类字段由服务端预先算好（cluster_index/size），分页不会改变「第 N / 共 M」；
    # 排序把线索整体放在一起，合并出来的大线索更容易被先看到。
    filtered.sort(
        key=lambda item: (
            -{"high": 3, "medium": 2, "low": 1}.get(item.severity, 0),
            -(item.cluster_size or 1),
            item.cluster_id or "",
            item.cluster_index or 0,
        )
    )
    start = max(0, (page - 1) * page_size)
    rows = filtered[start : start + page_size]
    reader = evidence_context.BlockReader(db)
    items = []
    for evidence in rows:
        summary = _evidence_summary(evidence)
        summary["sides"] = evidence_context.build_sides(
            db,
            evidence,
            before=before,
            after=after,
            reader=reader,
        )
        items.append(summary)
    _with_group_positions(items)
    task = db.get(AnalysisTask, pair.analysis_task_id)
    stale_reasons = staleness.stale_reasons(db, task)
    return {
        "pair_id": pair.id,
        "is_stale": bool(stale_reasons),
        "stale_reasons": stale_reasons,
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "counts": {
            "text": counts[EvidenceType.TEXT.value],
            "personnel": counts[EvidenceType.PERSONNEL.value],
            "price": counts[EvidenceType.PRICE.value],
            "file": counts[EvidenceType.FILE.value],
            "metadata": counts[EvidenceType.METADATA.value],
        },
        "context": {
            "before_chars": before,
            "after_chars": after,
            "step_chars": evidence_context.CONTEXT_STEP_CHARS,
            "max_chars": evidence_context.MAX_CONTEXT_CHARS,
        },
    }


def _source_summary(source: dict | None) -> dict | None:
    if not source:
        return None
    return {
        "file_id": source.get("file_id"),
        "file_name": source.get("file_name"),
        "file_type": source.get("file_type"),
        "file_version": source.get("file_version"),
        "page_index": source.get("page_index"),
        "page_start": source.get("page_start"),
        "page_end": source.get("page_end"),
        "printed_page_number": source.get("printed_page_number"),
        "block_id": source.get("block_id"),
        "chunk_id": source.get("chunk_id"),
        "chapter": source.get("chapter"),
        "section": source.get("section"),
        "section_path": source.get("section_path"),
        "sheet_name": source.get("sheet_name"),
        "content_type": source.get("content_type"),
        "start_offset": source.get("start_offset"),
        "end_offset": source.get("end_offset"),
        "ranges": source.get("ranges") or [],
        "snippet": source.get("snippet"),
        "bbox": source.get("bbox"),
        "locator_precision": source.get("locator_precision"),
    }


def _evidence_summary(evidence: ComparisonEvidence) -> dict:
    data = evidence.evidence_data or {}
    return {
        "id": evidence.id,
        "evidence_type": evidence.evidence_type,
        "subtype": evidence.evidence_subtype,
        "severity": evidence.severity,
        "summary": evidence.summary,
        "review_status": evidence.review_status,
        # 是否命中招标文件公共内容（被排除的雷同内容仍保留识别记录）
        "excluded_by_tender": bool(data.get("excluded_by_tender")),
        # 是否属于批次共同模板（行业范本/通用套话，同样保留记录但不计风险）
        "excluded_by_template": bool(data.get("excluded_by_template")),
        "template_presence": data.get("template_presence"),
        "pair_id": evidence.comparison_pair_id,
        "source_a": _source_summary(evidence.source_a),
        "source_b": _source_summary(evidence.source_b),
        "companies": [p.company_name for p in evidence.participants],
        "created_at": evidence.created_at,
        # 同一组候选文本块可能命中多处相似片段，用候选标识分组展示
        "group_key": _group_key(data),
        "matched_chars": data.get("matched_chars"),
        # v5 文本证据：局部一致度 + 分块相似度；单条证据不再展示风险等级
        "similarity_percent": data.get("similarity_percent"),
        "local_ratio": data.get("local_ratio"),
        "local_similarity_percent": data.get("local_similarity_percent"),
        "chunk_similarity": data.get("chunk_similarity"),
        "effective_chars": data.get("effective_chars"),
        "public_ratio": data.get("public_ratio") or data.get("exclusion_ratio") or 0,
        "low_information": bool(data.get("low_information")),
        "match_interval_count": data.get("match_interval_count"),
        # 线索（聚类）：同一段落的跨页/跨块命中合成一条，审核按线索进行
        "cluster_id": evidence.cluster_id,
        "cluster_size": evidence.cluster_size or 1,
        "cluster_index": evidence.cluster_index or 0,
        "cluster_lead_id": evidence.cluster_lead_id,
        "is_cluster_lead": evidence.cluster_lead_id == evidence.id,
    }


def _group_key(data: dict) -> str | None:
    """同一组候选文本块的证据共享同一个分组标识。"""
    chunk_a = data.get("chunk_a_id")
    chunk_b = data.get("chunk_b_id")
    if not chunk_a or not chunk_b:
        return None
    return f"{chunk_a}|{chunk_b}"


def _with_group_positions(items: list[dict]) -> list[dict]:
    """给同一组内的证据标注「第 N 处 / 共 M 处」。"""
    groups: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        key = item.get("group_key")
        if key:
            groups[key].append(item)
    for members in groups.values():
        total = len(members)
        for index, member in enumerate(members, start=1):
            member["group_index"] = index
            member["group_size"] = total
    for item in items:
        if not item.get("group_key"):
            item["group_index"] = None
            item["group_size"] = None
    return items


def evidence_detail(
    db: Session, evidence: ComparisonEvidence, *, include_code: bool = False
) -> dict:
    pair = evidence.pair
    task = db.get(AnalysisTask, evidence.analysis_task_id)
    project = db.get(Project, evidence.project_id)
    names = _snapshot_names(task) if task else {}
    records = list(evidence.review_records)
    payload = {
        "id": evidence.id,
        "project_id": evidence.project_id,
        "project_name": project.project_name if project else "",
        "project_code": project.project_code if project else None,
        "task_id": evidence.analysis_task_id,
        "task_no": task.task_no if task else None,
        "task_status": task.status if task else None,
        "pair_id": evidence.comparison_pair_id,
        "company_a_id": pair.company_a_id if pair else None,
        "company_b_id": pair.company_b_id if pair else None,
        "company_a": names.get(pair.company_a_id) if pair else None,
        "company_b": names.get(pair.company_b_id) if pair else None,
        "evidence_type": evidence.evidence_type,
        "evidence_type_label": TYPE_LABELS.get(evidence.evidence_type, evidence.evidence_type),
        "evidence_subtype": evidence.evidence_subtype,
        "severity": evidence.severity,
        "summary": evidence.summary,
        "evidence_data": evidence.evidence_data,
        "source_a": _source_summary(evidence.source_a),
        "source_b": _source_summary(evidence.source_b),
        # 双方命中片段与默认上下文，供三栏对照直接渲染
        "sides": evidence_context.build_sides(db, evidence),
        "participants": [
            {
                "company_id": p.company_id,
                "company_name": p.company_name,
                "role": p.role,
                "source": _source_summary(p.source),
            }
            for p in evidence.participants
        ],
        "review_status": evidence.review_status,
        "reviewer_name": records[-1].reviewer_name if records else "",
        "companies": [p.company_name for p in evidence.participants if p.company_name],
        "files": _evidence_files(evidence),
        "viewer_link": _viewer_link(evidence),
        "cluster_id": evidence.cluster_id,
        "cluster_size": evidence.cluster_size or 1,
        "cluster_index": evidence.cluster_index or 0,
        "cluster_lead_id": evidence.cluster_lead_id,
        "cluster_members": _cluster_members(db, evidence),
        "review_records": [
            {
                "id": record.id,
                "reviewer_name": record.reviewer_name,
                "old_status": record.old_status,
                "new_status": record.new_status,
                "comment": record.comment,
                "created_at": record.created_at,
            }
            for record in records
        ],
        "algorithm_version": evidence.algorithm_version,
        "created_at": evidence.created_at,
    }
    if include_code:
        # 编号需要扫描整个 (任务, 类型) 分区（窗口函数），三栏每次点选证据都会调用
        # 本接口，因此默认不计算，由需要编号的入口（结果页详情弹窗）显式开启。
        payload["evidence_code"] = evidence_codes(db, [evidence]).get(evidence.id)
    return payload


def _viewer_link(evidence: ComparisonEvidence) -> str:
    """跳转到所属项目的三栏比对详情；项目级证据（无组合）跳到比对结果页。"""
    if evidence.comparison_pair_id:
        return (
            f"#/projects/{evidence.project_id}"
            f"?tab=analysis&pair={evidence.comparison_pair_id}&evidence={evidence.id}"
        )
    return f"#/projects/{evidence.project_id}?tab=results"


def _evidence_files(evidence: ComparisonEvidence) -> list[dict]:
    """证据相关的原始文件与页码，供详情弹窗展示。"""
    files: list[dict] = []
    for source in (evidence.source_a, evidence.source_b):
        if source and source.get("file_id"):
            files.append(
                {
                    "file_id": source.get("file_id"),
                    "file_name": source.get("file_name"),
                    "page_index": source.get("page_index"),
                    "printed_page_number": source.get("printed_page_number"),
                }
            )
    for participant in evidence.participants:
        source = participant.source or {}
        if source.get("file_id"):
            files.append(
                {
                    "file_id": source.get("file_id"),
                    "file_name": source.get("file_name"),
                    "page_index": source.get("page_index"),
                    "printed_page_number": source.get("printed_page_number"),
                    "company_name": participant.company_name,
                }
            )
    return files


def _cluster_members(db: Session, evidence: ComparisonEvidence) -> list[dict]:
    """同一线索下的全部证据（轻量摘要），供三栏页折叠展示。"""
    if not evidence.cluster_id or (evidence.cluster_size or 1) <= 1:
        return []
    rows = db.scalars(
        select(ComparisonEvidence)
        .where(
            ComparisonEvidence.cluster_id == evidence.cluster_id,
            ComparisonEvidence.is_current.is_(True),
        )
        .order_by(ComparisonEvidence.cluster_index)
    )
    return [
        {
            "id": row.id,
            "cluster_index": row.cluster_index,
            "severity": row.severity,
            "review_status": row.review_status,
            "summary": row.summary,
            "page_index": (row.source_a or {}).get("page_index"),
        }
        for row in rows
    ]


def evidence_context_payload(
    db: Session,
    evidence: ComparisonEvidence,
    side: str,
    before: int,
    after: int,
) -> dict:
    """按需读取某一侧的扩展上下文。"""
    try:
        return evidence_context.build_side_context(
            db, evidence, side, before=before, after=after
        )
    except ValueError as exc:
        raise ValueError(str(exc))


def _project_code_head(project: Project | None) -> str:
    """证据编号的项目段。

    优先使用项目编号；没有编号时用「项目名简写 + 创建日期」生成可读标识，
    避免把内部占位符 NO-CODE 暴露给审核人员。
    """
    if project is None:
        return "NO-CODE"
    code = (project.project_code or "").strip()
    if code:
        return code
    name = "".join((project.project_name or "").split())[:8] or "项目"
    created = project.created_at.strftime("%Y%m%d") if project.created_at else ""
    return f"{name}{created}" if created else name


def evidence_code(
    project: Project | None, task_no: int, evidence_type: str, seq: int
) -> str:
    """PRD 5.7：项目编号-任务编号-证据类型-序号，例 DEMO-2026-001-T03-TEXT-0001。"""
    head = _project_code_head(project)
    type_code = TYPE_CODES.get(evidence_type, str(evidence_type).upper())
    return f"{head}-T{int(task_no):02d}-{type_code}-{seq:04d}"


def evidence_codes(db: Session, rows: list[ComparisonEvidence]) -> dict[str, str]:
    """批量计算证据编号（``{evidence_id: code}``），供导出与详情共用。

    编号必须全系统一致：页面展示的编号与 Excel 报告的编号必须能直接对应，
    否则报告无法反向定位到系统里的证据。
    """
    if not rows:
        return {}
    task_ids = {row.analysis_task_id for row in rows}
    project_ids = {row.project_id for row in rows}
    tasks = {
        task.id: task
        for task in db.scalars(select(AnalysisTask).where(AnalysisTask.id.in_(task_ids)))
    }
    projects = {
        project.id: project
        for project in db.scalars(select(Project).where(Project.id.in_(project_ids)))
    }
    sequences = _evidence_sequences(db, rows)
    return {
        row.id: evidence_code(
            projects.get(row.project_id),
            tasks[row.analysis_task_id].task_no if row.analysis_task_id in tasks else 0,
            row.evidence_type,
            sequences.get(row.id, 0),
        )
        for row in rows
    }


def _evidence_sequences(
    db: Session, rows: list[ComparisonEvidence]
) -> dict[str, int]:
    """同一 (任务, 类型) 内的证据序号。

    跨 is_current=False 的历史行一起编号，保证重跑后编号不变（可能有空洞）。
    """
    pairs = {(row.analysis_task_id, row.evidence_type) for row in rows}
    if not pairs:
        return {}
    task_ids = {task_id for task_id, _ in pairs}
    types = {evidence_type for _, evidence_type in pairs}

    # 窗口函数需要在完整分区上计算，但只把本页要用的编号取回来，
    # 避免把整份任务的证据行都传回 Python（任务可能有数万条证据）。
    windowed = (
        select(
            ComparisonEvidence.id.label("id"),
            func.row_number()
            .over(
                partition_by=(
                    ComparisonEvidence.analysis_task_id,
                    ComparisonEvidence.evidence_type,
                ),
                order_by=(ComparisonEvidence.created_at, ComparisonEvidence.id),
            )
            .label("seq"),
        )
        .where(
            ComparisonEvidence.analysis_task_id.in_(task_ids),
            ComparisonEvidence.evidence_type.in_(types),
        )
        .subquery()
    )
    page_ids = [row.id for row in rows]
    statement = select(windowed.c.id, windowed.c.seq).where(windowed.c.id.in_(page_ids))
    try:
        return {row_id: int(seq) for row_id, seq in db.execute(statement).all()}
    except Exception:
        # 旧版 SQLite 不支持窗口函数时退回 Python 编号
        return _evidence_sequences_python(db, task_ids, types)


def _evidence_sequences_python(
    db: Session, task_ids: set[str], types: set[str]
) -> dict[str, int]:
    rows = db.execute(
        select(
            ComparisonEvidence.id,
            ComparisonEvidence.analysis_task_id,
            ComparisonEvidence.evidence_type,
            ComparisonEvidence.created_at,
        )
        .where(
            ComparisonEvidence.analysis_task_id.in_(task_ids),
            ComparisonEvidence.evidence_type.in_(types),
        )
        .order_by(ComparisonEvidence.created_at, ComparisonEvidence.id)
    ).all()
    counters: dict[tuple[str, str], int] = defaultdict(int)
    sequences: dict[str, int] = {}
    for row_id, task_id, evidence_type, _ in rows:
        key = (task_id, evidence_type)
        counters[key] += 1
        sequences[row_id] = counters[key]
    return sequences
