from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.archive import ArchiveError, StagedArchiveFile, expand_archive
from app.models import (
    AnalysisTask,
    Company,
    DocumentBlock,
    DocumentPage,
    OriginalFile,
    Project,
    User,
)
from app.models.base import utcnow
from app.models.enums import (
    ExtractionMethod,
    FileKind,
    FileParseStatus,
    PageStatus,
)
from app.services import (
    audit,
    document_forensics,
    document_metadata,
    logical_document_service,
    project_service,
    rule_service,
)
from app.services.file_signature import check_file_signature
from app.services.ocr import build_ocr_provider
from app.services.parser import ParseError, parse_document
from app.storage import get_storage
from app.utils.text import normalize

CHUNK_SIZE = 1024 * 1024


class FileValidationError(Exception):
    pass


class FileBatchError(Exception):
    """批量上传被整体拒绝；``rejected`` 列出每个文件的原因。"""

    def __init__(self, rejected: list[dict]):
        self.rejected = rejected
        super().__init__("上传未通过校验")


@dataclass
class _StagedUpload:
    file_name: str
    suffix: str
    temp_path: Path
    size: int
    sha256: str


def _is_archive(suffix: str) -> bool:
    return suffix in settings.archive_extension_set


def _validate_upload(file_name: str, size: int, *, allow_archive: bool = False) -> str:
    suffix = Path(file_name).suffix.lower().lstrip(".")
    if _is_archive(suffix):
        if not allow_archive:
            raise FileValidationError("压缩包应作为待展开文件上传")
        limit_mb = settings.max_archive_mb
    elif suffix in settings.allowed_extensions:
        limit_mb = settings.max_upload_size_mb
    else:
        allowed = "、".join(sorted(settings.allowed_extensions | settings.archive_extension_set))
        raise FileValidationError(f"不支持的文件格式: {suffix or '未知'}，允许: {allowed}")
    if size <= 0:
        raise FileValidationError("文件为空")
    if size > limit_mb * 1024 * 1024:
        label = "压缩包" if _is_archive(suffix) else "单个文件"
        raise FileValidationError(f"{label}不能超过 {limit_mb}MB")
    return suffix


async def _stream_to_temp(
    upload: UploadFile, max_size: int, *, allow_archive: bool = False
) -> tuple[str, int, str, str]:
    """流式落盘并计算哈希，避免把大文件读进内存。

    ``max_size`` 由调用方按文件类型给出；这里只负责读取与哈希。
    """
    file_name = os.path.basename(upload.filename or "unnamed")
    suffix = Path(file_name).suffix.lower().lstrip(".")
    _validate_upload(file_name, 1, allow_archive=allow_archive)

    hasher = hashlib.sha256()
    size = 0
    temp = tempfile.NamedTemporaryFile(delete=False, suffix=f".{suffix}")
    try:
        while True:
            chunk = await upload.read(CHUNK_SIZE)
            if not chunk:
                break
            size += len(chunk)
            if size > max_size:
                label = "压缩包" if _is_archive(suffix) else "单个文件"
                limit_mb = max_size // (1024 * 1024)
                raise FileValidationError(f"{label}不能超过 {limit_mb}MB")
            hasher.update(chunk)
            temp.write(chunk)
        temp.close()
        # 扩展名可被伪造：落盘后用文件头魔数确认真实类型，避免把 ELF / 脚本 /
        # 纯文本伪装成 PDF、DOCX、XLSX 等送进解析器。
        problem = check_file_signature(Path(temp.name), suffix)
        if problem is not None:
            raise FileValidationError(problem)
    except Exception:
        temp.close()
        Path(temp.name).unlink(missing_ok=True)
        raise
    return temp.name, size, hasher.hexdigest(), file_name


def _next_sort_order(db: Session, company_id: str) -> int:
    current = db.scalar(
        select(func.max(OriginalFile.sort_order)).where(
            OriginalFile.company_id == company_id,
            OriginalFile.kind == FileKind.BID.value,
            OriginalFile.is_active.is_(True),
        )
    )
    return (current or 0) + 1


