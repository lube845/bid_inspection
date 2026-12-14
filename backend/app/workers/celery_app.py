from celery import Celery

from app.core.config import settings

# 两类任务的资源画像差异很大：解析 / OCR 偏 I/O 且易受外部服务拖慢，
# 两两比对分析偏 CPU 与内存。拆成独立队列后可以各自扩容、互不阻塞。
PARSE_QUEUE = "parse"
ANALYSIS_QUEUE = "analysis"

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
    # 显式路由两类任务；未单独声明的新任务默认进入分析队列。
    # 单测 / SYNC_TASKS=true 时任务在进程内直接执行，不经过队列，行为不变。
    task_default_queue=ANALYSIS_QUEUE,
    task_routes={
        "app.workers.tasks.parse_file_task": {"queue": PARSE_QUEUE},
        "app.workers.tasks.run_analysis_task": {"queue": ANALYSIS_QUEUE},
        "app.workers.tasks.retry_pair_task": {"queue": ANALYSIS_QUEUE},
    },
)
