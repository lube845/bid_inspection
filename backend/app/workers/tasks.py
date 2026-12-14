import logging

from celery.exceptions import SoftTimeLimitExceeded

from app.core.config import settings
from app.db.session import SessionLocal
from app.services import analysis_service, file_service
from app.workers.celery_app import ANALYSIS_QUEUE, PARSE_QUEUE, celery_app

logger = logging.getLogger(__name__)


def _parse_timeout_message() -> str:
    return (
        f"解析超时（超过 {settings.celery_parse_soft_time_limit} 秒），"
        "已自动终止，请重试或拆分文件"
    )


def _analysis_timeout_message() -> str:
    return (
        f"分析执行超时（超过 {settings.celery_analysis_soft_time_limit} 秒），"
        "已自动终止，请重试或缩小分析范围"
    )


@celery_app.task(
    name="app.workers.tasks.parse_file_task",
    bind=True,
    queue=PARSE_QUEUE,
    max_retries=2,
    soft_time_limit=settings.celery_parse_soft_time_limit,
    time_limit=settings.celery_parse_time_limit,
)
def parse_file_task(self, file_id: str) -> None:
    db = SessionLocal()
    try:
        file = file_service.parse_file(db, file_id)
        logger.info("Parsed file %s -> %s", file_id, file.parse_status)
    except SoftTimeLimitExceeded:
        # 软超时是可恢复的业务失败：把文件置为 failed 并写明原因，
        # 不做 Celery 重试——重试只会再次撞上同一个超时上限。
        logger.error("Parsing file %s exceeded soft time limit", file_id)
        db.rollback()
        try:
            file_service.mark_parse_failed(db, file_id, _parse_timeout_message())
        except Exception:
            logger.exception("Failed to mark timed-out file %s as failed", file_id)
            db.rollback()
    except Exception as exc:
        logger.exception("Failed to parse file %s", file_id)
        db.rollback()
        raise self.retry(exc=exc, countdown=10)
    finally:
        db.close()


@celery_app.task(
    name="app.workers.tasks.run_analysis_task",
    bind=True,
    queue=ANALYSIS_QUEUE,
    max_retries=1,
    soft_time_limit=settings.celery_analysis_soft_time_limit,
    time_limit=settings.celery_analysis_time_limit,
)
def run_analysis_task(self, task_id: str) -> None:
    db = SessionLocal()
    try:
        task = analysis_service.run_task(db, task_id)
        logger.info("Analysis task %s finished with %s", task_id, task.status)
    except SoftTimeLimitExceeded:
        logger.error("Analysis task %s exceeded soft time limit", task_id)
        db.rollback()
        try:
            analysis_service.mark_task_failed(db, task_id, _analysis_timeout_message())
        except Exception:
            logger.exception("Failed to mark timed-out analysis task %s as failed", task_id)
            db.rollback()
    except Exception as exc:
        logger.exception("Analysis task %s failed", task_id)
        db.rollback()
        raise self.retry(exc=exc, countdown=15)
    finally:
        db.close()


@celery_app.task(
    name="app.workers.tasks.retry_pair_task", queue=ANALYSIS_QUEUE
)
def retry_pair_task(task_id: str, pair_id: str) -> None:
    from app.models import AnalysisTask, ComparisonPair

    db = SessionLocal()
    try:
        task = db.get(AnalysisTask, task_id)
        pair = db.get(ComparisonPair, pair_id)
        if task and pair:
            analysis_service.retry_pair(db, task, pair)
    except Exception:
        logger.exception("Retry pair %s of task %s failed", pair_id, task_id)
        db.rollback()
    finally:
        db.close()
