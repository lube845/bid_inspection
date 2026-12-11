"""判断一次比对结果是否已经过期。

任务完成时把当时的项目输入（公司集合、有效文件集合、每份文件的解析页数/
字数、算法版本）写入 ``AnalysisTask.input_snapshot``。之后任何增删公司、
增删或替换文件、重新解析导致正文变化、算法版本升级，都会让快照对不上。

过期结果仍可只读查看（历史结论有留存价值），但导出接口会拦截，前端需要
醒目提示原因并引导重新比对。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import AnalysisTask, Company, ComparisonPair, OriginalFile
from app.models.enums import TaskStatus


def project_snapshot(db: Session, project_id: str) -> dict:
    """当前项目输入快照。只登记仍有效的公司与非软删除文件。"""
    companies = list(
        db.scalars(
            select(Company).where(
                Company.project_id == project_id,
                Company.deleted_at.is_(None),
            )
        )
    )
    files = list(
        db.scalars(
            select(OriginalFile).where(
                OriginalFile.project_id == project_id,
                OriginalFile.is_active.is_(True),
            )
        )
    )
    documents = {}
    for file in files:
        pages = list(file.pages or [])
        page_count = len(pages) if pages else int(file.page_count or 0)
        char_count = sum(len(page.page_text or "") for page in pages)
        documents[file.id] = {
            "company_id": file.company_id,
            "kind": file.kind,
            "page_count": page_count,
            "char_count": char_count,
            "parse_status": file.parse_status,
        }
    return {
        "algorithm_version": settings.algorithm_version,
        "companies": sorted(company.id for company in companies),
        "documents": documents,
    }


def stale_reasons(db: Session, task: AnalysisTask | None) -> list[str]:
    """返回结果过期的原因；空列表表示结果可用。"""
    if task is None or task.status not in {
        TaskStatus.COMPLETED.value,
        TaskStatus.PARTIAL.value,
    }:
        return []

    reasons: list[str] = []
    if task.algorithm_version and task.algorithm_version != settings.algorithm_version:
        reasons.append("比对算法已升级，旧结果的口径与当前版本不同")

    current = project_snapshot(db, task.project_id)
    saved = task.input_snapshot or {}

    if saved:
        saved_companies = set(saved.get("companies") or [])
        saved_documents = saved.get("documents") or {}
        current_companies = set(current["companies"])
        current_documents = current["documents"]

        added_companies = current_companies - saved_companies
        removed_companies = saved_companies - current_companies
        if added_companies:
            reasons.append(f"比对完成后新增了 {len(added_companies)} 家公司")
        if removed_companies:
            reasons.append(f"比对公司中有 {len(removed_companies)} 家已被删除")

        # 删公司会级联让文件失效，这类变化已由「删除了 N 家」覆盖
        added_documents = {
            doc_id
            for doc_id in current_documents.keys() - saved_documents.keys()
            if current_documents[doc_id].get("company_id") not in added_companies
        }
        removed_documents = {
            doc_id
            for doc_id in saved_documents.keys() - current_documents.keys()
            if saved_documents[doc_id].get("company_id") not in removed_companies
        }
        if added_documents:
            reasons.append(f"新增了 {len(added_documents)} 份文件")
        if removed_documents:
            reasons.append(f"删除了 {len(removed_documents)} 份文件")

        changed = [
            doc_id
            for doc_id, info in saved_documents.items()
            if doc_id in current_documents
            and (
                current_documents[doc_id].get("char_count") != info.get("char_count")
                or current_documents[doc_id].get("page_count") != info.get("page_count")
            )
        ]
        if changed:
            reasons.append(f"有 {len(changed)} 份文件重新解析后正文发生变化")
    else:
        # 旧任务没有输入快照：退回按创建/完成时间判断
        finished = task.finished_at or task.created_at
        newer_companies = db.scalar(
            select(Company)
            .where(
                Company.project_id == task.project_id,
                Company.created_at > finished,
                Company.deleted_at.is_(None),
            )
            .limit(1)
        )
        newer_documents = db.scalar(
            select(OriginalFile)
            .where(
                OriginalFile.project_id == task.project_id,
                OriginalFile.created_at > finished,
                OriginalFile.is_active.is_(True),
            )
            .limit(1)
        )
        if newer_companies is not None:
            reasons.append("比对完成后项目新增了公司")
        if newer_documents is not None:
            reasons.append("比对完成后项目新增了文件")

    # 旧结果里引用了已经不存在的公司
    pair_company_ids: set[str] = set()
    for a_id, b_id in db.execute(
        select(ComparisonPair.company_a_id, ComparisonPair.company_b_id).where(
            ComparisonPair.analysis_task_id == task.id
        )
    ).all():
        pair_company_ids.add(a_id)
        pair_company_ids.add(b_id)
    missing = pair_company_ids - set(current["companies"])
    if missing:
        reasons.append(
            f"{len(missing)} 家参与比对的公司已被删除，相关组合不再可信"
        )
    return list(dict.fromkeys(reasons))


def is_stale(db: Session, task: AnalysisTask | None) -> bool:
    return bool(stale_reasons(db, task))
