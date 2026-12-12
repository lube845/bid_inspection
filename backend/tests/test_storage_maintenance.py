"""O1：存储占用统计与孤儿文件安全清理。"""

from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.security import hash_password
from app.main import app
from app.models import AuditLog, OriginalFile, Project, User
from app.services import storage_maintenance


def _project(db) -> Project:
    project = Project(project_name="存储维护测试项目")
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def _file_record(
    db,
    project: Project,
    key: str,
    *,
    is_active: bool = True,
    parse_status: str = "success",
) -> OriginalFile:
    record = OriginalFile(
        project_id=project.id,
        company_id=None,
        kind="bid",
        file_name=Path(key).name,
        file_type="pdf",
        storage_key=key,
        file_size=1,
        version=1,
        page_count=1,
        parse_status=parse_status,
        is_active=is_active,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def _write(root: Path, key: str, content: bytes, *, old: bool = False) -> Path:
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if old:
        stamp = time.time() - 7200
        os.utime(path, (stamp, stamp))
    return path


def test_storage_stats_counts_referenced_and_orphan_files(db, tmp_path):
    project = _project(db)
    _file_record(db, project, "proj/active.pdf")
    _write(tmp_path, "proj/active.pdf", b"a" * 100)
    _write(tmp_path, "proj/orphan-old.bin", b"b" * 200)
    _write(tmp_path, "proj/orphan-new.bin", b"c" * 10)

    stats = storage_maintenance.storage_stats(db, root=tmp_path)

    assert stats["file_count"] == 3
    assert stats["total_bytes"] == 310
    assert stats["active_file_count"] == 1
    assert stats["referenced_file_count"] == 1
    assert stats["orphan_file_count"] == 2
    assert stats["orphan_bytes"] == 210
    assert stats["total_size"].endswith("B")


def test_cleanup_dry_run_does_not_delete_anything(db, tmp_path):
    project = _project(db)
    _file_record(db, project, "proj/active.pdf")
    active = _write(tmp_path, "proj/active.pdf", b"a" * 100, old=True)
    orphan = _write(tmp_path, "proj/orphan-old.bin", b"b" * 200, old=True)

    result = storage_maintenance.cleanup_orphan_storage(
        db, dry_run=True, min_age_seconds=3600, root=tmp_path
    )

    assert result["dry_run"] is True
    assert result["orphan_files"] == 1
    assert result["eligible_files"] == 1
    assert result["deleted_files"] == 0
    assert result["deleted_bytes"] == 0
    assert "proj/orphan-old.bin" in result["eligible_keys"]
    assert active.exists()
    assert orphan.exists()


def test_cleanup_removes_only_old_orphans(db, tmp_path):
    project = _project(db)
    _file_record(db, project, "proj/active.pdf")
    active = _write(tmp_path, "proj/active.pdf", b"a" * 100, old=True)
    orphan_old = _write(tmp_path, "proj/orphan-old.bin", b"b" * 200, old=True)
    orphan_new = _write(tmp_path, "proj/orphan-new.bin", b"c" * 10)

    result = storage_maintenance.cleanup_orphan_storage(
        db, dry_run=False, min_age_seconds=3600, root=tmp_path
    )

    assert result["orphan_files"] == 2
    assert result["skipped_recent_files"] == 1
    assert result["eligible_files"] == 1
    assert result["deleted_files"] == 1
    assert result["deleted_bytes"] == 200
    # 活跃引用与刚写入的孤儿文件都必须保留
    assert active.exists()
    assert not orphan_old.exists()
    assert orphan_new.exists()


def test_cleanup_keeps_referenced_history_versions(db, tmp_path):
    """已失效（被替换）的历史文件仍被数据库引用，不能当孤儿删掉。"""
    project = _project(db)
    _file_record(db, project, "proj/old-version.pdf", is_active=False, parse_status="superseded")
    historical = _write(tmp_path, "proj/old-version.pdf", b"h" * 50, old=True)

    result = storage_maintenance.cleanup_orphan_storage(
        db, dry_run=False, min_age_seconds=3600, root=tmp_path
    )

    assert result["orphan_files"] == 0
    assert result["deleted_files"] == 0
    assert historical.exists()


def test_storage_endpoints_require_admin(db):
    with TestClient(app) as client:
        db.add(
            User(
                username="ops-user",
                employee_no="ops-user",
                password_hash=hash_password("secret123"),
                display_name="运维用户",
                role="user",
                is_active=True,
            )
        )
        db.add(
            User(
                username="ops-admin",
                employee_no="ops-admin",
                password_hash=hash_password("secret123"),
                display_name="运维管理员",
                role="admin",
                is_active=True,
            )
        )
        db.commit()

        assert client.get("/api/v1/system/storage").status_code == 401

        user_login = client.post(
            "/api/v1/auth/login", json={"username": "ops-user", "password": "secret123"}
        )
        assert user_login.status_code == 200
        user_headers = {"Authorization": f"Bearer {user_login.json()['access_token']}"}
        assert client.get("/api/v1/system/storage", headers=user_headers).status_code == 403
        assert (
            client.post(
                "/api/v1/system/storage/cleanup",
                json={"dry_run": True},
                headers=user_headers,
            ).status_code
            == 403
        )

        admin_login = client.post(
            "/api/v1/auth/login", json={"username": "ops-admin", "password": "secret123"}
        )
        assert admin_login.status_code == 200
        admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

        stats = client.get("/api/v1/system/storage", headers=admin_headers)
        assert stats.status_code == 200
        assert {"file_count", "total_bytes", "orphan_file_count"} <= set(stats.json())

        cleanup = client.post(
            "/api/v1/system/storage/cleanup",
            json={"dry_run": True, "min_age_seconds": 3600},
            headers=admin_headers,
        )
        assert cleanup.status_code == 200
        assert cleanup.json()["dry_run"] is True
        assert cleanup.json()["deleted_files"] == 0

        # 管理员预览也写入审计日志
        db.expire_all()
        assert (
            db.query(AuditLog)
            .filter(AuditLog.action == "system.storage_cleanup")
            .count()
            == 1
        )


def test_recover_endpoint_requires_admin(db):
    with TestClient(app) as client:
        db.add(
            User(
                username="plain-user",
                employee_no="plain-user",
                password_hash=hash_password("secret123"),
                display_name="普通用户",
                role="user",
                is_active=True,
            )
        )
        db.commit()

        login = client.post(
            "/api/v1/auth/login", json={"username": "plain-user", "password": "secret123"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        assert client.post("/api/v1/system/recover-stale-tasks", headers=headers).status_code == 403

        admin_login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
        )
        admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}
        response = client.post(
            "/api/v1/system/recover-stale-tasks",
            json={"stale_after_seconds": 1800},
            headers=admin_headers,
        )
        assert response.status_code == 200
        assert response.json()["stale_tasks"] == 0
        assert response.json()["stale_files"] == 0
