"""僵尸任务回收。

Worker 被 OOM / 容器重启 / 强制结束后，``analysis_task.status`` 可能永久停留
在 ``running``，``original_file.parse_status`` 可能永久停留在 ``parsing``，
前端会一直显示「分析中 / 解析中」。本模块在 API 启动时以及管理员手动触发时
扫描「超过阈值仍无更新」的记录并收尾：

- 生产安全默认（``AUTO_REQUEUE_STALE_TASKS=false``）：标记失败并写明原因，
  由用户确认后重试，避免自动重跑带来不可控的放大效应。
- ``AUTO_REQUEUE_STALE_TASKS=true``：重置为排队/待解析并重新入队（开发便利）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import AnalysisTask, ComparisonPair, OriginalFile, Project
from app.models.base import utcnow
from app.models.enums import FileParseStatus, PairStatus, TaskStatus
from app.services import project_service

logger = logging.getLogger(__name__)

STALE_ANALYSIS_MESSAGE = "执行超时或 Worker 异常重启，已自动回收，请重试"
STALE_PARSE_MESSAGE = "解析超时或 Worker 异常重启，已自动回收，请重试"


def _as_utc(value: datetime) -> datetime:
    """SQLite 读回的时间可能丢失时区信息；统一按 UTC 处理。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def recover_stale_running_tasks(
    db: Session,
    stale_after_seconds: int | None = None,
    *,
    requeue: bool | None = None,
    now: datetime | None = None,
) -> dict:
    """回收停留过久的 running 分析任务与 parsing 文件。

    Args:
        db: 数据库会话。
        stale_after_seconds: 无更新阈值（秒）；默认取 ``STALE_RUNNING_TASK_SECONDS``。
        requeue: 是否重新入队；默认取 ``AUTO_REQUEUE_STALE_TASKS``。
        now: 当前时间（测试可注入），默认 UTC now。

    Returns:
        含回收数量与明细 id 的字典，可直接写入审计日志。
    """
    threshold = (
        settings.stale_running_task_seconds
        if stale_after_seconds is None
        else max(0, int(stale_after_seconds))
    )
    requeue = settings.auto_requeue_stale_tasks if requeue is None else bool(requeue)
    reference = _as_utc(now) if now is not None else utcnow()
    cutoff = reference - timedelta(seconds=threshold)

    stale_tasks = list(
        db.scalars(
            select(AnalysisTask)
            .where(
                AnalysisTask.status == TaskStatus.RUNNING.value,
                AnalysisTask.updated_at < cutoff,
            )
            .order_by(AnalysisTask.updated_at)
        )
    )
    stale_files = list(
        db.scalars(
            select(OriginalFile)
            .where(
                OriginalFile.parse_status == FileParseStatus.PARSING.value,
                OriginalFile.updated_at < cutoff,
            )
            .order_by(OriginalFile.updated_at)
        )
    )

    failed_tasks: list[str] = []
    requeued_tasks: list[str] = []
    failed_files: list[str] = []
    requeued_files: list[str] = []
    affected_projects: set[str] = set()

    for task in stale_tasks:
        affected_projects.add(task.project_id)
        if requeue:
            task.status = TaskStatus.QUEUED.value
            task.error_message = None
            task.started_at = None
            task.finished_at = None
            task.progress = {}
            requeued_tasks.append(task.id)
            continue
        task.status = TaskStatus.FAILED.value
        task.error_message = STALE_ANALYSIS_MESSAGE
        task.finished_at = reference
        for pair in db.scalars(
            select(ComparisonPair).where(
                ComparisonPair.analysis_task_id == task.id,
                ComparisonPair.status == PairStatus.RUNNING.value,
            )
        ):
            pair.status = PairStatus.FAILED.value
            pair.error_message = STALE_ANALYSIS_MESSAGE
        failed_tasks.append(task.id)

    for file in stale_files:
        affected_projects.add(file.project_id)
        if requeue:
            file.parse_status = FileParseStatus.PENDING.value
            file.parse_message = None
            requeued_files.append(file.id)
            continue
        file.parse_status = FileParseStatus.FAILED.value
        file.parse_message = STALE_PARSE_MESSAGE
        failed_files.append(file.id)

    db.flush()
    for project_id in affected_projects:
        project = db.get(Project, project_id)
        if project is not None:
            project_service.refresh_project_status(db, project)
    db.commit()

    # 入队必须放在提交之后：即使投递失败，任务也已经处于可重试的排队状态。
    if requeue and (requeued_tasks or requeued_files):
        from app.workers import dispatch

        for task_id in requeued_tasks:
            try:
                dispatch.enqueue_analysis(task_id)
            except Exception:
                logger.exception("重新入队僵尸分析任务失败: %s", task_id)
        for file_id in requeued_files:
            try:
                dispatch.enqueue_parse(file_id)
            except Exception:
                logger.exception("重新入队僵尸解析任务失败: %s", file_id)

    summary = {
        "stale_after_seconds": threshold,
        "requeue": requeue,
        "stale_tasks": len(stale_tasks),
        "stale_files": len(stale_files),
        "failed_tasks": failed_tasks,
        "failed_files": failed_files,
        "requeued_tasks": requeued_tasks,
        "requeued_files": requeued_files,
        "affected_projects": sorted(affected_projects),
    }
    if stale_tasks or stale_files:
        logger.warning(
            "回收僵尸任务：tasks=%s files=%s requeue=%s",
            len(stale_tasks),
            len(stale_files),
            requeue,
        )
    return summary
