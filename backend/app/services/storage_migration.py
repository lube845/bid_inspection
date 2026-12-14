"""本地存储 -> S3 兼容对象存储（MinIO / 腾讯云 COS 等）冷数据迁移。

迁移只读取本地 ``storage_root`` 中数据库 ``original_file.storage_key`` 引用的
文件，计算 SHA-256 与数据库 ``file_hash`` 比对后再上传，且**保留本地原文件**
（上传用的是临时副本，``S3Storage.save_from_path`` 只会删除这份副本）。

安全边界：
- 哈希不一致、本地文件缺失、上传异常都记录到汇总里并跳过，绝不覆盖远端已有对象；
- 远端已存在同名对象时直接跳过（可重复执行，天然幂等）；
- 默认 ``dry_run=True``，只做校验与预览。
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OriginalFile, Project
from app.models.enums import ProjectStatus
from app.storage.base import StorageBackend

_PREVIEW_LIMIT = 200
_CHUNK_SIZE = 1024 * 1024


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_local_file(root: Path, key: str) -> Path:
    """把 storage_key 解析到存储根目录内，拒绝逃逸路径。"""
    path = (root / key).resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"非法存储路径：{key}")
    return path


def _candidate_files(
    db: Session,
    *,
    project_id: str | None,
    archived_only: bool,
) -> list[OriginalFile]:
    stmt = select(OriginalFile)
    if archived_only:
        stmt = stmt.join(Project, OriginalFile.project_id == Project.id).where(
            Project.status == ProjectStatus.ARCHIVED.value
        )
    if project_id:
        stmt = stmt.where(OriginalFile.project_id == project_id)
    return list(db.scalars(stmt.order_by(OriginalFile.uploaded_at, OriginalFile.id)))


def migrate_storage(
    db: Session,
    storage: StorageBackend,
    *,
    root: str | Path,
    project_id: str | None = None,
    archived_only: bool = False,
    dry_run: bool = True,
) -> dict:
    """把数据库引用的本地文件迁移到 ``storage``。

    Args:
        db: 数据库会话。
        storage: 目标存储后端（通常是 ``S3Storage``；测试可注入 mock）。
        root: 本地存储根目录（``settings.storage_root``）。
        project_id: 只迁移指定项目。
        archived_only: 只迁移已归档项目。
        dry_run: True 只校验与预览，不执行上传（默认）。

    Returns:
        汇总统计与预览明细。
    """
    base = Path(root).resolve()
    records = _candidate_files(db, project_id=project_id, archived_only=archived_only)

    # 同一 storage_key 可能被多条历史记录引用；只处理一次。
    entries: dict[str, OriginalFile] = {}
    for record in records:
        key = (record.storage_key or "").strip()
        if not key:
            continue
        existing = entries.get(key)
        if existing is None or (not existing.file_hash and record.file_hash):
            entries[key] = record

    summary = {
        "dry_run": dry_run,
        "source_root": str(base),
        "project_id": project_id,
        "archived_only": archived_only,
        "scanned_records": len(records),
        "unique_files": len(entries),
        "verified": 0,
        "unverified_hash": 0,
        "hash_mismatch": 0,
        "missing_local": 0,
        "skipped_existing": 0,
        "planned": 0,
        "uploaded": 0,
        "failed": 0,
        "bytes_total": 0,
        "bytes_uploaded": 0,
        "details": [],
        "errors": [],
    }

    def detail(key: str, action: str, **extra) -> None:
        if len(summary["details"]) < _PREVIEW_LIMIT:
            summary["details"].append({"storage_key": key, "action": action, **extra})

    for key, record in entries.items():
        try:
            source = _resolve_local_file(base, key)
        except ValueError as exc:
            summary["failed"] += 1
            summary["errors"].append({"storage_key": key, "error": str(exc)})
            detail(key, "failed", error=str(exc))
            continue

        if not source.is_file():
            summary["missing_local"] += 1
            detail(key, "missing_local")
            continue

        size = source.stat().st_size
        summary["bytes_total"] += size

        try:
            actual_hash = _sha256(source)
        except OSError as exc:
            summary["failed"] += 1
            summary["errors"].append({"storage_key": key, "error": f"读取失败：{exc}"})
            detail(key, "failed", error=f"读取失败：{exc}")
            continue

        expected_hash = (record.file_hash or "").strip().lower()
        if expected_hash:
            if actual_hash != expected_hash:
                summary["hash_mismatch"] += 1
                summary["errors"].append(
                    {
                        "storage_key": key,
                        "error": f"SHA-256 不一致（期望 {expected_hash}，实际 {actual_hash}）",
                    }
                )
                detail(key, "hash_mismatch")
                continue
            summary["verified"] += 1
        else:
            # 历史数据没有 file_hash：无法比对，但仍按原样迁移并单独计数。
            summary["unverified_hash"] += 1

        try:
            if storage.exists(key):
                summary["skipped_existing"] += 1
                detail(key, "skip_existing")
                continue
        except Exception as exc:  # 远端探测失败不能当成"不存在"继续覆盖
            summary["failed"] += 1
            summary["errors"].append(
                {"storage_key": key, "error": f"远端状态检查失败：{exc}"}
            )
            detail(key, "failed", error=str(exc))
            continue

        summary["planned"] += 1
        if dry_run:
            detail(key, "would_upload", size=size, project_id=record.project_id)
            continue

        try:
            # S3Storage.save_from_path 是 move 语义，先复制到临时目录，
            # 避免迁移把本地冷数据删掉。
            with tempfile.TemporaryDirectory(prefix="bid-storage-migrate-") as tmp_dir:
                temp_path = Path(tmp_dir) / (source.name or "upload.bin")
                shutil.copy2(source, temp_path)
                storage.save_from_path(str(temp_path), key)
            if not storage.exists(key):
                raise RuntimeError("上传后远端对象校验失败")
        except Exception as exc:
            summary["failed"] += 1
            summary["errors"].append({"storage_key": key, "error": f"上传失败：{exc}"})
            detail(key, "failed", error=str(exc))
            continue

        summary["uploaded"] += 1
        summary["bytes_uploaded"] += size
        detail(key, "uploaded", size=size, project_id=record.project_id)

    return summary
