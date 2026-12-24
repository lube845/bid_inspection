from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_company, get_current_user, get_file_access_user, get_project
from app.core.security import create_scoped_ticket
from app.api.serializers import file_payload, page_payload
from app.core.config import settings
from app.db.session import get_db
from app.models import Company, DocumentPage, OriginalFile, User
from app.models.enums import FileKind, FileParseStatus
from app.services import access_service, audit, bulk_import_service, file_service, rule_service
from app.storage import get_storage
from app.workers import dispatch

router = APIRouter(tags=["files"])

_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
}


def _get_file(db: Session, file_id: str, user: User, role: str = access_service.VIEW) -> OriginalFile:
    file = db.get(OriginalFile, file_id)
    if not file:
        raise HTTPException(404, "文件不存在")
    # 文件必然属于某个项目：可见性由项目权限决定
    get_project(db, file.project_id, user, role)
    return file


@router.get("/upload-config")
def upload_config(db: Session = Depends(get_db)) -> dict:
    """前端据此显示上限文案、按批次拆分上传，避免两边各写一份常量。"""
    limits = rule_service.active_limits_config(db)
    return {
        "max_file_mb": settings.max_upload_size_mb,
        "max_archive_mb": settings.max_archive_mb,
        # max_archive_unpacked_mb 为兼容旧前端保留的字段名，语义等同累计解压上限
        "max_archive_unpacked_mb": settings.max_archive_uncompressed_mb,
        "max_archive_uncompressed_mb": settings.max_archive_uncompressed_mb,
        "max_archive_compression_ratio": settings.max_archive_compression_ratio,
        "max_archive_entries": settings.max_archive_entries,
        "max_batch_mb": settings.effective_max_batch_mb,
        "max_documents_per_target": limits["max_documents_per_target"],
        "allowed_extensions": sorted(settings.allowed_extensions),
        "archive_extensions": sorted(settings.archive_extension_set),
    }


def _upload_rejection(rejected: list[dict]) -> JSONResponse:
    detail = "；".join(f"{item['file_name']}：{item['reason']}" for item in rejected)
    return JSONResponse(
        status_code=400,
        content={
            "detail": f"有 {len(rejected)} 份文件未通过校验，本次上传未保存任何文件。{detail}",
            "rejected": rejected,
        },
    )


async def _finish_upload(db: Session, result: dict, company: Company | None, kind: str) -> dict:
    for record in result["items"]:
        dispatch.enqueue_parse(record.id)
    items = [
        file_payload(record, company if kind == FileKind.BID.value else None)
        for record in result["items"]
    ]
    label = "招标文件" if kind == FileKind.TENDER.value else "企业文件"
    skipped = result.get("rejected") or []
    return {
        "items": items,
        "rejected": skipped,
        # 兼容需求里的 skipped 命名：压缩包内不合规、被跳过的条目
        "skipped": skipped,
        "archives": result.get("archives") or [],
        "message": f"已上传 {len(items)} 份{label}",
    }


def _discard_staged_archive(result) -> None:
    for item in result.documents:
        item.temp_path.unlink(missing_ok=True)