def _persist_staged_file(
    db: Session,
    project: Project,
    company: Company | None,
    kind: str,
    item: _StagedUpload | StagedArchiveFile,
    actor: User | None = None,
    replaces: OriginalFile | None = None,
    *,
    commit: bool = True,
) -> OriginalFile:
    """把已落盘的临时文件搬进存储并建立 OriginalFile 记录。"""
    file_name = item.file_name
    suffix = item.suffix
    storage_key = f"{project.id}/{os.urandom(16).hex()}.{suffix}"
    get_storage().save_from_path(str(item.temp_path), storage_key)

    version = 1
    previous = replaces
    if previous is None and company is not None:
        # 同名文件视为同一份文件的新版本，避免直接覆盖历史证据
        previous = db.scalars(
            select(OriginalFile)
            .where(
                OriginalFile.company_id == company.id,
                OriginalFile.file_name == file_name,
                OriginalFile.is_active.is_(True),
            )
            .order_by(OriginalFile.version.desc())
            .limit(1)
        ).first()
    if previous is not None:
        version = previous.version + 1

    record = OriginalFile(
        project_id=project.id,
        company_id=company.id if company else None,
        kind=kind,
        file_name=file_name,
        file_type=suffix,
        storage_key=storage_key,
        file_size=item.size,
        file_hash=item.sha256,
        version=version,
        page_count=0,
        parse_status=FileParseStatus.PENDING.value,
        sort_order=_next_sort_order(db, company.id) if company else 0,
        is_active=True,
        uploaded_at=utcnow(),
    )
    db.add(record)
    db.flush()

    if previous is not None:
        previous.is_active = False
        previous.parse_status = FileParseStatus.SUPERSEDED.value
        previous.superseded_by_id = record.id
        if company is not None:
            company.confirmed_at = None
            logical_document_service.mark_logical_document_outdated(db, company)
            project_service.refresh_company_status(db, company)

    if company is not None:
        logical_document_service.mark_logical_document_outdated(db, company)
        company.confirmed_at = None
        project_service.refresh_company_status(db, company)

    audit.log_audit(
        db,
        "file.upload",
        "original_file",
        record.id,
        actor,
        {
            "file_name": file_name,
            "kind": kind,
            "company_id": company.id if company else None,
            "version": version,
            "size": item.size,
        },
    )
    project_service.refresh_project_status(db, project)
    if commit:
        db.commit()
        db.refresh(record)
    return record


def persist_staged_file(
    db: Session,
    project: Project,
    company: Company | None,
    kind: str,
    item: _StagedUpload | StagedArchiveFile,
    actor: User | None = None,
    *,
    commit: bool = True,
) -> OriginalFile:
    """公开入口：把已展开的临时文件入库（批量导入复用同一逻辑）。"""
    return _persist_staged_file(
        db, project, company, kind, item, actor=actor, commit=commit
    )


async def stage_upload_to_temp(
    upload: UploadFile, max_size: int, *, allow_archive: bool = False
) -> tuple[str, int, str, str]:
    """公开入口：上传流落临时文件并做魔数校验（批量导入预览/导入复用）。"""
    return await _stream_to_temp(upload, max_size, allow_archive=allow_archive)


async def create_file(
    db: Session,
    project: Project,
    company: Company | None,
    kind: str,
    upload: UploadFile,
    actor: User | None = None,
    replaces: OriginalFile | None = None,
) -> OriginalFile:
    file_name = os.path.basename(upload.filename or "unnamed")
    suffix = Path(file_name).suffix.lower().lstrip(".")
    if suffix not in settings.allowed_extensions:
        raise FileValidationError(f"不支持的文件格式: {suffix or '未知'}")

    max_bytes = settings.max_upload_size_mb * 1024 * 1024
    temp_path, size, file_hash, file_name = await _stream_to_temp(upload, max_bytes)
    _validate_upload(file_name, size)
    staged = _StagedUpload(file_name, suffix, Path(temp_path), size, file_hash)
    try:
        return _persist_staged_file(
            db, project, company, kind, staged, actor=actor, replaces=replaces
        )
    except BaseException:
        staged.temp_path.unlink(missing_ok=True)
        raise


