from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AnalysisTask, ComparisonEvidence, ComparisonPair, Project
from app.models.enums import EvidenceType, ReviewStatus


def _evidence_identity(evidence: ComparisonEvidence) -> str:
    """跨任务匹配证据的稳定键.

    文本证据用「组合 + 块对」，其余用「组合/参与企业 + 类型 + 子类型 + 关键值」。
    重跑会生成新行 id，只有内容键能跨任务对上。
    """
    data = evidence.evidence_data or {}
    company_ids = "|".join(sorted({p.company_id for p in evidence.participants}))
    # 组合 id 每次任务都会变，跨任务匹配必须用企业 id 而不是 comparison_pair_id
    pair = evidence.pair
    pair_key = (
        "|".join(sorted([pair.company_a_id, pair.company_b_id]))
        if pair
        else company_ids
    )
    if evidence.evidence_type == EvidenceType.TEXT.value:
        chunk_a = data.get("chunk_a_id") or ""
        chunk_b = data.get("chunk_b_id") or ""
        if chunk_a or chunk_b:
            return f"text|{pair_key}|{chunk_a}|{chunk_b}|{evidence.evidence_subtype}"
        return f"text|{pair_key}|{data.get('matched_text', '')[:40]}"
    if evidence.evidence_type == EvidenceType.PERSONNEL.value:
        return f"personnel|{pair_key}|{data.get('name') or data.get('name_a')}"
    if evidence.evidence_type == EvidenceType.PRICE.value:
        return f"price|{company_ids}|{evidence.evidence_subtype}"
    if evidence.evidence_subtype == "structure_similarity":
        return f"structure|{pair_key}"
    value = data.get("value") or data.get("file_hash") or data.get("term") or ""
    return f"{evidence.evidence_type}|{pair_key}|{evidence.evidence_subtype}|{value}"


def _evidence_identity_label(evidence: ComparisonEvidence) -> str:
    # 文案由统一外观层提供；延迟导入避免模块级循环依赖。
    from app.services.results_service import SUBTYPE_LABELS, TYPE_LABELS

    labels = SUBTYPE_LABELS.get(evidence.evidence_subtype)
    return labels or TYPE_LABELS.get(evidence.evidence_type, evidence.evidence_type)