@router.post("/projects/{project_id}/bulk-import/preview")
async def bulk_import_preview(
    project_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """预览压缩包内的一级分组候选企业；不写库、不保留临时文件。"""
    project = get_project(db, project_id, user, access_service.MANAGE)
    try:
        result = await bulk_import_service.stage_archive_upload(file)
    except bulk_import_service.BulkImportError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        return bulk_import_service.preview(db, project, result)
    finally:
        _discard_staged_archive(result)


@router.post("/projects/{project_id}/bulk-import")
async def bulk_import(
    project_id: str,
    file: UploadFile = File(...),
    mapping: str | None = Form(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """按压缩包分组自动建企/复用企业，逐份入库并排队解析。"""
    project = get_project(db, project_id, user, access_service.MANAGE)
    try:
        result = await bulk_import_service.stage_archive_upload(file)
    except bulk_import_service.BulkImportError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        payload = bulk_import_service.import_archive(
            db, project, result, mapping_raw=mapping, actor=user
        )
    except bulk_import_service.BulkImportError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        _discard_staged_archive(result)
    for file_id in payload["file_ids"]:
        dispatch.enqueue_parse(file_id)
    payload["message"] = (
        f"已创建 {payload['created_companies']} 家企业、"
        f"入库 {payload['imported_files']} 份文件"
    )
    return payload


@router.post("/projects/{project_id}/tender-files", status_code=201)
async def upload_tender_files(
    project_id: str,
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    project = get_project(db, project_id, user, access_service.MANAGE)
    try:
        result = await file_service.upload_files(
            db, project, None, FileKind.TENDER.value, files, actor=user
        )
    except file_service.FileBatchError as exc:
        return _upload_rejection(exc.rejected)
    return await _finish_upload(db, result, None, FileKind.TENDER.value)


@router.post("/companies/{company_id}/files", status_code=201)
async def upload_company_files(
    company_id: str,
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    company = get_company(db, company_id, user, access_service.MANAGE)
    project = get_project(db, company.project_id, user, access_service.MANAGE)
    try:
        result = await file_service.upload_files(
            db, project, company, FileKind.BID.value, files, actor=user
        )
    except file_service.FileBatchError as exc:
        return _upload_rejection(exc.rejected)
    return await _finish_upload(db, result, company, FileKind.BID.value)


@router.get("/projects/{project_id}/files")
def list_files(
    project_id: str,
    kind: str | None = None,
    company_id: str | None = None,
    include_inactive: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user)
    query = select(OriginalFile).where(OriginalFile.project_id == project.id)
    if kind:
        query = query.where(OriginalFile.kind == kind)
    if company_id:
        query = query.where(OriginalFile.company_id == company_id)
    if not include_inactive:
        query = query.where(OriginalFile.is_active.is_(True))
    files = list(db.scalars(query.order_by(OriginalFile.uploaded_at.desc())))
    companies = {
        c.id: c
        for c in db.scalars(select(Company).where(Company.project_id == project.id))
    }
    return {
        "items": [
            file_payload(f, companies.get(f.company_id) if f.company_id else None)
            for f in files
        ],
        "total": len(files),
    }


@router.get("/files/{file_id}")
def get_file(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    file = _get_file(db, file_id, user)
    company = db.get(Company, file.company_id) if file.company_id else None
    payload = file_payload(file, company)
    payload["pages"] = [
        {
            "page_index": page.page_index,
            "parse_status": page.parse_status,
            "extraction_method": page.extraction_method,
            "printed_page_number": page.printed_page_number,
            "note": page.note,
            "sheet_name": page.sheet_name,
            "char_count": len(page.page_text or ""),
        }
        for page in sorted(file.pages, key=lambda p: p.page_index)
    ]
    return payload


@router.delete("/files/{file_id}")
def delete_file(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    file = _get_file(db, file_id, user, access_service.MANAGE)
    if not file.is_active:
        raise HTTPException(400, "文件已失效")
    file_service.delete_file(db, file, user)
    return {"message": "文件已删除"}


@router.post("/files/{file_id}/replace")
async def replace_file(
    file_id: str,
    upload: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    file = _get_file(db, file_id, user, access_service.MANAGE)
    if not file.is_active:
        raise HTTPException(400, "只能替换当前有效文件")
    new_file = await file_service.replace_file(db, file, upload, user)
    dispatch.enqueue_parse(new_file.id)
    db.refresh(new_file)
    company = db.get(Company, new_file.company_id) if new_file.company_id else None
    return file_payload(new_file, company)


@router.post("/files/{file_id}/parse")
def parse_file(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    file = _get_file(db, file_id, user, access_service.MANAGE)
    if not file.is_active:
        raise HTTPException(400, "文件已失效，不能解析")
    if file.parse_status == FileParseStatus.PARSING.value:
        return {"message": "文件正在解析中", "parse_status": file.parse_status}
    dispatch.enqueue_parse(file.id)
    db.refresh(file)
    return {
        "message": "已提交解析任务" if not settings.sync_tasks else "解析完成",
        "parse_status": file.parse_status,
        "parse_message": file.parse_message,
    }


@router.post("/projects/{project_id}/parse")
def parse_project_files(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user, access_service.MANAGE)
    file_ids = file_service.trigger_parse_for_project(db, project.id)
    for file_id in file_ids:
        dispatch.enqueue_parse(file_id)
    return {"message": f"已提交 {len(file_ids)} 个文件的解析任务", "file_ids": file_ids}


@router.get("/projects/{project_id}/parse-center")
def parse_center(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    project = get_project(db, project_id, user)
    return file_service.parse_center(db, project.id)


@router.get("/files/{file_id}/pages")
def list_pages(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    file = _get_file(db, file_id, user)
    return {
        "items": [
            {
                "page_index": page.page_index,
                "printed_page_number": page.printed_page_number,
                "parse_status": page.parse_status,
                "extraction_method": page.extraction_method,
                "note": page.note,
                "sheet_name": page.sheet_name,
                "char_count": len(page.page_text or ""),
                "block_count": len(page.blocks),
            }
            for page in sorted(file.pages, key=lambda p: p.page_index)
        ],
        "total": len(file.pages),
    }


@router.get("/files/{file_id}/pages/{page_index}")
def get_page(
    file_id: str,
    page_index: int,
    block_offset: int = Query(default=0, ge=0),
    block_limit: int = Query(default=2000, ge=1, le=5000),
    page_text_limit: int = Query(default=200_000, ge=1000, le=2_000_000),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """页面详情（文本块分页）。

    50MB 纯文本可能被解析成单页内上万个文本块，一次返回整页会让请求长时间
    不返回（QA 报告第 2 条：超过 240 秒未完成）。这里默认只返回前 2000 个块，
    前端按 ``has_more_blocks`` / ``block_total`` 继续加载，并提供降级提示。
    ``page_text`` 也做截断，但保留完整字符数与是否截断的标记。
    """
    file = _get_file(db, file_id, user)
    page = db.scalars(
        select(DocumentPage).where(
            DocumentPage.original_file_id == file.id,
            DocumentPage.page_index == page_index,
        )
    ).first()
    if not page:
        raise HTTPException(404, "页面不存在")
    payload = page_payload(page, block_offset=block_offset, block_limit=block_limit)
    full_text = payload.get("page_text") or ""
    if len(full_text) > page_text_limit:
        payload["page_text"] = full_text[:page_text_limit]
        payload["page_text_truncated"] = True
        payload["page_text_total"] = len(full_text)
    else:
        payload["page_text_truncated"] = False
        payload["page_text_total"] = len(full_text)
    return {
        "file_id": file.id,
        "file_name": file.file_name,
        "file_type": file.file_type,
        "page": payload,
    }


@router.get("/files/{file_id}/original")
def file_original(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """返回原始文件的访问地址（按需打开完整原文时使用）。

    只返回地址与定位信息，不在比对结果页初始化时加载文件内容。
    """
    file = _get_file(db, file_id, user)
    pages = sorted(file.pages, key=lambda p: p.page_index)
    return {
        "file_id": file.id,
        "file_name": file.file_name,
        "file_type": file.file_type,
        "file_version": file.version,
        "page_count": file.page_count,
        "size": file.file_size,
        # 原文地址本身不接受长期登录 JWT；调用方先请求 ticket 再拼接到该地址
        "url": f"/files/{file.id}/content",
        "ticket_endpoint": f"/files/{file.id}/ticket",
        "pages": [
            {
                "page_index": page.page_index,
                "printed_page_number": page.printed_page_number,
                "sheet_name": page.sheet_name,
                "parse_status": page.parse_status,
            }
            for page in pages
        ],
    }


@router.post("/files/{file_id}/ticket")
def file_ticket(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """签发限定到该文件的短期访问票据，供 <a>/<iframe> 直接打开原文。"""
    _get_file(db, file_id, user)
    ttl = settings.scoped_ticket_expire_seconds
    return {
        "ticket": create_scoped_ticket(
            user.id, "file", file_id, ttl, token_version=user.token_version or 0
        ),
        "expires_in": ttl,
    }


@router.get("/files/{file_id}/content")
def file_content(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_file_access_user),
) -> FileResponse:
    file = _get_file(db, file_id, user)
    try:
        path = get_storage().local_path(file.storage_key)
    except FileNotFoundError:
        raise HTTPException(404, "原始文件已丢失")
    return FileResponse(
        path,
        media_type=_MEDIA_TYPES.get(file.file_type, "application/octet-stream"),
        headers={"Content-Disposition": "inline"},
    )


@router.get("/files/{file_id}/preview")
def preview_file(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_file_access_user),
) -> FileResponse:
    """同源 iframe 用的 PDF 预览；非 PDF 明确拒绝并提示下载原文。"""
    file = _get_file(db, file_id, user)
    if file.file_type != "pdf":
        raise HTTPException(400, "仅 PDF 文件支持原件在线预览，请下载原文查看")
    try:
        path = get_storage().local_path(file.storage_key)
    except FileNotFoundError:
        raise HTTPException(404, "原始文件已丢失")
    return FileResponse(
        path,
        media_type="application/pdf",
        headers={"Content-Disposition": "inline"},
    )


@router.get("/files/{file_id}/download")
def download_file(
    file_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_file_access_user),
) -> FileResponse:
    file = _get_file(db, file_id, user)
    try:
        path = get_storage().local_path(file.storage_key)
    except FileNotFoundError:
        raise HTTPException(404, "原始文件已丢失")
    audit.log_audit(
        db,
        "file.download",
        "original_file",
        file.id,
        user,
        {"file_name": file.file_name},
        entity_name=file.file_name,
    )
    db.commit()
    return FileResponse(
        path,
        media_type=_MEDIA_TYPES.get(file.file_type, "application/octet-stream"),
        filename=file.file_name,
    )