async def upload_files(
    db: Session,
    project: Project,
    company: Company | None,
    kind: str,
    uploads: list[UploadFile],
    actor: User | None = None,
) -> dict:
    """批量上传：普通文件 + ZIP/7Z 压缩包展开，要么全部成功，要么全部拒绝。

    - 普通文件任一不合规：整批拒绝，返回 ``rejected`` 明细；
    - 压缩包损坏 / 加密 / 超总量：整包按硬失败处理，整批拒绝；
    - 压缩包内个别条目不安全或格式不支持：只跳过该条目，在 ``rejected``
      中标记 ``skipped=True``，其余合规文件照常入库；
    - 展开后的文件与普通文件一样建立独立的 OriginalFile 记录，沿用现有
      Celery 异步解析链路（解析由 API 层统一排队）。
    """
    staged: list[_StagedUpload | StagedArchiveFile] = []
    archives: list[_StagedUpload] = []
    rejected: list[dict] = []
    created: list[OriginalFile]
    saved_keys: list[str] = []

    try:
        for upload in uploads:
            file_name = os.path.basename(upload.filename or "unnamed")
            suffix = Path(file_name).suffix.lower().lstrip(".")
            is_archive = suffix in settings.archive_extension_set
            limit_mb = settings.max_archive_mb if is_archive else settings.max_upload_size_mb
            try:
                temp_path, size, file_hash, actual_name = await _stream_to_temp(
                    upload,
                    limit_mb * 1024 * 1024,
                    allow_archive=True,
                )
                _validate_upload(actual_name, size, allow_archive=True)
            except FileValidationError as exc:
                rejected.append({"file_name": file_name, "reason": str(exc)})
                continue
            item = _StagedUpload(actual_name, suffix, Path(temp_path), size, file_hash)
            (archives if is_archive else staged).append(item)

        if rejected:
            raise FileBatchError(rejected)

        unpacked: list[dict] = []
        for archive in archives:
            try:
                result = expand_archive(
                    archive.temp_path,
                    archive.suffix,
                    allowed=settings.allowed_extensions,
                    max_file_bytes=settings.max_upload_size_mb * 1024 * 1024,
                    max_total_bytes=settings.max_archive_uncompressed_mb * 1024 * 1024,
                    max_entries=settings.max_archive_entries,
                    max_compression_ratio=settings.max_archive_compression_ratio,
                )
            except ArchiveError as exc:
                rejected.append({"file_name": archive.file_name, "reason": str(exc)})
                continue
            finally:
                archive.temp_path.unlink(missing_ok=True)
            staged.extend(result.documents)
            if result.documents:
                unpacked.append(
                    {"file_name": archive.file_name, "extracted": len(result.documents)}
                )
            for item in result.skipped:
                rejected.append(
                    {
                        "file_name": f"{archive.file_name} 内的 {item['file_name']}",
                        "reason": item["reason"],
                        "skipped": True,
                    }
                )

        hard = [item for item in rejected if not item.get("skipped")]
        if hard:
            raise FileBatchError(hard)

        existing = db.scalar(
            select(func.count())
            .select_from(OriginalFile)
            .where(
                OriginalFile.project_id == project.id,
                OriginalFile.company_id == (company.id if company else None),
                OriginalFile.kind == kind,
                OriginalFile.is_active.is_(True),
            )
        ) or 0
        total = existing + len(staged)
        document_limit = int(
            rule_service.active_limits_config(db)["max_documents_per_target"]
        )
        if total > document_limit:
            raise FileBatchError(
                [
                    {
                        "file_name": "本次上传",
                        "reason": (
                            f"{'招标文件' if company is None else '该公司的标书'}最多 "
                            f"{document_limit} 份（已有 {existing} 份，"
                            f"本次 {len(staged)} 份，共 {total} 份），请先删除部分文件再上传"
                        ),
                    }
                ]
            )

        created = []
        for item in staged:
            try:
                record = _persist_staged_file(
                    db, project, company, kind, item, actor=actor, commit=False
                )
            except BaseException:
                item.temp_path.unlink(missing_ok=True)
                raise
            created.append(record)
            saved_keys.append(record.storage_key)
        db.commit()
        for record in created:
            db.refresh(record)
    except BaseException:
        for item in staged:
            item.temp_path.unlink(missing_ok=True)
        for archive in archives:
            archive.temp_path.unlink(missing_ok=True)
        db.rollback()
        for key in saved_keys:
            get_storage().delete(key)
        raise

    return {
        "items": created,
        "rejected": [item for item in rejected if item.get("skipped")],
        "archives": unpacked,
    }


