from app.core.config import settings
from app.db.session import SessionLocal
from app.workers.celery_app import ANALYSIS_QUEUE, PARSE_QUEUE


def enqueue_parse(file_id: str) -> None:
    if settings.sync_tasks:
        from app.services import file_service

        db = SessionLocal()
        try:
            file_service.parse_file(db, file_id)
        finally:
            db.close()
        return
    from app.workers.tasks import parse_file_task

    parse_file_task.apply_async(args=[file_id], queue=PARSE_QUEUE)


def enqueue_analysis(task_id: str) -> None:
    if settings.sync_tasks:
        from app.services import analysis_service

        db = SessionLocal()
        try:
            analysis_service.run_task(db, task_id)
        finally:
            db.close()
        return
    from app.workers.tasks import run_analysis_task

    # 固定 Celery 任务 id = 分析任务 id：取消接口无需额外字段就能精确定位
    # 尚未开始或正在排队的任务并撤销它。
    run_analysis_task.apply_async(args=[task_id], task_id=task_id, queue=ANALYSIS_QUEUE)


def enqueue_retry_pair(task_id: str, pair_id: str) -> None:
    if settings.sync_tasks:
        from app.models import AnalysisTask, ComparisonPair
        from app.services import analysis_service

        db = SessionLocal()
        try:
            task = db.get(AnalysisTask, task_id)
            pair = db.get(ComparisonPair, pair_id)
            if task and pair:
                analysis_service.retry_pair(db, task, pair)
        finally:
            db.close()
        return
    from app.workers.tasks import retry_pair_task

    retry_pair_task.apply_async(args=[task_id, pair_id], queue=ANALYSIS_QUEUE)
