"""围标团伙关系图谱数据。

把一次分析任务里的企业组合整理成「节点 + 异常连线 + 团伙分组」，供前端用
原生 SVG 渲染。团伙分组是关系图谱上的连通分量：只有中/高风险连线参与聚类，
低风险与无风险组合仍然返回连线，但不会把企业串成团伙。
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AnalysisTask, ComparisonEvidence, ComparisonPair, Project
from app.models.enums import EvidenceType, RiskLevel
from app.services import staleness

RISK_LABELS = {
    RiskLevel.NONE.value: "无",
    RiskLevel.LOW.value: "低",
    RiskLevel.MEDIUM.value: "中",
    RiskLevel.HIGH.value: "高",
}
_RISK_ORDER = {
    RiskLevel.NONE.value: 0,
    RiskLevel.LOW.value: 1,
    RiskLevel.MEDIUM.value: 2,
    RiskLevel.HIGH.value: 3,
}
_DIMENSION_LABELS = {
    EvidenceType.TEXT.value: "文本",
    EvidenceType.PERSONNEL.value: "人员",
    EvidenceType.PRICE.value: "价格",
    EvidenceType.FILE.value: "取证",
    EvidenceType.METADATA.value: "取证",
}
_SIGNIFICANT = {RiskLevel.MEDIUM.value, RiskLevel.HIGH.value}


def _get_task(
    db: Session, project_id: str, task_id: str | None = None
) -> AnalysisTask | None:
    if task_id:
        task = db.get(AnalysisTask, task_id)
        if not task or task.project_id != project_id:
            return None
        return task
    return db.scalars(
        select(AnalysisTask)
        .where(AnalysisTask.project_id == project_id)
        .order_by(AnalysisTask.created_at.desc())
        .limit(1)
    ).first()


def _max_risk(left: str, right: str) -> str:
    return left if _RISK_ORDER.get(left, 0) >= _RISK_ORDER.get(right, 0) else right


def _evidence_counts(
    pair: ComparisonPair,
    pair_counts: Counter,
    price_rows: list[ComparisonEvidence],
) -> dict[str, int]:
    companies = {pair.company_a_id, pair.company_b_id}
    price_count = sum(
        1
        for evidence in price_rows
        if companies <= {participant.company_id for participant in evidence.participants}
    )
    return {
        EvidenceType.TEXT.value: pair_counts[EvidenceType.TEXT.value],
        EvidenceType.PERSONNEL.value: pair_counts[EvidenceType.PERSONNEL.value],
        EvidenceType.PRICE.value: price_count + pair_counts[EvidenceType.PRICE.value],
        EvidenceType.FILE.value: pair_counts[EvidenceType.FILE.value],
        EvidenceType.METADATA.value: pair_counts[EvidenceType.METADATA.value],
    }


def _edge_summary(pair: ComparisonPair, counts: dict[str, int]) -> str:
    reasons = [str(reason) for reason in (pair.risk_reasons or []) if str(reason).strip()]
    if reasons:
        return "；".join(dict.fromkeys(reasons))
    parts = []
    for key, label in _DIMENSION_LABELS.items():
        count = counts.get(key, 0)
        if count:
            parts.append(f"{label}维度 {count} 条证据")
    return "；".join(parts) or "存在待复核的异常线索"


def _build_clusters(
    names: dict[str, str], edges: list[dict]
) -> list[dict]:
    parents: dict[str, str] = {company_id: company_id for company_id in names}

    def find(item: str) -> str:
        while parents[item] != item:
            parents[item] = parents[parents[item]]
            item = parents[item]
        return item

    def union(left: str, right: str) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parents[root_right] = root_left

    significant = [
        edge
        for edge in edges
        if edge["overall_risk"] in _SIGNIFICANT
        or any(
            edge[f"{dimension}_risk"] in _SIGNIFICANT
            for dimension in ("text", "personnel", "price", "forensic")
        )
    ]
    for edge in significant:
        if edge["source"] in parents and edge["target"] in parents:
            union(edge["source"], edge["target"])

    grouped: dict[str, list[dict]] = defaultdict(list)
    for edge in significant:
        grouped[find(edge["source"])].append(edge)
    members: dict[str, set[str]] = defaultdict(set)
    for edge in significant:
        root = find(edge["source"])
        members[root].add(edge["source"])
        members[root].add(edge["target"])

    clusters = []
    for root, edge_rows in grouped.items():
        company_ids = sorted(members[root])
        if len(company_ids) < 2:
            continue
        digest = hashlib.sha1("|".join(company_ids).encode("utf-8")).hexdigest()[:16]
        dimensions = set()
        reasons: list[str] = []
        risk_level = RiskLevel.NONE.value
        evidence_total = 0
        for edge in edge_rows:
            risk_level = _max_risk(risk_level, edge["overall_risk"])
            for dimension in ("text", "personnel", "price", "forensic"):
                if edge[f"{dimension}_risk"] != RiskLevel.NONE.value or edge["evidence_counts"].get(
                    "file" if dimension == "forensic" else dimension, 0
                ):
                    dimensions.add(_DIMENSION_LABELS.get(
                        EvidenceType.FILE.value if dimension == "forensic" else dimension,
                        dimension,
                    ))
            if edge.get("summary"):
                reasons.append(edge["summary"])
            evidence_total += sum(edge["evidence_counts"].values())
        clusters.append(
            {
                "cluster_id": digest,
                "name": "",
                "company_ids": company_ids,
                "companies": [names.get(company_id, company_id) for company_id in company_ids],
                "risk_level": risk_level,
                "dimensions": sorted(dimensions),
                "pair_ids": [edge["pair_id"] for edge in edge_rows],
                "pair_count": len(edge_rows),
                "evidence_count": evidence_total,
                "core_reasons": list(dict.fromkeys(reasons))[:5],
            }
        )

    clusters.sort(
        key=lambda item: (
            -_RISK_ORDER.get(item["risk_level"], 0),
            -item["evidence_count"],
            item["cluster_id"],
        )
    )
    for index, cluster in enumerate(clusters, start=1):
        cluster["name"] = f"疑似团伙 {index}"
    return clusters


def build(
    db: Session,
    project: Project,
    task_id: str | None = None,
    pair_ids: list[str] | None = None,
) -> dict:
    """返回 ``nodes`` / ``edges`` / ``clusters``，无任务时全部为空。"""
    task = _get_task(db, project.id, task_id)
    if task is None:
        return {
            "task": None,
            "is_stale": False,
            "stale_reasons": [],
            "nodes": [],
            "edges": [],
            "clusters": [],
        }

    names = {
        item["company_id"]: item["company_name"]
        for item in (task.company_snapshot or {}).get("companies", [])
    }
    pair_query = select(ComparisonPair).where(ComparisonPair.analysis_task_id == task.id)
    if pair_ids:
        pair_query = pair_query.where(ComparisonPair.id.in_(pair_ids))
    pairs = list(db.scalars(pair_query.order_by(ComparisonPair.created_at)))

    evidences = list(
        db.scalars(
            select(ComparisonEvidence).where(
                ComparisonEvidence.analysis_task_id == task.id,
                ComparisonEvidence.is_current.is_(True),
            )
        )
    )
    pair_counts: dict[str, Counter] = defaultdict(Counter)
    company_evidences: dict[str, set[str]] = defaultdict(set)
    for evidence in evidences:
        if evidence.comparison_pair_id:
            pair_counts[evidence.comparison_pair_id][evidence.evidence_type] += 1
        for participant in evidence.participants:
            company_evidences[participant.company_id].add(evidence.id)

    price_rows = [
        evidence
        for evidence in evidences
        if evidence.evidence_type == EvidenceType.PRICE.value
    ]
    pair_company = {}
    for pair in pairs:
        pair_company[pair.id] = {pair.company_a_id, pair.company_b_id}
    for evidence in price_rows:
        participant_ids = {participant.company_id for participant in evidence.participants}
        for pair_id, companies in pair_company.items():
            if companies <= participant_ids:
                for company_id in companies:
                    company_evidences[company_id].add(evidence.id)

    edges = []
    node_risk: dict[str, str] = {company_id: RiskLevel.NONE.value for company_id in names}
    for pair in pairs:
        counts = _evidence_counts(pair, pair_counts[pair.id], price_rows)
        if (
            pair.overall_risk == RiskLevel.NONE.value
            and not any(
                pair.__getattribute__(f"{dimension}_risk") != RiskLevel.NONE.value
                for dimension in ("text", "personnel", "price", "forensic")
            )
            and not sum(counts.values())
        ):
            continue
        edge = {
            "pair_id": pair.id,
            "source": pair.company_a_id,
            "target": pair.company_b_id,
            "company_a_id": pair.company_a_id,
            "company_b_id": pair.company_b_id,
            "company_a": names.get(pair.company_a_id, pair.company_a_id),
            "company_b": names.get(pair.company_b_id, pair.company_b_id),
            "overall_risk": pair.overall_risk,
            "weighted_similarity": pair.weighted_similarity,
            "max_similarity": pair.max_similarity,
            "matched_chars": pair.matched_chars,
            "text_risk": pair.text_risk,
            "personnel_risk": pair.personnel_risk,
            "price_risk": pair.price_risk,
            "forensic_risk": pair.forensic_risk,
            "evidence_counts": counts,
            "summary": _edge_summary(pair, counts),
        }
        edges.append(edge)
        node_risk[pair.company_a_id] = _max_risk(
            node_risk.get(pair.company_a_id, RiskLevel.NONE.value), pair.overall_risk
        )
        node_risk[pair.company_b_id] = _max_risk(
            node_risk.get(pair.company_b_id, RiskLevel.NONE.value), pair.overall_risk
        )

    clusters = _build_clusters(names, edges)
    cluster_of: dict[str, str] = {}
    for cluster in clusters:
        for company_id in cluster["company_ids"]:
            cluster_of[company_id] = cluster["cluster_id"]

    nodes = [
        {
            "company_id": company_id,
            "name": name,
            "max_risk": node_risk.get(company_id, RiskLevel.NONE.value),
            "evidence_count": len(company_evidences.get(company_id, set())),
            "cluster_id": cluster_of.get(company_id),
        }
        for company_id, name in names.items()
    ]
    nodes.sort(
        key=lambda item: (
            -_RISK_ORDER.get(item["max_risk"], 0),
            -item["evidence_count"],
            item["name"],
        )
    )

    stale_reasons = staleness.stale_reasons(db, task)
    return {
        "task": {
            "id": task.id,
            "task_no": task.task_no,
            "status": task.status,
            "algorithm_version": task.algorithm_version,
            "finished_at": task.finished_at,
            "created_at": task.created_at,
        },
        "is_stale": bool(stale_reasons),
        "stale_reasons": stale_reasons,
        "nodes": nodes,
        "edges": edges,
        "clusters": clusters,
    }