async def replace_file(
    db: Session, file: OriginalFile, upload: UploadFile, actor: User | None = None
) -> OriginalFile:
    project = db.get(Project, file.project_id)
    company = db.get(Company, file.company_id) if file.company_id else None
    new_file = await create_file(
        db, project, company, file.kind, upload, actor=actor, replaces=file
    )
    audit.log_audit(
        db,
        "file.replace",
        "original_file",
        new_file.id,
        actor,
        {"file_name": new_file.file_name, "replaced_id": file.id},
        before={"file_id": file.id, "file_name": file.file_name, "version": file.version},
        after={"file_id": new_file.id, "file_name": new_file.file_name, "version": new_file.version},
        entity_name=new_file.file_name,
    )
    project_service.refresh_project_status(db, project)
    db.commit()
    return new_file


def delete_file(db: Session, file: OriginalFile, actor: User | None = None) -> None:
    file.is_active = False
    file.parse_status = FileParseStatus.SUPERSEDED.value
    company = db.get(Company, file.company_id) if file.company_id else None
    project = db.get(Project, file.project_id)
    if company:
        company.confirmed_at = None
        logical_document_service.mark_logical_document_outdated(db, company)
        logical_document_service.rebuild_logical_document(db, company)
        project_service.refresh_company_status(db, company)
    audit.log_audit(db, "file.delete", "original_file", file.id, actor, {"file_name": file.file_name})
    if project:
        project_service.refresh_project_status(db, project)
    db.commit()


def reorder_files(db: Session, company: Company, ordered_file_ids: list[str]) -> None:
    files = {f.id: f for f in logical_document_service.active_company_files(db, company.id)}
    if set(ordered_file_ids) != set(files):
        raise FileValidationError("排序列表必须包含该企业全部有效文件，且不能包含其他文件")
    for order, file_id in enumerate(ordered_file_ids):
        files[file_id].sort_order = order
    company.confirmed_at = None
    logical_document_service.rebuild_logical_document(db, company)
    project_service.refresh_company_status(db, company)
    db.commit()


def confirm_company(db: Session, company: Company, actor: User | None = None) -> Company:
    company.confirmed_at = utcnow()
    project_service.refresh_company_status(db, company)
    project = db.get(Project, company.project_id)
    if project:
        project_service.refresh_project_status(db, project)
    audit.log_audit(db, "company.confirm", "company", company.id, actor)
    db.commit()
    db.refresh(company)
    return company


