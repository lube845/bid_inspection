"""E4：僵尸 running/parsing 任务回收与 Celery 软超时收尾。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from app.models import AnalysisTask, OriginalFile, Project
from app.models.base import utcnow
from app.models.enums import FileParseStatus, TaskStatus
from app.services import analysis_service, file_service, task_recovery
from app.workers.tasks import parse_file_task, run_analysis_task


def _project(db) -> Project:
    project = Project(project_name="僵尸任务测试项目")
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def _task(db, project: Project, *, status: str = TaskStatus.RUNNING.value) -> AnalysisTask:
    task = AnalysisTask(
        project_id=project.id,
        task_no=1,
        status=status,
        analysis_config={"dimensions": ["text"]},
        company_snapshot={},
        input_snapshot={},
        progress={},
        algorithm_version="test",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _file(db, project: Project, *, status: str = FileParseStatus.PARSING.value) -> OriginalFile:
    file = OriginalFile(
        project_id=project.id,
        company_id=None,
        kind="bid",
        file_name="投标文件.pdf",
        file_type="pdf",
        storage_key=f"{project.id}/stale.pdf",
        file_size=100,
        version=1,
        page_count=0,
        parse_status=status,
        is_active=True,
    )
    db.add(file)
    db.commit()
    db.refresh(file)
    return file


def _age(db, record, seconds: int) -> None:
    record.updated_at = utcnow() - timedelta(seconds=seconds)
    db.commit()
    db.refresh(record)


def test_stale_running_task_and_parsing_file_are_marked_failed(db):
    project = _project(db)
    stale_task = _task(db, project)
    fresh_task = _task(db, project)
    stale_file = _file(db, project)
    fresh_file = _file(db, project)
    _age(db, stale_task, 7200)
    _age(db, stale_file, 7200)

    summary = task_recovery.recover_stale_running_tasks(db, stale_after_seconds=1800)

    assert summary["stale_tasks"] == 1
    assert summary["stale_files"] == 1
    assert stale_task.id in summary["failed_tasks"]
    assert stale_file.id in summary["failed_files"]

    db.refresh(stale_task)
    db.refresh(fresh_task)
    db.refresh(stale_file)
    db.refresh(fresh_file)

    assert stale_task.status == TaskStatus.FAILED.value
    assert "自动回收" in stale_task.error_message
    assert stale_task.finished_at is not None
    assert stale_file.parse_status == FileParseStatus.FAILED.value
    assert "自动回收" in stale_file.parse_message

    # 未超过阈值的记录不受影响
    assert fresh_task.status == TaskStatus.RUNNING.value
    assert fresh_task.error_message is None
    assert fresh_file.parse_status == FileParseStatus.PARSING.value


def test_recover_can_requeue_instead_of_failing(db, monkeypatch):
    project = _project(db)
    stale_task = _task(db, project)
    stale_file = _file(db, project)
    _age(db, stale_task, 7200)
    _age(db, stale_file, 7200)

    enqueued: list[tuple[str, str]] = []
    from app.workers import dispatch

    monkeypatch.setattr(
        dispatch, "enqueue_analysis", lambda task_id: enqueued.append(("analysis", task_id))
    )
    monkeypatch.setattr(
        dispatch, "enqueue_parse", lambda file_id: enqueued.append(("parse", file_id))
    )

    summary = task_recovery.recover_stale_running_tasks(
        db, stale_after_seconds=1800, requeue=True
    )

    db.refresh(stale_task)
    db.refresh(stale_file)
    assert stale_task.status == TaskStatus.QUEUED.value
    assert stale_task.error_message is None
    assert stale_file.parse_status == FileParseStatus.PENDING.value
    assert ("analysis", stale_task.id) in enqueued
    assert ("parse", stale_file.id) in enqueued
    assert summary["requeued_tasks"] == [stale_task.id]
    assert summary["requeued_files"] == [stale_file.id]


def test_parse_task_marks_file_failed_on_soft_timeout(db, monkeypatch):
    project = _project(db)
    file = _file(db, project, status=FileParseStatus.PENDING.value)

    def boom(_db, _file_id):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(file_service, "parse_file", boom)

    # 直接调用任务：软超时分支不应抛出 Retry，也不应把文件留在 parsing/pending
    parse_file_task(str(file.id))

    db.expire_all()
    refreshed = db.get(OriginalFile, file.id)
    assert refreshed.parse_status == FileParseStatus.FAILED.value
    assert "超时" in refreshed.parse_message
    assert "自动终止" in refreshed.parse_message


def test_analysis_task_marks_task_failed_on_soft_timeout(db, monkeypatch):
    project = _project(db)
    task = _task(db, project)

    def boom(_db, _task_id):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(analysis_service, "run_task", boom)

    run_analysis_task(str(task.id))

    db.expire_all()
    refreshed = db.get(AnalysisTask, task.id)
    assert refreshed.status == TaskStatus.FAILED.value
    assert "超时" in refreshed.error_message
    assert refreshed.finished_at is not None


def test_recovery_ignores_non_running_states(db):
    project = _project(db)
    completed = _task(db, project, status=TaskStatus.COMPLETED.value)
    pending = _file(db, project, status=FileParseStatus.PENDING.value)
    _age(db, completed, 7200)
    _age(db, pending, 7200)

    summary = task_recovery.recover_stale_running_tasks(db, stale_after_seconds=1800)

    assert summary["stale_tasks"] == 0
    assert summary["stale_files"] == 0
    db.refresh(completed)
    db.refresh(pending)
    assert completed.status == TaskStatus.COMPLETED.value
    assert pending.parse_status == FileParseStatus.PENDING.value
