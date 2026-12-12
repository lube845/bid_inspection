"""P1 第二批：协作式取消、结构化日志与运行指标。

覆盖：
- queued / running 任务可取消，已完成任务拒绝取消；
- Worker 在第一个企业组合执行期间收到取消后，不再执行后续组合；
- JSON 日志字段齐全，请求 ID 通过 contextvar 注入；
- ``X-Request-ID`` 透传 / 自动生成；
- ``/system/metrics`` 仅管理员可访问且结构稳定。
"""

import json
import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.logging_config import (
    JsonFormatter,
    RequestIdFilter,
    reset_request_id,
    set_request_id,
)
from app.main import app
from app.models import AnalysisTask, AuditLog, ComparisonPair, Project
from app.models.enums import PairStatus, TaskStatus
from app.seed import seed_demo
from app.services import analysis_service


def _login(client, username="admin", password="admin123"):
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _make_task(db, status: str) -> AnalysisTask:
    project = Project(project_name=f"取消测试-{status}", project_code=f"CANCEL-{status}")
    db.add(project)
    db.flush()
    task = AnalysisTask(
        project_id=project.id,
        task_no=1,
        status=status,
        analysis_config={"dimensions": []},
        company_snapshot={"companies": []},
        algorithm_version="test",
        progress={},
    )
    db.add(task)
    db.commit()
    return task


@pytest.mark.parametrize(
    "status", [TaskStatus.QUEUED.value, TaskStatus.RUNNING.value]
)
def test_cancel_queued_and_running_tasks(db, status):
    task = _make_task(db, status)

    cancelled = analysis_service.cancel_task(db, task, None)

    assert cancelled.status == TaskStatus.CANCELLED.value
    assert cancelled.error_message == "已被用户手动取消"
    assert cancelled.finished_at is not None
    assert db.scalar(select(AuditLog).where(AuditLog.action == "analysis.cancel"))


def test_completed_task_cannot_be_cancelled(db):
    task = _make_task(db, TaskStatus.COMPLETED.value)

    with pytest.raises(analysis_service.AnalysisValidationError):
        analysis_service.cancel_task(db, task, None)

    assert task.status == TaskStatus.COMPLETED.value


def test_cancelled_task_stops_before_next_combination(db, monkeypatch):
    seed_demo(db)
    task = db.scalars(select(AnalysisTask)).first()
    assert task is not None
    task.status = TaskStatus.QUEUED.value
    task.error_message = None
    task.finished_at = None
    db.commit()

    executed: list[str] = []

    def fake_run_pair(db_, task_, pair_, *args, **kwargs):
        executed.append(pair_.id)
        if len(executed) == 1:
            # 第一个组合执行期间收到取消请求（另一个会话在真实环境中提交）
            analysis_service.cancel_task(db_, task_, None)

    monkeypatch.setattr(analysis_service, "_run_pair", fake_run_pair)

    result = analysis_service.run_task(db, task.id)
    db.refresh(result)

    assert len(executed) == 1
    assert result.status == TaskStatus.CANCELLED.value
    assert result.error_message == "已被用户手动取消"
    remaining = list(
        db.scalars(
            select(ComparisonPair).where(
                ComparisonPair.analysis_task_id == task.id,
                ComparisonPair.status == PairStatus.PENDING.value,
            )
        )
    )
    # 取消后不再把剩余组合执行或改写成完成态
    assert remaining


def test_json_log_formatter_fields():
    record = logging.LogRecord(
        "app.test", logging.INFO, __file__, 10, "hello %s", ("world",), None
    )
    token = set_request_id("req-json-1")
    try:
        RequestIdFilter().filter(record)
        payload = json.loads(JsonFormatter().format(record))
    finally:
        reset_request_id(token)

    assert payload["level"] == "INFO"
    assert payload["logger"] == "app.test"
    assert payload["message"] == "hello world"
    assert payload["request_id"] == "req-json-1"
    assert payload["timestamp"]


def test_request_id_header_passthrough_and_generated():
    with TestClient(app) as client:
        echoed = client.get("/health", headers={"X-Request-ID": "trace-abc"})
        assert echoed.status_code == 200
        assert echoed.headers["X-Request-ID"] == "trace-abc"

        generated = client.get("/health")
        assert generated.status_code == 200
        assert generated.headers["X-Request-ID"]


def test_metrics_requires_admin_and_has_expected_shape():
    with TestClient(app) as client:
        admin_headers = _login(client)
        response = client.get("/api/v1/system/metrics", headers=admin_headers)
        assert response.status_code == 200, response.text
        body = response.json()

        for key in (
            "generated_at",
            "project_count",
            "company_count",
            "file_count",
            "file_parse_status",
            "analysis_task_count",
            "analysis_task_status",
            "analysis_tasks_last_24h",
            "storage",
        ):
            assert key in body
        assert {"parsed", "failed", "parsing", "pending"} <= set(
            body["file_parse_status"]
        )
        assert {"completed", "running", "failed", "cancelled"} <= set(
            body["analysis_task_status"]
        )
        assert "storage_root" in body["storage"]

        created = client.post(
            "/api/v1/system/users",
            headers=admin_headers,
            json={
                "username": "metrics_user",
                "employee_no": "MET001",
                "password": "pass1234",
                "role": "user",
            },
        )
        assert created.status_code == 201, created.text
        user_headers = _login(client, "MET001", "pass1234")
        forbidden = client.get("/api/v1/system/metrics", headers=user_headers)
        assert forbidden.status_code == 403