def parse_file(
    db: Session,
    file_id: str,
    actor: User | None = None,
    auto_start: bool = True,
) -> OriginalFile:
    """同步解析单个文件；Celery 任务与演示种子数据共用此函数。

    auto_start 控制解析完成后是否自动发起两两比对（种子数据自行建任务，需关闭）。
    """
    file = db.get(OriginalFile, file_id)
    if file is None:
        raise FileValidationError("文件不存在")
    if not file.is_active:
        return file
    if file.parse_status == FileParseStatus.SUPERSEDED.value:
        return file

    # 解析结果可能改变招标文件基准（例如扫描件 OCR 前为空页 → 现在有正文），
    # 而分析任务把招标文件版本固化在 tender_file_version_id 里。这里记下「本文件
    # 是否在本项目已有分析任务之前就已存在」：重新解析若改变了正文，需要提示用户
    # 按新基准重新分析，否则会继续查看未做公共内容排除的旧结果。
    previous_status = file.parse_status
    had_analysis = db.scalar(
        select(AnalysisTask.id)
        .where(AnalysisTask.project_id == file.project_id)
        .limit(1)
    ) is not None
    previous_texts = {
        page.page_index: (page.page_text or "").strip()
        for page in file.pages
    }

    file.parse_status = FileParseStatus.PARSING.value
    file.parse_message = None
    db.commit()

    company = db.get(Company, file.company_id) if file.company_id else None
    project = db.get(Project, file.project_id)

    # 重新解析前清空旧页面与文本块
    for page in list(file.pages):
        db.delete(page)
    db.flush()

    try:
        path = get_storage().local_path(file.storage_key)
        # OCR 由系统管理里的「OCR 识别」规则决定是否启用与调用方式
        ocr_provider = build_ocr_provider(rule_service.active_ocr_config(db))
        parsed = parse_document(path, file.file_type, ocr_provider=ocr_provider)
        # 元数据与正文分开提取：元数据缺失不影响解析，但它是「同一台机器 /
        # 同一个人编写」的关键线索，失败时只记空字典。
        file.doc_metadata = document_metadata.extract_metadata(path, file.file_type)
        # 图片指纹与 DOCX 修订标识属于文件级取证，同样在解析时一次性算好，
        # 避免分析任务里重复读取大文件。Pillow 缺失时指纹为空，不阻断解析。
        file.doc_metadata = {
            **file.doc_metadata,
            **document_forensics.build_metadata_extras(path, file.file_type),
        }
    except (ParseError, FileNotFoundError) as exc:
        _mark_parse_failed(db, file, company, project, str(exc), actor)
        _maybe_auto_start(db, project, auto_start)
        return file
    except Exception as exc:  # 未预期异常同样落到失败状态，便于重试
        _mark_parse_failed(db, file, company, project, f"解析异常: {exc}", actor)
        _maybe_auto_start(db, project, auto_start)
        return file

    # 重新解析时先清掉旧页面，避免同一文件累积多份页记录，
    # 否则会出现「成功页数 > 总页数」这类自相矛盾的统计。
    if file.pages:
        file.pages.clear()
        db.flush()

    success_pages = 0
    ocr_pages = 0
    empty_pages = 0
    failed_pages = 0
    for parsed_page in parsed.pages:
        blocks = []
        for block_index, block in enumerate(parsed_page.blocks):
            blocks.append(
                DocumentBlock(
                    block_index=block_index,
                    block_type=block.block_type,
                    content=block.content,
                    normalized_content=normalize(block.content),
                    start_offset=block.start_offset,
                    end_offset=block.end_offset,
                    bbox={"points": block.bbox} if block.bbox else None,
                    section_path=block.section_path,
                    is_body_text=block.block_type != "heading",
                )
            )
        page = DocumentPage(
            original_file_id=file.id,
            page_index=parsed_page.page_index,
            printed_page_number=parsed_page.printed_page_number,
            extraction_method=parsed_page.extraction_method,
            parse_status=parsed_page.parse_status,
            page_text=parsed_page.page_text,
            page_width=parsed_page.width,
            page_height=parsed_page.height,
            note=parsed_page.note,
            sheet_name=parsed_page.sheet_name,
            blocks=blocks,
        )
        db.add(page)
        if parsed_page.parse_status == PageStatus.SUCCESS.value and parsed_page.page_text.strip():
            success_pages += 1
        elif parsed_page.extraction_method == ExtractionMethod.OCR.value:
            ocr_pages += 1
        elif parsed_page.parse_status == PageStatus.EMPTY.value:
            empty_pages += 1
        else:
            failed_pages += 1

    file.page_count = len(parsed.pages)
    if success_pages == 0:
        file.parse_status = FileParseStatus.FAILED.value
        file.parse_message = "没有成功提取任何页面文本"
    elif empty_pages or failed_pages:
        file.parse_status = FileParseStatus.PARTIAL.value
        file.parse_message = (
            f"成功 {success_pages}/{len(parsed.pages)} 页，"
            f"{empty_pages} 页空白/扫描页，{failed_pages} 页失败"
        )
    else:
        file.parse_status = FileParseStatus.SUCCESS.value
        file.parse_message = f"成功解析 {success_pages}/{len(parsed.pages)} 页"

    # 招标文件重新解析（例如扫描件 OCR 成功）后，正文基准变了，但已有分析任务
    # 固化的是旧版本。标记旧结果过期，前端据此提示「按新基准重新分析」。
    tender_text_changed = False
    if file.kind == FileKind.TENDER.value and had_analysis:
        new_texts = {page.page_index: (page.page_text or "").strip() for page in file.pages}
        tender_text_changed = new_texts != previous_texts or previous_status == FileParseStatus.FAILED.value

    db.flush()
    if company:
        logical_document_service.rebuild_logical_document(db, company)
        project_service.refresh_company_status(db, company)
    if project:
        project_service.refresh_project_status(db, project)
    audit.log_audit(
        db,
        "file.parse",
        "original_file",
        file.id,
        actor,
        {
            "status": file.parse_status,
            "pages": file.page_count,
            "tender_baseline_changed": tender_text_changed,
        },
    )
    db.commit()
    db.refresh(file)
    _maybe_auto_start(db, project, auto_start)
    return file