def task_diff(
    db: Session,
    project: Project,
    current_task_id: str,
    previous_task_id: str | None = None,
) -> dict:
    """比较同一项目的两个分析任务：输入、证据、风险与审核结论的变化。"""
    current = db.get(AnalysisTask, current_task_id)
    if current is None or current.project_id != project.id:
        raise ValueError("分析任务不存在")
    if previous_task_id:
        previous = db.get(AnalysisTask, previous_task_id)
        if previous is None or previous.project_id != project.id:
            raise ValueError("对比目标分析任务不存在")
    else:
        previous = db.scalars(
            select(AnalysisTask)
            .where(
                AnalysisTask.project_id == project.id,
                AnalysisTask.task_no < current.task_no,
            )
            .order_by(AnalysisTask.task_no.desc())
            .limit(1)
        ).first()
    if previous is None:
        raise ValueError("没有可对比的上一次分析任务")

    def evidences_of(task: AnalysisTask) -> list[ComparisonEvidence]:
        return list(
            db.scalars(
                select(ComparisonEvidence).where(
                    ComparisonEvidence.analysis_task_id == task.id,
                    ComparisonEvidence.is_current.is_(True),
                )
            )
        )

    current_evidences = evidences_of(current)
    previous_evidences = evidences_of(previous)
    current_map = {_evidence_identity(e): e for e in current_evidences}
    previous_map = {_evidence_identity(e): e for e in previous_evidences}

    added, removed, changed = [], [], []
    for key, evidence in current_map.items():
        old = previous_map.get(key)
        if old is None:
            added.append(
                {
                    "id": evidence.id,
                    "label": _evidence_identity_label(evidence),
                    "severity": evidence.severity,
                    "summary": evidence.summary,
                    "review_status": evidence.review_status,
                }
            )
        elif old.severity != evidence.severity:
            # 只比风险等级：新任务里证据一律从 pending 开始，把审核状态重置
            # 当成「变化」会让每次对比都刷屏。
            changed.append(
                {
                    "id": evidence.id,
                    "label": _evidence_identity_label(evidence),
                    "old_severity": old.severity,
                    "new_severity": evidence.severity,
                    "old_review_status": old.review_status,
                    "new_review_status": evidence.review_status,
                    "summary": evidence.summary,
                }
            )
    for key, evidence in previous_map.items():
        if key in current_map:
            continue
        removed.append(
            {
                "id": evidence.id,
                "label": _evidence_identity_label(evidence),
                "severity": evidence.severity,
                "summary": evidence.summary,
                "review_status": evidence.review_status,
            }
        )

    # 上次已排除、本次重新出现：证据身份键变了（例如文件替换后文本块重切），
    # 但内容摘要高度相似且上次结论是「正常 / 排除」。这是审计最关心的一类变化。
    previous_excluded = [
        evidence
        for evidence in previous_evidences
        if evidence.review_status == ReviewStatus.EXCLUDED.value
    ]
    reappeared = []
    for item in added:
        if not previous_excluded:
            break
        for old in previous_excluded:
            if old.summary and item["summary"] and (
                old.summary[:40] == item["summary"][:40]
                or old.summary.split("存在")[0] == item["summary"].split("存在")[0]
            ):
                reappeared.append(
                    {
                        **item,
                        "previous_review_status": old.review_status,
                        "previous_summary": old.summary,
                    }
                )
                break

    def files_of(task: AnalysisTask) -> dict[str, dict]:
        result: dict[str, dict] = {}
        for company in (task.company_snapshot or {}).get("companies", []):
            for file in company.get("files") or []:
                result[file["id"]] = {
                    "company_name": company.get("company_name"),
                    "file_name": file.get("file_name"),
                    "version": file.get("version"),
                    "file_hash": file.get("file_hash"),
                }
        return result

    files_current = files_of(current)
    files_previous = files_of(previous)
    file_added = [{"id": key, **files_current[key]} for key in files_current.keys() - files_previous.keys()]
    file_removed = [{"id": key, **files_previous[key]} for key in files_previous.keys() - files_current.keys()]
    file_changed = [
        {
            "id": key,
            "company_name": files_current[key]["company_name"],
            "file_name": files_current[key]["file_name"],
            "old_version": files_previous[key]["version"],
            "new_version": files_current[key]["version"],
        }
        for key in files_current.keys() & files_previous.keys()
        if files_current[key]["file_hash"] != files_previous[key]["file_hash"]
    ]

    def risks_of(task: AnalysisTask) -> dict[str, str]:
        result: dict[str, str] = {}
        for pair in db.scalars(
            select(ComparisonPair).where(ComparisonPair.analysis_task_id == task.id)
        ):
            result[f"{pair.company_a_id}|{pair.company_b_id}"] = pair.overall_risk
        return result

    risks_current = risks_of(current)
    risks_previous = risks_of(previous)
    risk_changes = [
        {
            "pair_key": key,
            "old_risk": risks_previous.get(key),
            "new_risk": risks_current.get(key),
        }
        for key in risks_current.keys() | risks_previous.keys()
        if risks_current.get(key) != risks_previous.get(key)
    ]

    rules_current = (current.analysis_config or {}).get("rule_versions") or {}
    rules_previous = (previous.analysis_config or {}).get("rule_versions") or {}
    rule_changes = [
        {
            "dimension": dimension,
            "old_version": (rules_previous.get(dimension) or {}).get("version_no"),
            "new_version": (rules_current.get(dimension) or {}).get("version_no"),
        }
        for dimension in rules_current.keys() | rules_previous.keys()
        if (rules_current.get(dimension) or {}).get("version_no")
        != (rules_previous.get(dimension) or {}).get("version_no")
    ]

    return {
        "current": {"id": current.id, "task_no": current.task_no},
        "previous": {"id": previous.id, "task_no": previous.task_no},
        "inputs": {
            "files_added": file_added,
            "files_removed": file_removed,
            "files_changed": file_changed,
            "rule_changes": rule_changes,
        },
        "evidences": {
            "added": added,
            "removed": removed,
            "changed": changed,
            "reappeared": reappeared,
        },
        "risks": risk_changes,
        "summary": {
            "added": len(added),
            "removed": len(removed),
            "changed": len(changed),
            "reappeared": len(reappeared),
            "risk_changes": len(risk_changes),
        },
    }
