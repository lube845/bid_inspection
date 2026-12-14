"""Celery 双队列拆分：解析任务与分析任务必须路由到不同队列。"""

from __future__ import annotations

from app.workers.celery_app import ANALYSIS_QUEUE, PARSE_QUEUE, celery_app


def test_task_routes_split_parse_and_analysis():
    routes = celery_app.conf.task_routes
    assert routes["app.workers.tasks.parse_file_task"]["queue"] == PARSE_QUEUE
    assert routes["app.workers.tasks.run_analysis_task"]["queue"] == ANALYSIS_QUEUE
    assert routes["app.workers.tasks.retry_pair_task"]["queue"] == ANALYSIS_QUEUE
    assert PARSE_QUEUE == "parse"
    assert ANALYSIS_QUEUE == "analysis"


def test_task_decorators_declare_their_queue():
    from app.workers import tasks

    assert tasks.parse_file_task.queue == PARSE_QUEUE
    assert tasks.run_analysis_task.queue == ANALYSIS_QUEUE
    assert tasks.retry_pair_task.queue == ANALYSIS_QUEUE
