"""压缩包一键批量建企导入.

复用 :mod:`app.services.archive` 的全部安全护栏（Zip Bomb、路径穿越、符号链接、
加密包、文件头魔数），把「一个压缩包 = 多家企业」的常见交付形态拆成：

- 预览：只解析结构并给出候选企业，不写库、不保留任何临时文件；
- 导入：按候选企业创建/复用项目内企业，逐份入库为 ``OriginalFile``，
  由调用方统一排队解析。

分组规则：优先取条目的一级目录名；根目录文件则取文件名 ``_`` / ``-`` 之前的
前缀，否则取去掉扩展名的文件名。这样既能覆盖「每家企业一个文件夹」的标准
打包方式，也兼容「企业名_报价.pdf」这类平铺压缩包。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Company, OriginalFile, Project, User
from app.models.enums import CompanyStatus, FileKind
from app.services import audit, file_service, project_service, rule_service
from app.services.archive import (
    ArchiveError,
    ArchiveResult,
    StagedArchiveFile,
    expand_archive,
)
from app.storage import get_storage


class BulkImportError(Exception):
    """批量导入的校验错误：整包拒绝，调用方转 400。"""


@dataclass
class _ResolvedGroup:
    company_name: str
    files: list[StagedArchiveFile]
    existing_company_id: str | None = None
    created: bool = False


def _company_name_for(entry_name: str) -> str:
    path = PurePosixPath(entry_name)
    if len(path.parts) > 1:
        return path.parts[0].strip()
    stem = path.stem.strip()
    for separator in ("_", "-"):
        if separator in stem:
            prefix = stem.split(separator, 1)[0].strip()
            if prefix:
                return prefix
    return stem


def _group_documents(documents: list[StagedArchiveFile]) -> dict[str, list[StagedArchiveFile]]:
    groups: dict[str, list[StagedArchiveFile]] = {}
    for document in documents:
        name = _company_name_for(document.file_name)
        if not name:
            continue
        groups.setdefault(name, []).append(document)
    return groups


def _existing_companies(
    db: Session, project_id: str, names: list[str]
) -> dict[str, str]:
    if not names:
        return {}
    rows = db.execute(
        select(Company.id, Company.company_name).where(
            Company.project_id == project_id,
            Company.company_name.in_(names),
            Company.deleted_at.is_(None),
        )
    ).all()
    return {name: company_id for company_id, name in rows}


def preview(db: Session, project: Project, result: ArchiveResult) -> dict:
    """返回候选企业列表；不写库、不保留临时文件（清理由调用方负责）。"""
    groups = _group_documents(result.documents)
    existing = _existing_companies(db, project.id, list(groups))
    companies = []
    for name, files in groups.items():
        companies.append(
            {
                "company_name": name,
                "exists": name in existing,
                "existing_company_id": existing.get(name),
                "files": [
                    {
                        "path": item.file_name,
                        "file_name": PurePosixPath(item.file_name).name,
                        "size": item.size,
                    }
                    for item in files
                ],
            }
        )
    return {
        "companies": companies,
        "skipped": result.skipped,
        "total_files": len(result.documents) + len(result.skipped),
        "company_limit": rule_service.active_limits_config(db)["max_companies_per_project"],
    }


def parse_mapping(raw: str | None) -> dict[str, str | None]:
    """解析前端提交的 ``mapping`` JSON。

    值为 ``null`` / 空字符串表示跳过该分组；其余值作为修改后的企业名。
    """
    if raw is None or not raw.strip() or raw.strip() == "null":
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BulkImportError(f"mapping 不是合法的 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise BulkImportError("mapping 必须是「原分组名 → 企业名」的 JSON 对象")
    cleaned: dict[str, str | None] = {}
    for key, value in data.items():
        original = str(key).strip()
        if not original:
            continue
        if value is None:
            cleaned[original] = None
        else:
            cleaned[original] = str(value).strip()
    return cleaned


def _resolve_groups(
    groups: dict[str, list[StagedArchiveFile]], mapping: dict[str, str | None]
) -> tuple[dict[str, list[StagedArchiveFile]], list[dict]]:
    resolved: dict[str, list[StagedArchiveFile]] = {}
    skipped: list[dict] = []
    for original, files in groups.items():
        target = mapping.get(original, original)
        if target is None or not target:
            skipped.append(
                {
                    "company_name": original,
                    "reason": "已在 mapping 中标记为跳过",
                }
            )
            continue
        if len(target) > 255:
            raise BulkImportError(f"企业名称过长（最多 255 字符）：{target}")
        resolved.setdefault(target, []).extend(files)
    return resolved, skipped


def _existing_active_file_counts(
    db: Session, project_id: str, company_ids: list[str]
) -> dict[str, int]:
    if not company_ids:
        return {}
    rows = db.execute(
        select(OriginalFile.company_id, func.count())
        .where(
            OriginalFile.project_id == project_id,
            OriginalFile.company_id.in_(company_ids),
            OriginalFile.kind == FileKind.BID.value,
            OriginalFile.is_active.is_(True),
        )
        .group_by(OriginalFile.company_id)
    ).all()
    return {company_id: count for company_id, count in rows}


def _create_company(
    db: Session, project: Project, name: str, sort_order: int, actor: User | None
) -> Company:
    company = Company(
        project_id=project.id,
        company_name=name,
        credit_code=None,
        status=CompanyStatus.INCOMPLETE.value,
        sort_order=sort_order,
        participate_analysis=True,
    )
    db.add(company)
    db.flush()
    audit.log_audit(db, "company.create", "company", company.id, actor, {"name": name})
    project_service.refresh_project_status(db, project)
    return company


def import_archive(
    db: Session,
    project: Project,
    result: ArchiveResult,
    *,
    mapping_raw: str | None,
    actor: User | None,
) -> dict:
    """把展开后的压缩包按企业入库。

    所有文件均已通过 :func:`expand_archive` 的路径、压缩炸弹与魔数校验；
    这里只负责建企/复用、入库与审计。任何校验失败都在写入前抛出，避免
    出现「建了一半」的中间状态。
    """
    groups = _group_documents(result.documents)
    mapping = parse_mapping(mapping_raw)
    resolved, skipped_groups = _resolve_groups(groups, mapping)
    if not resolved:
        return {
            "created_companies": 0,
            "reused_companies": 0,
            "imported_files": 0,
            "file_ids": [],
            "skipped": result.skipped + skipped_groups,
            "companies": [],
        }

    existing = _existing_companies(db, project.id, list(resolved))
    current_total = (
        db.scalar(
            select(func.count())
            .select_from(Company)
            .where(
                Company.project_id == project.id,
                Company.deleted_at.is_(None),
            )
        )
        or 0
    )
    limits = rule_service.active_limits_config(db)
    company_limit = int(limits["max_companies_per_project"])
    document_limit = int(limits["max_documents_per_target"])
    new_names = [name for name in resolved if name not in existing]
    if current_total + len(new_names) > company_limit:
        raise BulkImportError(
            f"项目企业数量将超过上限 {company_limit} 家"
            f"（已有 {current_total} 家，本次新增 {len(new_names)} 家）"
        )

    existing_file_counts = _existing_active_file_counts(
        db, project.id, [company_id for company_id in existing.values()]
    )
    for name in resolved:
        company_id = existing.get(name)
        already = existing_file_counts.get(company_id, 0) if company_id else 0
        if already + len(resolved[name]) > document_limit:
            raise BulkImportError(
                f"企业「{name}」的投标文件将超过 "
                f"{document_limit} 份上限"
                f"（已有 {already} 份，本次 {len(resolved[name])} 份）"
            )

    max_order = (
        db.scalar(
            select(func.max(Company.sort_order)).where(
                Company.project_id == project.id,
                Company.deleted_at.is_(None),
            )
        )
        or 0
    )

    companies: list[dict] = []
    file_ids: list[str] = []
    saved_keys: list[str] = []
    staged_documents = [item for files in resolved.values() for item in files]
    created_count = 0
    try:
        for offset, (name, files) in enumerate(resolved.items(), start=1):
            company_id = existing.get(name)
            if company_id:
                company = db.get(Company, company_id)
                if company is None:
                    raise BulkImportError(f"企业「{name}」已不存在，请刷新后重试")
                created = False
            else:
                company = _create_company(db, project, name, max_order + offset, actor)
                created = True
                created_count += 1

            company_file_ids: list[str] = []
            for item in files:
                record = file_service.persist_staged_file(
                    db,
                    project,
                    company,
                    FileKind.BID.value,
                    item,
                    actor=actor,
                    commit=False,
                )
                file_ids.append(record.id)
                saved_keys.append(record.storage_key)
                company_file_ids.append(record.id)
            companies.append(
                {
                    "company_id": company.id,
                    "company_name": company.company_name,
                    "created": created,
                    "file_count": len(company_file_ids),
                    "file_ids": company_file_ids,
                }
            )

        audit.log_audit(
            db,
            "file.bulk_import",
            "project",
            project.id,
            actor,
            {
                "created_companies": created_count,
                "reused_companies": len(resolved) - created_count,
                "imported_files": len(file_ids),
                "skipped": len(result.skipped) + len(skipped_groups),
            },
            entity_name=project.project_name,
        )
        db.commit()
    except BaseException:
        db.rollback()
        for key in saved_keys:
            get_storage().delete(key)
        raise
    finally:
        # local 存储会 move 临时文件；unlink 对已移动的文件是安全的空操作。
        for item in staged_documents:
            Path(item.temp_path).unlink(missing_ok=True)

    return {
        "created_companies": created_count,
        "reused_companies": len(resolved) - created_count,
        "imported_files": len(file_ids),
        "file_ids": file_ids,
        "skipped": result.skipped + skipped_groups,
        "companies": companies,
    }


async def stage_archive_upload(upload: UploadFile) -> ArchiveResult:
    """把上传的 ZIP / 7Z 落临时文件并展开。

    调用方负责在预览结束后清理 ``result.documents`` 的临时文件；导入流程会在
    入库后自行清理。解压失败统一抛 :class:`BulkImportError`。
    """
    file_name = os.path.basename(upload.filename or "archive")
    suffix = Path(file_name).suffix.lower().lstrip(".")
    if suffix not in settings.archive_extension_set:
        raise BulkImportError("请上传 ZIP 或 7Z 压缩包")
    limit = settings.max_archive_mb * 1024 * 1024
    try:
        temp_path, _size, _hash, _actual = await file_service.stage_upload_to_temp(
            upload, limit, allow_archive=True
        )
    except file_service.FileValidationError as exc:
        raise BulkImportError(str(exc)) from exc
    try:
        return expand_archive(
            Path(temp_path),
            suffix,
            allowed=settings.allowed_extensions,
            max_file_bytes=settings.max_upload_size_mb * 1024 * 1024,
            max_total_bytes=settings.max_archive_uncompressed_mb * 1024 * 1024,
            max_entries=settings.max_archive_entries,
            max_compression_ratio=settings.max_archive_compression_ratio,
        )
    except (ArchiveError, file_service.FileValidationError) as exc:
        raise BulkImportError(str(exc)) from exc
    finally:
        Path(temp_path).unlink(missing_ok=True)
