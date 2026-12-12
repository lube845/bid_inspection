from celery import Celery

from app.core.config import settings

celery_app = Celery(
    "bid_inspection",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.workers.tasks"],
)

app = celery_app  # 便于 `celery -A app.workers.celery_app worker` 自动发现

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    # 任务级 soft/hard 超时在 tasks.py 的装饰器上显式配置（解析与分析阈值不同）。
    # 超时/失败的任务照常确认，避免 Worker 反复重投同一个必然超时的任务。
    task_acks_on_failure_or_timeout=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    result_expires=86400,
)
