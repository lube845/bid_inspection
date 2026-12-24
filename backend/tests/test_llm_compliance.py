"""OpenAI 兼容大模型（LLM）接入与合规审查联动测试。

覆盖：
- HttpLLMProvider 的 JSON 解析（普通 / ```json 围栏 / 异常报错）；
- /api/v1/system/llm/test 的管理员权限、脱敏密钥回退与失败返回；
- 招标条款 LLM 抽取及失败时静默降级为正则抽取；
- RAG + LLM 逐条偏离深核、硬规则标记、单条失败降级与专家裁定保留。
所有 HTTP 调用均 mock，不访问外网。
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import AuditLog, Company, ComplianceResult, ComplianceRule, DocumentPage, OriginalFile, Project, User
from app.models.enums import UserRole
from app.services import compliance_service, llm, rule_service, system_service


# ------------------------------------------------------------------ 测试辅助


def _login(client: TestClient, account: str = "admin", password: str = "admin123") -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": account, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _enable_llm(
    db,
    *,
    endpoint: str = "http://llm.local/v1/chat/completions",
    model: str = "test-llm",
    api_key: str = "saved-llm-key",
    reasoning_effort: str = "",
) -> None:
    rule_service.ensure_initial_version(db)
    db.commit()
    rule_service.create_version(
        db,
        "llm",
        {
            "llm_enabled": True,
            "llm_provider": "http",
            "llm_endpoint": endpoint,
            "llm_model": model,
            "llm_api_key": api_key,
            "llm_reasoning_effort": reasoning_effort,
            "llm_timeout_seconds": 20,
            "llm_temperature": 0.1,
        },
        "测试启用大模型",
        activate=True,
    )
    db.commit()


class _FakeResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _chat_payload(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


def _mock_llm_reply(monkeypatch, content: str) -> list[dict]:
    calls: list[dict] = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        calls.append(
            {
                "url": request.full_url,
                "timeout": timeout,
                "auth": request.get_header("Authorization"),
                "body": body,
            }
        )
        return _FakeResponse(_chat_payload(content))

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    return calls


def _make_project(db, name: str = "LLM 合规项目") -> Project:
    project = Project(project_name=name)
    db.add(project)
    db.commit()
    return project


def _make_company(db, project: Project, name: str = "投标甲公司") -> Company:
    company = Company(project_id=project.id, company_name=name, sort_order=0)
    db.add(company)
    db.commit()
    return company


def _add_page(
    db,
    project: Project,
    company: Company | None,
    text: str,
    *,
    kind: str = "bid",
    file_name: str = "投标文件.pdf",
    page_index: int = 1,
) -> OriginalFile:
    original = OriginalFile(
        project_id=project.id,
        company_id=company.id if company else None,
        kind=kind,
        file_name=file_name,
        file_type="pdf",
        storage_key=f"{project.id}/{file_name}-{page_index}",
        file_size=10,
        file_hash=f"hash-{file_name}-{page_index}",
    )
    db.add(original)
    db.flush()
    page = DocumentPage(
        original_file_id=original.id,
        page_index=page_index,
        page_text=text,
    )
    db.add(page)
    db.commit()
    return original


def _result_for(db, project: Project, company: Company, rule: ComplianceRule) -> ComplianceResult:
    return db.scalars(
        select(ComplianceResult).where(
            ComplianceResult.project_id == project.id,
            ComplianceResult.rule_id == rule.id,
            ComplianceResult.company_id == company.id,
        )
    ).first()


# ------------------------------------------------------------------ HttpLLMProvider


def test_http_llm_provider_chat_json_normal_uses_openai_protocol(monkeypatch):
    calls = _mock_llm_reply(monkeypatch, '{"status": "pass", "summary": "符合"}')
    provider = llm.HttpLLMProvider(
        "http://llm.local/v1/chat/completions",
        model="test-model",
        api_key="sk-secret",
        timeout=12,
        temperature=0.2,
    )
    result = provider.chat_json(
        [{"role": "user", "content": "请判断"}], max_tokens=128
    )
    assert result == {"status": "pass", "summary": "符合"}
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == "http://llm.local/v1/chat/completions"
    assert call["timeout"] == 12
    assert call["auth"] == "Bearer sk-secret"
    assert call["body"]["model"] == "test-model"
    assert call["body"]["max_tokens"] == 128
    assert call["body"]["temperature"] == 0.2
    assert call["body"]["response_format"] == {"type": "json_object"}


def test_http_llm_provider_chat_json_strips_fences_and_surrounding_text(monkeypatch):
    content = '以下是结果：\n```json\n{"status":"warn","summary":"待核实"}\n```\n请查收。'
    _mock_llm_reply(monkeypatch, content)
    provider = llm.HttpLLMProvider(
        "http://llm.local/v1/chat/completions", model="test-model"
    )
    result = provider.chat_json([{"role": "user", "content": "测试"}])
    assert result == {"status": "warn", "summary": "待核实"}


def test_http_llm_provider_chat_json_invalid_json_raises_llm_error(monkeypatch):
    _mock_llm_reply(monkeypatch, "这不是 JSON 内容")
    provider = llm.HttpLLMProvider(
        "http://llm.local/v1/chat/completions", model="test-model"
    )
    with pytest.raises(llm.LLMError, match="无法解析为 JSON"):
        provider.chat_json([{"role": "user", "content": "测试"}])


def test_http_llm_provider_errors_never_leak_api_key(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise OSError("connection refused for sk-must-not-leak")

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    provider = llm.HttpLLMProvider(
        "http://llm.local/v1/chat/completions",
        model="test-model",
        api_key="sk-must-not-leak",
    )
    with pytest.raises(llm.LLMError) as exc_info:
        provider.chat([{"role": "user", "content": "hi"}])
    assert "sk-must-not-leak" not in str(exc_info.value)


def test_http_llm_provider_supports_unauth_reasoning_gateway_curl(monkeypatch):
    """精确复现用户行内网关 curl：无 Key、带模型路径前缀、reasoning_effort=max。"""
    calls = _mock_llm_reply(monkeypatch, "9.8 更大")
    provider = llm.HttpLLMProvider(
        "http://98.1.4.1:8080/deepseek-v4-flash-0731/v1/chat/completions",
        model="deepseek-v4-flash-0731",
        api_key="",
        reasoning_effort="max",
    )
    reply = provider.chat(
        [{"role": "user", "content": "9.11和9.8哪个大？"}],
        max_tokens=None,
    )
    assert reply == "9.8 更大"
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == (
        "http://98.1.4.1:8080/deepseek-v4-flash-0731/v1/chat/completions"
    )
    assert call["auth"] is None
    assert "max_tokens" not in call["body"]
    assert call["body"]["model"] == "deepseek-v4-flash-0731"
    assert call["body"]["messages"] == [
        {"role": "user", "content": "9.11和9.8哪个大？"}
    ]
    assert call["body"]["reasoning_effort"] == "max"


@pytest.mark.parametrize("status", [400, 422])
def test_http_llm_provider_strips_unsupported_optional_fields(monkeypatch, status):
    calls: list[dict] = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        calls.append(
            {
                "url": request.full_url,
                "auth": request.get_header("Authorization"),
                "body": body,
            }
        )
        if len(calls) <= 2:
            raise urllib.error.HTTPError(
                request.full_url,
                status,
                "Bad Request",
                {},
                io.BytesIO(b"unsupported optional field"),
            )
        return _FakeResponse(_chat_payload('{"status": "pass"}'))

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    provider = llm.HttpLLMProvider(
        "http://98.1.4.1:8080/deepseek-v4-flash-0731/v1/chat/completions",
        model="deepseek-v4-flash-0731",
        api_key="",
        reasoning_effort="max",
    )
    result = provider.chat_json(
        [{"role": "user", "content": "判断"}], max_tokens=None
    )
    assert result == {"status": "pass"}
    assert len(calls) == 3
    assert calls[0]["body"]["response_format"] == {"type": "json_object"}
    assert "temperature" in calls[0]["body"]
    assert "response_format" not in calls[1]["body"]
    assert "temperature" in calls[1]["body"]
    assert set(calls[2]["body"]) == {"model", "messages", "reasoning_effort"}
    assert calls[2]["body"]["reasoning_effort"] == "max"
    assert all(call["auth"] is None for call in calls)


def test_http_llm_provider_parse_json_strips_think_blocks(monkeypatch):
    content = (
        "<THINK>\n先比较 9.11 与 9.8 的大小\n</THINK>\n"
        "<think>第二段思考</think>\n"
        '{"status": "pass", "summary": "符合"}'
    )
    _mock_llm_reply(monkeypatch, content)
    provider = llm.HttpLLMProvider(
        "http://llm.local/v1/chat/completions", model="test-model"
    )
    result = provider.chat_json([{"role": "user", "content": "测试"}])
    assert result == {"status": "pass", "summary": "符合"}


def test_http_llm_provider_reports_reasoning_exhausted_budget():
    data = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": "仍在思考中",
                }
            }
        ]
    }
    with pytest.raises(llm.LLMError, match="思考可能耗尽"):
        llm.HttpLLMProvider._extract_content(data)


# ------------------------------------------------------------------ 系统配置与连通性测试


def test_llm_rule_validation_and_secret_masking(db):
    rule_service.ensure_initial_version(db)
    db.commit()
    with pytest.raises(rule_service.RuleError):
        rule_service.create_version(
            db,
            "llm",
            {"llm_enabled": True, "llm_provider": "http", "llm_endpoint": "http://x", "llm_timeout_seconds": 1},
            "非法超时",
        )
    with pytest.raises(rule_service.RuleError):
        rule_service.create_version(
            db,
            "llm",
            {"llm_temperature": 1.5},
            "非法温度",
        )
    with pytest.raises(rule_service.RuleError):
        rule_service.create_version(
            db, "llm", {"llm_provider": "unit-test"}, "非法调用方式"
        )
    record = rule_service.create_version(
        db,
        "llm",
        {"llm_api_key": "plain-secret", "llm_endpoint": "http://llm.local/v1/chat/completions", "llm_model": "m"},
        "保存 LLM 配置",
        activate=True,
    )
    db.commit()
    payload = rule_service.version_payload(record)
    assert payload["params"]["llm_api_key"] == rule_service.SECRET_MASK
    # 回传脱敏占位符不应覆盖真实密钥
    masked = rule_service.create_version(
        db,
        "llm",
        {"llm_api_key": rule_service.SECRET_MASK},
        "沿用原密钥",
        activate=True,
    )
    db.commit()
    assert masked.params["llm_api_key"] == "plain-secret"
    assert rule_service.active_llm_config(db)["llm_api_key"] == "plain-secret"


def test_llm_reasoning_effort_validation_and_provider_build(db):
    rule_service.ensure_initial_version(db)
    db.commit()
    assert rule_service.default_params("llm")["llm_reasoning_effort"] == ""
    with pytest.raises(rule_service.RuleError):
        rule_service.create_version(
            db, "llm", {"llm_reasoning_effort": "extreme"}, "非法推理强度"
        )
    record = rule_service.create_version(
        db,
        "llm",
        {"llm_reasoning_effort": " MAX "},
        "保存推理强度",
        activate=True,
    )
    db.commit()
    assert record.params["llm_reasoning_effort"] == "max"
    assert rule_service.active_llm_config(db)["llm_reasoning_effort"] == "max"
    provider = llm.build_llm_provider(
        {
            "llm_enabled": True,
            "llm_provider": "http",
            "llm_endpoint": (
                "http://98.1.4.1:8080/deepseek-v4-flash-0731/v1/chat/completions"
            ),
            "llm_model": "deepseek-v4-flash-0731",
            "llm_api_key": "",
            "llm_reasoning_effort": " MAX ",
        }
    )
    assert provider is not None
    assert provider.api_key == ""
    assert provider.reasoning_effort == "max"
    assert provider.endpoint.endswith(
        "/deepseek-v4-flash-0731/v1/chat/completions"
    )


def test_llm_connection_test_requires_admin_and_mask_falls_back(db, monkeypatch):
    system_service.create_user(
        db, "llm_user", "pass1234", "普通用户", UserRole.USER.value, employee_no="LLMU1"
    )
    db.commit()
    _enable_llm(db, api_key="saved-api-key")
    calls = _mock_llm_reply(monkeypatch, "OK")

    with TestClient(app) as client:
        user_headers = _login(client, "LLMU1", "pass1234")
        forbidden = client.post(
            "/api/v1/system/llm/test", headers=user_headers, json={}
        )
        assert forbidden.status_code == 403

        headers = _login(client)
        response = client.post(
            "/api/v1/system/llm/test",
            headers=headers,
            json={"api_key": rule_service.SECRET_MASK},
        )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ok"] is True
    assert data["model"] == "test-llm"
    assert data["reply_preview"] == "OK"
    assert isinstance(data["latency_ms"], int)
    assert "正常" in data["message"]
    assert len(calls) == 1
    assert calls[0]["url"] == "http://llm.local/v1/chat/completions"
    assert calls[0]["auth"] == "Bearer saved-api-key"
    assert calls[0]["body"]["max_tokens"] == 64

    db.expire_all()
    audit_entry = db.scalars(
        select(AuditLog).where(AuditLog.entity_type == "detection_rule_version")
    ).all()
    payloads = json.dumps([item.payload for item in audit_entry], ensure_ascii=False)
    assert "saved-api-key" not in payloads
    assert "saved-api-key" not in response.text
    assert any(
        (item.payload or {}).get("action") == "llm_connection_test"
        and (item.payload or {}).get("result") == "success"
        for item in audit_entry
    )


def test_llm_connection_test_reasoning_effort_uses_unbounded_tokens(db, monkeypatch):
    endpoint = "http://98.1.4.1:8080/deepseek-v4-flash-0731/v1/chat/completions"
    _enable_llm(
        db,
        endpoint=endpoint,
        model="deepseek-v4-flash-0731",
        api_key="",
        reasoning_effort="max",
    )
    calls = _mock_llm_reply(monkeypatch, "<think>内部推理过程</think>\nOK")

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            "/api/v1/system/llm/test", headers=headers, json={}
        )
        override = client.post(
            "/api/v1/system/llm/test",
            headers=headers,
            json={"reasoning_effort": "low"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["reply_preview"] == "OK"
    assert override.status_code == 200, override.text
    assert len(calls) == 2
    for call in calls:
        assert call["url"] == endpoint
        assert call["auth"] is None
        assert "max_tokens" not in call["body"]
    assert calls[0]["body"]["reasoning_effort"] == "max"
    assert calls[1]["body"]["reasoning_effort"] == "low"


def test_llm_connection_test_explicit_empty_reasoning_effort_disables_saved(db, monkeypatch):
    _enable_llm(db, reasoning_effort="max")
    calls = _mock_llm_reply(monkeypatch, "OK")

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            "/api/v1/system/llm/test",
            headers=headers,
            json={"reasoning_effort": ""},
        )
    assert response.status_code == 200, response.text
    assert len(calls) == 1
    assert "reasoning_effort" not in calls[0]["body"]
    assert calls[0]["body"]["max_tokens"] == 64


def test_llm_connection_test_failure_returns_400_and_audits(db, monkeypatch):
    _enable_llm(db)

    def fake_urlopen(request, timeout=None):
        raise OSError("dial tcp failed")

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            "/api/v1/system/llm/test", headers=headers, json={}
        )
    assert response.status_code == 400
    assert "大模型接口连通性检测失败" in response.json()["detail"]
    db.expire_all()
    entries = db.scalars(
        select(AuditLog).where(AuditLog.entity_type == "detection_rule_version")
    ).all()
    assert any(
        (item.payload or {}).get("action") == "llm_connection_test"
        and (item.payload or {}).get("result") == "failed"
        for item in entries
    )


# ------------------------------------------------------------------ 招标条款 LLM 抽取


def test_extract_rules_from_tender_uses_llm_and_falls_back(db, monkeypatch):
    project = _make_project(db)
    _add_page(
        db,
        project,
        None,
        "投标人须提供有效营业执照；免费质保期不少于 3 年；报价不得超过最高限价。",
        kind="tender",
        file_name="招标文件.pdf",
    )
    payload = {
        "rules": [
            {
                "name": "营业执照要求",
                "category": "qualification",
                "is_critical": True,
                "tender_requirement": "投标人须提供有效营业执照。",
                "page_index": 1,
                "keywords": ["营业执照"],
                "min_value": None,
                "unit": "",
            },
            {
                "name": "营业执照要求",
                "category": "qualification",
                "is_critical": True,
                "tender_requirement": "重复条目应去重。",
                "page_index": 1,
                "keywords": ["营业执照"],
            },
            {
                "name": "质保年限要求",
                "category": "commercial",
                "is_critical": True,
                "tender_requirement": "免费质保期不少于 3 年。",
                "page_index": 1,
                "keywords": ["质保"],
                "min_value": 3,
                "unit": "年",
            },
            {
                "name": "报价红线",
                "category": "unknown-category",
                "is_critical": "false",
                "tender_requirement": "报价不得超过最高限价。",
                "page_index": "第1页",
                "keywords": ["报价", "最高限价"],
                "min_value": "100",
                "unit": "万元",
            },
        ]
    }
    calls = _mock_llm_reply(monkeypatch, json.dumps(payload, ensure_ascii=False))
    _enable_llm(db)

    result = compliance_service.extract_rules_from_tender(db, project, None)
    assert result["extract_mode"] == "llm"
    assert result["added"] == 3
    assert result["warranty_updated"] is True
    assert len(calls) == 1
    rules = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == project.id,
            ComplianceRule.source == "tender",
        )
    ).all()
    assert len(rules) == 3
    assert all(rule.check_kind == "llm_semantic" for rule in rules)
    assert all(rule.tender_source["file_name"] == "招标文件.pdf" for rule in rules)
    by_name = {rule.name: rule for rule in rules}
    redline = by_name["报价红线"]
    assert redline.category == "price_format"
    assert redline.is_critical is False
    assert redline.config_json["min_value"] == 100
    assert redline.config_json["unit"] == "万元"
    warranty = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == project.id,
            ComplianceRule.rule_code == "warranty_period",
        )
    ).first()
    assert warranty.config_json["min_value"] == 3

    # 另建项目验证：LLM 返回非法 JSON 时静默降级为原有正则抽取
    fallback_project = _make_project(db, "降级项目")
    _add_page(
        db,
        fallback_project,
        None,
        "★ 投标人须提供有效的营业执照及纳税证明。\n免费质保期不少于 2 年。",
        kind="tender",
        file_name="招标文件-降级.pdf",
    )
    _mock_llm_reply(monkeypatch, "not-json-at-all")
    fallback = compliance_service.extract_rules_from_tender(db, fallback_project, None)
    assert fallback["extract_mode"] == "rule"
    assert fallback["added"] >= 1
    fallback_rules = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == fallback_project.id,
            ComplianceRule.source == "tender",
        )
    ).all()
    assert all(rule.check_kind == "keyword_presence" for rule in fallback_rules)


# ------------------------------------------------------------------ RAG + LLM 逐条审查


def test_compliance_rag_llm_per_rule_and_deterministic_engine(db, monkeypatch):
    project = _make_project(db, "RAG 项目")
    company = _make_company(db, project)
    original = _add_page(
        db,
        project,
        company,
        "本公司已提供营业执照、纳税证明、社保证明及授权委托书，免费质保期 3 年。",
        file_name="投标响应.pdf",
        page_index=1,
    )
    compliance_service.ensure_default_rules(db, project)
    custom = compliance_service.create_rule(
        db,
        project,
        {
            "name": "营业执照一致性",
            "category": "qualification",
            "check_kind": "llm_semantic",
            "keywords": ["营业执照"],
            "tender_requirement": "投标人须提供营业执照。",
        },
    )
    _enable_llm(db)
    llm_reply = json.dumps(
        {
            "status": "pass",
            "summary": "已提供营业执照",
            "reason": "投标文件明确载明已提供营业执照。",
            # 故意给一个错误页码，验证 bid_source 被强制绑定到实际召回片段
            "page_index": 99,
            "quote": "本公司已提供营业执照",
        },
        ensure_ascii=False,
    )
    calls = _mock_llm_reply(monkeypatch, llm_reply)

    compliance_service.run_compliance_check(db, project, None)
    db.expire_all()

    assert len(calls) == 1  # 仅语义规则调用 LLM，硬规则不调用
    rag_result = _result_for(db, project, company, custom)
    assert rag_result.auto_status == "pass"
    assert rag_result.summary == "已提供营业执照"
    assert rag_result.evidence_json["engine"] == "llm_rag"
    assert rag_result.evidence_json["reason"] == "投标文件明确载明已提供营业执照。"
    assert rag_result.evidence_json["recall"] == "keyword"
    assert rag_result.evidence_json["model"] == "test-llm"
    assert rag_result.bid_source["file_id"] == original.id
    assert rag_result.bid_source["file_name"] == "投标响应.pdf"
    assert rag_result.bid_source["page_index"] == 1
    assert "营业执照" in rag_result.bid_source["snippet"]

    # 确定性硬规则保持代码判定，evidence.engine=rule
    builtin = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == project.id,
            ComplianceRule.rule_code == "control_price_limit",
        )
    ).first()
    hard_result = _result_for(db, project, company, builtin)
    assert hard_result.evidence_json["engine"] == "rule"


def test_compliance_reasoning_effort_uses_unbounded_max_tokens(db, monkeypatch):
    project = _make_project(db, "推理强度 RAG 项目")
    company = _make_company(db, project)
    _add_page(
        db,
        project,
        company,
        "本公司已提供营业执照。",
        file_name="投标响应.pdf",
    )
    compliance_service.ensure_default_rules(db, project)
    compliance_service.create_rule(
        db,
        project,
        {
            "name": "营业执照核查",
            "category": "qualification",
            "check_kind": "llm_semantic",
            "keywords": ["营业执照"],
            "tender_requirement": "投标人须提供营业执照。",
        },
    )
    _enable_llm(db, reasoning_effort="max")
    review_reply = json.dumps(
        {
            "status": "pass",
            "summary": "已提供营业执照",
            "reason": "投标文件明确载明已提供营业执照。",
            "page_index": 1,
            "quote": "营业执照",
        },
        ensure_ascii=False,
    )
    review_calls = _mock_llm_reply(monkeypatch, review_reply)
    compliance_service.run_compliance_check(db, project, None)
    assert len(review_calls) == 1
    assert "max_tokens" not in review_calls[0]["body"]
    assert review_calls[0]["body"]["reasoning_effort"] == "max"

    tender_project = _make_project(db, "推理强度抽取项目")
    _add_page(
        db,
        tender_project,
        None,
        "投标人须提供营业执照。",
        kind="tender",
        file_name="招标文件.pdf",
    )
    extract_calls = _mock_llm_reply(
        monkeypatch,
        json.dumps(
            {
                "rules": [
                    {
                        "name": "营业执照要求",
                        "category": "qualification",
                        "is_critical": True,
                        "tender_requirement": "投标人须提供营业执照。",
                        "page_index": 1,
                        "keywords": ["营业执照"],
                        "min_value": None,
                        "unit": "",
                    }
                ]
            },
            ensure_ascii=False,
        ),
    )
    compliance_service.extract_rules_from_tender(db, tender_project, None)
    assert len(extract_calls) == 1
    assert "max_tokens" not in extract_calls[0]["body"]
    assert extract_calls[0]["body"]["reasoning_effort"] == "max"


def test_compliance_rag_llm_failure_falls_back_per_rule(db, monkeypatch):
    project = _make_project(db, "RAG 降级项目")
    company = _make_company(db, project)
    _add_page(
        db,
        project,
        company,
        "本公司已提供营业执照及纳税证明。",
        file_name="投标响应.pdf",
        page_index=1,
    )
    compliance_service.ensure_default_rules(db, project)
    custom = compliance_service.create_rule(
        db,
        project,
        {
            "name": "资质文件核查",
            "category": "qualification",
            "check_kind": "llm_semantic",
            "keywords": ["营业执照"],
            "tender_requirement": "须提供营业执照。",
        },
    )
    _enable_llm(db)

    def fake_urlopen(request, timeout=None):
        raise OSError("LLM unavailable")

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    compliance_service.run_compliance_check(db, project, None)
    db.expire_all()

    result = _result_for(db, project, company, custom)
    assert result.auto_status == "pass"
    assert result.evidence_json["engine"] == "rule"
    assert result.bid_source["file_name"] == "投标响应.pdf"


def test_compliance_rag_llm_preserves_expert_manual_review(db, monkeypatch):
    project = _make_project(db, "人工裁定保留项目")
    company = _make_company(db, project)
    _add_page(
        db,
        project,
        company,
        "本公司已提供营业执照。",
        file_name="投标响应.pdf",
        page_index=1,
    )
    compliance_service.ensure_default_rules(db, project)
    custom = compliance_service.create_rule(
        db,
        project,
        {
            "name": "营业执照核查",
            "category": "qualification",
            "check_kind": "llm_semantic",
            "keywords": ["营业执照"],
            "tender_requirement": "须提供营业执照。",
        },
    )
    _enable_llm(db)
    _mock_llm_reply(
        monkeypatch,
        json.dumps(
            {
                "status": "fail",
                "summary": "未提供",
                "reason": "片段未显示营业执照。",
                "page_index": 1,
                "quote": "",
            },
            ensure_ascii=False,
        ),
    )
    compliance_service.run_compliance_check(db, project, None)
    db.expire_all()
    result = _result_for(db, project, company, custom)
    system_service.create_user(
        db, "llm_reviewer", "pass1234", "专家", UserRole.USER.value, employee_no="LLMR1"
    )
    db.commit()
    reviewer = db.scalars(select(User).where(User.employee_no == "LLMR1")).first()
    assert reviewer is not None
    compliance_service.review_result(
        db, project, result, "pass", "专家人工确认营业执照已提供", reviewer
    )
    db.expire_all()

    _mock_llm_reply(
        monkeypatch,
        json.dumps(
            {
                "status": "pass",
                "summary": "已提供",
                "reason": "片段显示已提供营业执照。",
                "page_index": 1,
                "quote": "营业执照",
            },
            ensure_ascii=False,
        ),
    )
    compliance_service.run_compliance_check(db, project, None)
    db.expire_all()
    refreshed = _result_for(db, project, company, custom)
    assert refreshed.auto_status == "pass"
    assert refreshed.manual_status == "pass"
    assert refreshed.manual_note == "专家人工确认营业执照已提供"

def test_extract_rules_from_tender_keeps_all_twenty_llm_rules(db, monkeypatch):
    """超过 15 条时不被截断，且默认 Prompt 已放开条数限制、long 清单放宽 max_tokens。"""
    project = _make_project(db, "LLM 多条抽取项目")
    _add_page(
        db,
        project,
        None,
        "\n".join(
            f"★ 实质性要求第 {i} 条：投标人须提供对应证明材料。" for i in range(1, 21)
        ),
        kind="tender",
        file_name="招标文件-多条.pdf",
    )
    payload = {
        "rules": [
            {
                "name": f"实质性要求第 {i} 条",
                "category": "qualification",
                "is_critical": True,
                "tender_requirement": f"实质性要求第 {i} 条：投标人须提供对应证明材料。",
                "page_index": 1,
                "keywords": [f"第 {i} 条"],
            }
            for i in range(1, 21)
        ]
    }
    calls = _mock_llm_reply(monkeypatch, json.dumps(payload, ensure_ascii=False))
    _enable_llm(db)

    result = compliance_service.extract_rules_from_tender(db, project, None)
    assert result["extract_mode"] == "llm"
    assert result["added"] == 20
    rules = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == project.id,
            ComplianceRule.source == "tender",
        )
    ).all()
    assert len(rules) == 20

    assert len(calls) == 1
    assert calls[0]["body"]["max_tokens"] == 4096
    system_prompt = calls[0]["body"]["messages"][0]["content"]
    assert "不限制审查项数量" in system_prompt
    assert "最多 15 条" not in system_prompt
    assert "★" in system_prompt and "废标" in system_prompt
    assert "【输出格式约束】" in system_prompt


def _set_llm_prompts(db, extract_prompt: str, review_prompt: str) -> None:
    rule_service.ensure_initial_version(db)
    db.commit()
    rule_service.create_version(
        db,
        "llm",
        {
            "llm_enabled": True,
            "llm_provider": "http",
            "llm_endpoint": "http://llm.local/v1/chat/completions",
            "llm_model": "test-llm",
            "llm_api_key": "saved-llm-key",
            "llm_timeout_seconds": 20,
            "llm_temperature": 0.1,
            "llm_extract_prompt": extract_prompt,
            "llm_review_prompt": review_prompt,
        },
        "测试自定义提示词",
        activate=True,
    )
    db.commit()


def test_custom_llm_prompts_take_effect_for_extract_and_review(db, monkeypatch):
    custom_extract = "自定义抽取提示词：严格遵循银行评标口径，完整列出实质性条款。"
    custom_review = "自定义核验提示词：只能依据片段判断，不得编造。"
    _set_llm_prompts(db, custom_extract, custom_review)

    # 抽取阶段使用 llm_extract_prompt
    extract_project = _make_project(db, "自定义抽取提示词项目")
    _add_page(
        db,
        extract_project,
        None,
        "★ 投标人须提供有效营业执照。",
        kind="tender",
        file_name="招标文件-自定义.pdf",
    )
    extract_calls = _mock_llm_reply(monkeypatch, json.dumps({"rules": []}))
    extract_result = compliance_service.extract_rules_from_tender(
        db, extract_project, None
    )
    assert extract_result["extract_mode"] == "llm"
    assert len(extract_calls) == 1
    system_prompt = extract_calls[0]["body"]["messages"][0]["content"]
    assert system_prompt.startswith(custom_extract)
    # 用户自定义 Prompt 忘写格式说明时，仍自动补齐 JSON 格式约束
    assert "【输出格式约束】" in system_prompt

    # 逐条核验阶段使用 llm_review_prompt
    review_project = _make_project(db, "自定义核验提示词项目")
    company = _make_company(db, review_project)
    _add_page(
        db,
        review_project,
        company,
        "本公司已提供有效营业执照。",
        file_name="投标响应.pdf",
        page_index=1,
    )
    compliance_service.ensure_default_rules(db, review_project)
    compliance_service.create_rule(
        db,
        review_project,
        {
            "name": "营业执照核查",
            "category": "qualification",
            "check_kind": "llm_semantic",
            "keywords": ["营业执照"],
            "tender_requirement": "投标人须提供有效营业执照。",
        },
    )
    review_calls = _mock_llm_reply(
        monkeypatch,
        json.dumps(
            {
                "status": "pass",
                "summary": "已提供营业执照",
                "reason": "片段明确响应。",
                "page_index": 1,
                "quote": "本公司已提供有效营业执照。",
            },
            ensure_ascii=False,
        ),
    )
    compliance_service.run_compliance_check(db, review_project, None)
    assert len(review_calls) == 1
    review_system = review_calls[0]["body"]["messages"][0]["content"]
    assert review_system.startswith(custom_review)
    assert "【输出格式约束】" in review_system


def test_blank_llm_prompts_fall_back_to_system_defaults(db, monkeypatch):
    # 留空保存时，规则层自动回退系统默认 Prompt
    _set_llm_prompts(db, "   ", "")
    config = rule_service.active_llm_config(db)
    assert config["llm_extract_prompt"] == rule_service.DEFAULT_LLM_EXTRACT_PROMPT
    assert config["llm_review_prompt"] == rule_service.DEFAULT_LLM_REVIEW_PROMPT
    assert (
        compliance_service.DEFAULT_LLM_EXTRACT_PROMPT
        == rule_service.DEFAULT_LLM_EXTRACT_PROMPT
    )
    assert (
        compliance_service.DEFAULT_LLM_REVIEW_PROMPT
        == rule_service.DEFAULT_LLM_REVIEW_PROMPT
    )

    project = _make_project(db, "默认提示词回退项目")
    _add_page(
        db,
        project,
        None,
        "★ 投标人须提供有效营业执照。",
        kind="tender",
        file_name="招标文件-默认.pdf",
    )
    calls = _mock_llm_reply(monkeypatch, json.dumps({"rules": []}))
    compliance_service.extract_rules_from_tender(db, project, None)
    assert len(calls) == 1
    system_prompt = calls[0]["body"]["messages"][0]["content"]
    assert system_prompt.startswith(rule_service.DEFAULT_LLM_EXTRACT_PROMPT)
    assert "【输出格式约束】" in system_prompt

    # 执行层兜底：即使传入空字符串也回退默认核验 Prompt
    review_project = _make_project(db, "默认核验提示词回退项目")
    company = _make_company(db, review_project)
    _add_page(
        db,
        review_project,
        company,
        "本公司已提供有效营业执照。",
        file_name="投标响应.pdf",
        page_index=1,
    )
    compliance_service.ensure_default_rules(db, review_project)
    compliance_service.create_rule(
        db,
        review_project,
        {
            "name": "营业执照核查",
            "category": "qualification",
            "check_kind": "llm_semantic",
            "keywords": ["营业执照"],
            "tender_requirement": "投标人须提供有效营业执照。",
        },
    )
    review_calls = _mock_llm_reply(
        monkeypatch,
        json.dumps(
            {
                "status": "warn",
                "summary": "待核实",
                "reason": "片段信息不全。",
                "page_index": 1,
                "quote": "",
            },
            ensure_ascii=False,
        ),
    )
    compliance_service.run_compliance_check(db, review_project, None)
    review_system = review_calls[0]["body"]["messages"][0]["content"]
    assert review_system.startswith(rule_service.DEFAULT_LLM_REVIEW_PROMPT)
    assert "不得仅因片段未提及就直接判 fail" in review_system
    assert "【输出格式约束】" in review_system
