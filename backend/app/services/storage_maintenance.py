"""本地存储占用统计与孤儿文件清理。

上传文件按 ``<project_id>/<random>.<ext>`` 落在本地存储根目录，数据库通过
``original_file.storage_key`` 引用。删除 / 替换文件时只做逻辑失效（保留历史
证据），因此物理文件可能一直残留；另外进程崩溃、上传中断也会留下无数据库
记录的孤儿文件。

安全边界：
- 只要 ``original_file`` 里还有任意一行引用该 ``storage_key``（包括已失效的
  历史版本），就绝不删除——历史证据可能仍需要下载原文。
- 只清理修改时间超过 ``min_age_seconds`` 的文件，避免把「正在上传、尚未写库」
  的临时文件当成孤儿。
- 默认 ``dry_run=True``，只统计和预览，不落删除动作。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import OriginalFile

_PREVIEW_LIMIT = 200


def _storage_root(root: str | Path | None = None) -> Path:
    return Path(root or settings.storage_root).resolve()


def format_bytes(num_bytes: int) -> str:
    """人类可读的体积（用于接口直接展示）。"""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _iter_files(root: Path):
    """遍历存储根目录下的普通文件（跳过符号链接，避免误删链接目标）。"""
    if not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            yield path


def _relative_key(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _referenced_keys(db: Session) -> set[str]:
    return {key for key in db.scalars(select(OriginalFile.storage_key)) if key}


def storage_stats(db: Session, *, root: str | Path | None = None) -> dict:
    """统计存储占用、数据库引用与孤儿文件。"""
    base = _storage_root(root)
    keys = _referenced_keys(db)
    active_file_count = (
        db.scalar(
            select(func.count())
            .select_from(OriginalFile)
            .where(OriginalFile.is_active.is_(True))
        )
        or 0
    )

    file_count = 0
    total_bytes = 0
    referenced_file_count = 0
    orphan_file_count = 0
    orphan_bytes = 0

    for path in _iter_files(base):
        file_count += 1
        try:
            size = path.stat().st_size
        except OSError:
            continue
        total_bytes += size
        if _relative_key(base, path) in keys:
            referenced_file_count += 1
        else:
            orphan_file_count += 1
            orphan_bytes += size

    return {
        "storage_root": str(base),
        "file_count": file_count,
        "total_bytes": total_bytes,
        "total_size": format_bytes(total_bytes),
        # 数据库里仍有效（is_active）的文件记录数
        "active_file_count": active_file_count,
        # 物理文件中被任意数据库记录引用的数量
        "referenced_file_count": referenced_file_count,
        "orphan_file_count": orphan_file_count,
        "orphan_bytes": orphan_bytes,
        "orphan_size": format_bytes(orphan_bytes),
    }


def _prune_empty_dirs(directory: Path, base: Path) -> None:
    """删除清理后留下的空目录，不越过存储根目录。"""
    current = directory
    while current != base and base in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def cleanup_orphan_storage(
    db: Session,
    dry_run: bool = True,
    min_age_seconds: int = 3600,
    *,
    root: str | Path | None = None,
) -> dict:
    """清理无数据库引用且足够旧的物理文件。

    Args:
        db: 数据库会话。
        dry_run: True 只预览，不实际删除（默认，安全优先）。
        min_age_seconds: 文件修改时间距今至少该秒数才允许删除。
        root: 存储根目录（默认 ``settings.storage_root``，测试可注入）。

    Returns:
        统计与预览明细；``deleted_files`` / ``deleted_bytes`` 在 dry-run 时为 0。
    """
    base = _storage_root(root)
    keys = _referenced_keys(db)
    min_age = max(0, int(min_age_seconds))
    now = time.time()

    scanned_files = 0
    referenced_files = 0
    orphan_files = 0
    skipped_recent_files = 0
    eligible_files = 0
    deleted_files = 0
    deleted_bytes = 0
    eligible_keys: list[str] = []

    for path in _iter_files(base):
        scanned_files += 1
        key = _relative_key(base, path)
        if key in keys:
            # 只要数据库仍有引用（含历史失效版本），一律跳过
            referenced_files += 1
            continue
        orphan_files += 1
        try:
            stat = path.stat()
        except OSError:
            continue
        if now - stat.st_mtime < min_age:
            skipped_recent_files += 1
            continue

        eligible_files += 1
        if len(eligible_keys) < _PREVIEW_LIMIT:
            eligible_keys.append(key)
        if dry_run:
            continue
        try:
            path.unlink()
        except OSError:
            # 单个文件失败不影响其余清理；保留在下一轮再处理
            continue
        deleted_files += 1
        deleted_bytes += stat.st_size
        _prune_empty_dirs(path.parent, base)

    return {
        "storage_root": str(base),
        "dry_run": dry_run,
        "min_age_seconds": min_age,
        "scanned_files": scanned_files,
        "referenced_files": referenced_files,
        "orphan_files": orphan_files,
        "skipped_recent_files": skipped_recent_files,
        "eligible_files": eligible_files,
        "eligible_keys": eligible_keys,
        "deleted_files": deleted_files,
        "deleted_bytes": deleted_bytes,
        "deleted_size": format_bytes(deleted_bytes),
    }
