import logging
import os
import signal
import sys
import threading
import time

from celery import Celery
from celery.signals import worker_ready

from app.core.config import settings
from app.core.db_config import get_restart_nonce

logger = logging.getLogger(__name__)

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

_restart_watcher_started = False
_restart_watcher_lock = threading.Lock()


def _restart_watcher_enabled() -> bool:
    if settings.sync_tasks:
        return False
    if os.environ.get("DISABLE_SELF_RESTART", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        return False
    if "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules:
        return False
    return True


def _watch_restart_nonce() -> None:
    last_nonce = get_restart_nonce()
    while True:
        time.sleep(3)
        current_nonce = get_restart_nonce()
        if current_nonce == last_nonce:
            continue
        logger.warning(
            "数据库配置变更（nonce %s -> %s），正在优雅退出 Worker 以连接新数据库",
            last_nonce or "-",
            current_nonce or "-",
        )
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except OSError:
            logger.exception("向 Worker 主进程发送 SIGTERM 失败")
        return


def start_restart_watcher() -> None:
    global _restart_watcher_started
    if not _restart_watcher_enabled():
        return
    with _restart_watcher_lock:
        if _restart_watcher_started:
            return
        _restart_watcher_started = True
    threading.Thread(
        target=_watch_restart_nonce,
        name="db-restart-nonce-watcher",
        daemon=True,
    ).start()
    logger.info("数据库配置重启监听已启动")


@worker_ready.connect
def _on_worker_ready(**_kwargs) -> None:
    start_restart_watcher()