def _maybe_auto_start(db: Session, project: Project | None, auto_start: bool) -> None:
    """解析全部完成后自动发起两两比对。"""
    if not auto_start or project is None:
        return
    from app.services import analysis_service  # 延迟导入，避免服务间循环依赖

    try:
        analysis_service.auto_start_if_ready(db, project)
    except Exception:  # 自动比对失败不影响解析结果落库
        db.rollback()
        logging.getLogger(__name__).exception("自动发起分析失败，项目 %s", project.id)


def _mark_parse_failed(
    db: Session,
    file: OriginalFile,
    company: Company | None,
    project: Project | None,
    message: str,
    actor: User | None,
) -> None:
    file.parse_status = FileParseStatus.FAILED.value
    file.parse_message = message
    file.page_count = 0
    db.flush()
    if company:
        project_service.refresh_company_status(db, company)
    if project:
        project_service.refresh_project_status(db, project)
    audit.log_audit(db, "file.parse_failed", "original_file", file.id, actor, {"message": message})
    db.commit()
    db.refresh(file)


def mark_parse_failed(db: Session, file_id: str, message: str, actor: User | None = None) -> OriginalFile | None:
    """把文件标记为解析失败（供 Celery 超时熔断与僵尸任务回收复用）。

    与 ``parse_file`` 内部的失败路径一致：同步刷新企业与项目状态并写审计，
    确保 Worker 被强杀后文件不会永久停留在 ``parsing``。
    """
    file = db.get(OriginalFile, file_id)
    if file is None:
        return None
    company = db.get(Company, file.company_id) if file.company_id else None
    project = db.get(Project, file.project_id)
    _mark_parse_failed(db, file, company, project, message, actor)
    return file


def parse_center(db: Session, project_id: str) -> dict:
    files = list(
        db.scalars(
            select(OriginalFile)
            .where(OriginalFile.project_id == project_id)
            .order_by(OriginalFile.uploaded_at.desc())
        )
    )
    active = [f for f in files if f.is_active]
    counts = {status.value: 0 for status in FileParseStatus}
    for file in active:
        counts[file.parse_status] = counts.get(file.parse_status, 0) + 1

    rows = []
    for file in active:
        company = db.get(Company, file.company_id) if file.company_id else None
        pages = sorted(file.pages, key=lambda p: p.page_index)
        rows.append(
            {
                "id": file.id,
                "file_name": file.file_name,
                "file_type": file.file_type,
                "kind": file.kind,
                "company_id": file.company_id,
                "company_name": company.company_name if company else "招标文件",
                "page_count": file.page_count,
                "success_pages": sum(1 for p in pages if p.parse_status == PageStatus.SUCCESS.value),
                "ocr_pages": sum(1 for p in pages if p.extraction_method == ExtractionMethod.OCR.value),
                "empty_pages": sum(1 for p in pages if p.parse_status == PageStatus.EMPTY.value),
                "failed_pages": sum(1 for p in pages if p.parse_status == PageStatus.FAILED.value),
                "parse_status": file.parse_status,
                "parse_message": file.parse_message,
                "uploaded_at": file.uploaded_at,
                "version": file.version,
            }
        )

    last_task = db.scalars(
        select(AnalysisTask)
        .where(AnalysisTask.project_id == project_id)
        .order_by(AnalysisTask.created_at.desc())
        .limit(1)
    ).first()

    # 解析中心也要能看到「招标基准已变化」：用户在这里点“重试解析”，
    # 成功后若不提示重新分析，就会继续查看未排除公共内容的旧结果。
    from app.services import analysis_service  # 延迟导入，避免循环依赖

    stale_tender = (
        analysis_service._tender_baseline_stale(db, last_task) if last_task else None
    )

    return {
        "total": len(active),
        "counts": counts,
        "rows": rows,
        "analysis": {
            "task_id": last_task.id if last_task else None,
            "status": last_task.status if last_task else None,
            "started": last_task is not None,
            "stale_tender_baseline": stale_tender,
        },
    }


def trigger_parse_for_project(db: Session, project_id: str) -> list[str]:
    """将项目中所有待解析/失败的文件排队解析。"""
    files = list(
        db.scalars(
            select(OriginalFile).where(
                OriginalFile.project_id == project_id,
                OriginalFile.is_active.is_(True),
                OriginalFile.parse_status.in_(
                    [
                        FileParseStatus.PENDING.value,
                        FileParseStatus.FAILED.value,
                        FileParseStatus.PARTIAL.value,
                    ]
                ),
            )
        )
    )
    return [f.id for f in files]
