"""本地 -> 对象存储冷数据迁移核心逻辑（mock storage，不访问外网）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from app.models import OriginalFile, Project
from app.models.enums import ProjectStatus
from app.services.storage_migration import migrate_storage


class FakeStorage:
    """最小目标存储实现：记录上传内容，模拟 S3 的覆盖/存在语义。"""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.uploaded: list[str] = []

    def exists(self, key: str) -> bool:
        return key in self.objects

    def save_from_path(self, temp_path: str, key: str) -> str:
        self.objects[key] = Path(temp_path).read_bytes()
        self.uploaded.append(key)
        Path(temp_path).unlink(missing_ok=True)
        return key


def _project(db, name: str, status: str = ProjectStatus.READY.value) -> Project:
    project = Project(project_name=name, status=status)
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def _file(
    db,
    project: Project,
    key: str,
    *,
    file_hash: str | None = None,
) -> OriginalFile:
    record = OriginalFile(
        project_id=project.id,
        file_name=Path(key).name,
        file_type="pdf",
        storage_key=key,
        file_size=0,
        file_hash=file_hash if file_hash is not None else "",
    )
    db.add(record)
    db.commit()
    return record


def _write(root: Path, key: str, content: bytes) -> Path:
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_dry_run_previews_without_uploading(db, tmp_path):
    root = tmp_path / "storage"
    content = b"bid-document"
    _write(root, "p1/a.pdf", content)
    project = _project(db, "项目一")
    _file(db, project, "p1/a.pdf", file_hash=hashlib.sha256(content).hexdigest())

    storage = FakeStorage()
    summary = migrate_storage(db, storage, root=root, dry_run=True)

    assert summary["unique_files"] == 1
    assert summary["verified"] == 1
    assert summary["planned"] == 1
    assert summary["uploaded"] == 0
    assert storage.objects == {}
    assert summary["details"][0]["action"] == "would_upload"
    # dry-run 绝不动本地文件
    assert (root / "p1/a.pdf").read_bytes() == content


def test_execute_uploads_and_keeps_local_source(db, tmp_path):
    root = tmp_path / "storage"
    content = b"bid-document"
    source = _write(root, "p1/a.pdf", content)
    project = _project(db, "项目一")
    _file(db, project, "p1/a.pdf", file_hash=hashlib.sha256(content).hexdigest())

    storage = FakeStorage()
    summary = migrate_storage(db, storage, root=root, dry_run=False)

    assert summary["uploaded"] == 1
    assert summary["bytes_uploaded"] == len(content)
    assert storage.objects["p1/a.pdf"] == content
    # 迁移是复制语义：本地冷数据保留
    assert source.read_bytes() == content


def test_existing_remote_object_is_skipped(db, tmp_path):
    root = tmp_path / "storage"
    content = b"new-content"
    _write(root, "p1/a.pdf", content)
    project = _project(db, "项目一")
    _file(db, project, "p1/a.pdf", file_hash=hashlib.sha256(content).hexdigest())

    storage = FakeStorage()
    storage.objects["p1/a.pdf"] = b"already-there"
    summary = migrate_storage(db, storage, root=root, dry_run=False)

    assert summary["skipped_existing"] == 1
    assert summary["uploaded"] == 0
    assert storage.objects["p1/a.pdf"] == b"already-there"


def test_hash_mismatch_and_missing_file_are_not_uploaded(db, tmp_path):
    root = tmp_path / "storage"
    content = b"tampered"
    _write(root, "p1/a.pdf", content)
    project = _project(db, "项目一")
    _file(db, project, "p1/a.pdf", file_hash="0" * 64)
    _file(db, project, "p1/missing.pdf", file_hash="1" * 64)

    storage = FakeStorage()
    summary = migrate_storage(db, storage, root=root, dry_run=False)

    assert summary["hash_mismatch"] == 1
    assert summary["missing_local"] == 1
    assert summary["uploaded"] == 0
    assert storage.objects == {}


def test_missing_hash_is_uploaded_but_marked_unverified(db, tmp_path):
    root = tmp_path / "storage"
    content = b"legacy"
    _write(root, "p1/legacy.pdf", content)
    project = _project(db, "项目一")
    _file(db, project, "p1/legacy.pdf", file_hash="")

    storage = FakeStorage()
    summary = migrate_storage(db, storage, root=root, dry_run=False)

    assert summary["unverified_hash"] == 1
    assert summary["uploaded"] == 1
    assert storage.objects["p1/legacy.pdf"] == content


def test_project_and_archived_only_filters(db, tmp_path):
    root = tmp_path / "storage"
    archived_content = b"archived"
    ready_content = b"ready"
    _write(root, "arch/a.pdf", archived_content)
    _write(root, "ready/b.pdf", ready_content)
    archived = _project(db, "已归档", ProjectStatus.ARCHIVED.value)
    ready = _project(db, "进行中", ProjectStatus.READY.value)
    _file(db, archived, "arch/a.pdf", file_hash=hashlib.sha256(archived_content).hexdigest())
    _file(db, ready, "ready/b.pdf", file_hash=hashlib.sha256(ready_content).hexdigest())

    archived_summary = migrate_storage(
        db, FakeStorage(), root=root, archived_only=True, dry_run=True
    )
    assert archived_summary["unique_files"] == 1
    assert archived_summary["details"][0]["storage_key"] == "arch/a.pdf"

    project_summary = migrate_storage(
        db, FakeStorage(), root=root, project_id=ready.id, dry_run=True
    )
    assert project_summary["unique_files"] == 1
    assert project_summary["details"][0]["storage_key"] == "ready/b.pdf"
