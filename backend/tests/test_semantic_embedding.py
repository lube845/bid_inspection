"""外部 HTTP Embedding / 语义查重（A1 & A2）测试。

重点覆盖：
- OpenAI 兼容 /v1/embeddings 协议、分批、鉴权与按 index 排序；
- 余弦相似度计算、min_score / top_k 过滤；
- 语义规则维度的敏感字段脱敏与生效配置合并；
- 管理员连通性测试接口的成功 / 失败与审计；
- 分析链路生成 semantic_similarity 证据，以及外部接口异常时的安全降级。
"""

from __future__ import annotations

import json
import urllib.error
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.analysis.text_similarity import build_semantic_evidences
from app.main import app
from app.models import AnalysisTask, AnalysisTaskLog, AuditLog, ComparisonEvidence
from app.seed import seed_demo
from app.services import rule_service, semantic


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _login(client, username="admin", password="admin123"):
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# --- HttpEmbeddingProvider -------------------------------------------------


def test_http_embedding_provider_posts_openai_payload_and_sorts_by_index(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        # 故意打乱 index，验证按 index 排序而不是按响应顺序
        return _FakeResponse(
            {
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0]},
                    {"index": 0, "embedding": [1.0, 0.0]},
                ]
            }
        )

    monkeypatch.setattr(semantic.urllib.request, "urlopen", fake_urlopen)
    provider = semantic.HttpEmbeddingProvider(
        "http://embedding.internal:8080/v1/embeddings",
        model="bge-m3",
        api_key="secret-token",
        timeout=7,
    )
    vectors = provider.embed(["第一段", "第二段"])

    assert vectors == [[1.0, 0.0], [0.0, 1.0]]
    assert provider.dimensions() == 2
    request = captured["request"]
    assert captured["timeout"] == 7
    assert request.get_header("Authorization") == "Bearer secret-token"
    body = json.loads(request.data.decode("utf-8"))
    assert body == {"model": "bge-m3", "input": ["第一段", "第二段"]}


def test_http_embedding_provider_batches_requests(monkeypatch):
    batch_sizes = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        batch_sizes.append(len(body["input"]))
        return _FakeResponse(
            {
                "data": [
                    {"index": index, "embedding": [float(index), 1.0]}
                    for index in range(len(body["input"]))
                ]
            }
        )

    monkeypatch.setattr(semantic.urllib.request, "urlopen", fake_urlopen)
    provider = semantic.HttpEmbeddingProvider(
        "http://embedding.internal/v1/embeddings", batch_size=32
    )
    vectors = provider.embed([f"文本-{index}" for index in range(40)])

    assert len(vectors) == 40
    assert batch_sizes == [32, 8]


def test_http_embedding_provider_rejects_invalid_config():
    with pytest.raises(semantic.EmbeddingError):
        semantic.HttpEmbeddingProvider("")
    with pytest.raises(semantic.EmbeddingError):
        semantic.HttpEmbeddingProvider("embedding.internal/v1/embeddings")


# --- EmbeddingSemanticProvider ---------------------------------------------


class _FixedEmbedding(semantic.EmbeddingProvider):
    name = "测试向量"

    def __init__(self, mapping: dict[str, list[float]]):
        self.mapping = mapping

    def embed(self, texts):
        return [self.mapping[text] for text in texts]


def _fragment(fragment_id: str, text: str, company_id: str = "c1"):
    return semantic.SemanticFragment(
        text=text,
        fragment_id=fragment_id,
        company_id=company_id,
        source={
            "company_id": company_id,
            "company_name": "甲公司" if company_id == "c1" else "乙公司",
            "file_id": "f1",
            "file_name": "标书.pdf",
            "page_index": 1,
            "block_id": fragment_id,
            "snippet": text,
        },
    )


def test_embedding_semantic_provider_cosine_threshold_and_top_k():
    provider = semantic.EmbeddingSemanticProvider(
        _FixedEmbedding(
            {
                "a0": [1.0, 0.0],
                "a1": [0.0, 1.0],
                "a2": [0.6, 0.8],
                "b0": [1.0, 0.0],
                "b1": [0.8, 0.6],
                "b2": [0.0, 1.0],
            }
        ),
        min_score=0.9,
        top_k=3,
    )
    fragments_a = [
        _fragment("a0", "a0"),
        _fragment("a1", "a1"),
        _fragment("a2", "a2"),
    ]
    fragments_b = [
        _fragment("b0", "b0", "c2"),
        _fragment("b1", "b1", "c2"),
        _fragment("b2", "b2", "c2"),
    ]

    matches = provider.match(fragments_a, fragments_b)

    # 0.9 阈值下只剩 (a0,b0)=1.0、(a1,b2)=1.0、(a2,b1)=0.96
    assert [round(match.score, 2) for match in matches] == [1.0, 1.0, 0.96]
    assert matches[0].source_a["block_id"] == "a0"
    assert matches[0].source_b["block_id"] == "b0"
    assert matches[0].reason == "语义向量余弦相似度 100.0%"
    assert matches[0].metadata["semantic_dimensions"] == 2

    limited = provider.match(fragments_a, fragments_b, top_k=2)
    assert len(limited) == 2

    disabled = semantic.EmbeddingSemanticProvider(
        _FixedEmbedding({"a0": [1.0, 0.0], "b0": [0.0, 1.0]}),
        min_score=0.9,
    )
    assert disabled.match([_fragment("a0", "a0")], [_fragment("b0", "b0", "c2")]) == []


def test_embedding_semantic_provider_is_registered_under_both_names():
    names = set(semantic.registered_semantic_providers())
    assert {"http", "openai_compatible"} <= names
    for name in ("http", "openai_compatible"):
        provider = semantic.build_semantic_provider(
            {
                "semantic_enabled": True,
                "semantic_provider": name,
                "semantic_endpoint": "http://embedding.internal/v1/embeddings",
                "semantic_model": "bge-m3",
                "semantic_api_key": "k",
                "semantic_min_score": 0.8,
                "semantic_top_k": 5,
                "semantic_timeout_seconds": 12,
            }
        )
        assert isinstance(provider, semantic.EmbeddingSemanticProvider)
        assert provider.min_score == 0.8
        assert provider.top_k == 5
        assert provider.endpoint.endswith("/v1/embeddings")


# --- 规则维度 / 脱敏 --------------------------------------------------------


def test_semantic_rule_dimension_masks_api_key(db):
    rule_service.ensure_initial_version(db)
    db.commit()
    record = rule_service.create_version(
        db,
        "semantic",
        {
            "semantic_enabled": True,
            "semantic_provider": "http",
            "semantic_endpoint": "http://embedding.internal/v1/embeddings",
            "semantic_model": "bge-m3",
            "semantic_api_key": "sk-real-secret",
            "semantic_min_score": 0.9,
            "semantic_top_k": 8,
            "semantic_timeout_seconds": 20,
        },
        "启用外部 Embedding 语义查重",
        activate=True,
    )
    db.commit()

    payload = rule_service.version_payload(record)
    assert payload["dimension"] == "semantic"
    assert payload["dimension_label"] == "语义查重"
    assert payload["params"]["semantic_api_key"] == rule_service.SECRET_MASK
    assert payload["has_secrets"] is True
    assert "sk-real-secret" not in json.dumps(payload, ensure_ascii=False, default=str)

    # 内部生效配置拿真实值；空字符串回落环境变量默认值
    config = rule_service.active_semantic_config(db)
    assert config["semantic_api_key"] == "sk-real-secret"
    assert config["semantic_model"] == "bge-m3"
    assert config["semantic_top_k"] == 8


def test_semantic_dimension_is_excluded_from_analysis_snapshot(db):
    rule_service.ensure_initial_version(db)
    db.commit()
    snapshot = rule_service.active_snapshot(db)
    assert "semantic" not in snapshot
    assert "text" in snapshot


def test_semantic_rule_rejects_invalid_params(db):
    rule_service.ensure_initial_version(db)
    db.commit()
    for params in (
        {"semantic_min_score": 1.5},
        {"semantic_top_k": 0},
        {"semantic_timeout_seconds": 0},
        {"semantic_provider": "unknown"},
        {
            "semantic_enabled": True,
            "semantic_provider": "http",
            "semantic_endpoint": "",
        },
    ):
        with pytest.raises(rule_service.RuleError):
            rule_service.create_version(db, "semantic", params, "非法参数")


# --- 连通性测试接口 ---------------------------------------------------------


def test_semantic_test_endpoint_success_writes_audit(db, monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        return _FakeResponse(
            {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]}
        )

    monkeypatch.setattr(semantic.urllib.request, "urlopen", fake_urlopen)
    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            "/api/v1/system/semantic/test",
            json={
                "endpoint": "http://embedding.internal/v1/embeddings",
                "model": "bge-m3",
                "api_key": "sk-test",
            },
            headers=headers,
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload == {
        "ok": True,
        "model": "bge-m3",
        "dimensions": 4,
        "message": "Embedding 接口连通正常（向量维度 4）",
    }
    body = json.loads(captured["request"].data.decode("utf-8"))
    assert body == {"model": "bge-m3", "input": ["标书语义连通性测试"]}

    audits = list(db.scalars(select(AuditLog)))
    assert any(
        entry.entity_id == "semantic"
        and (entry.payload or {}).get("action") == "semantic_connection_test"
        and (entry.payload or {}).get("result") == "success"
        for entry in audits
    )


def test_semantic_test_endpoint_failure_returns_400_and_audits(db, monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(semantic.urllib.request, "urlopen", fake_urlopen)
    with TestClient(app) as client:
        headers = _login(client)
        response = client.post(
            "/api/v1/system/semantic/test",
            json={"endpoint": "http://embedding.internal/v1/embeddings"},
            headers=headers,
        )

    assert response.status_code == 400
    assert "语义 Embedding 接口连通性检测失败" in response.json()["detail"]

    audits = list(db.scalars(select(AuditLog)))
    assert any(
        entry.entity_id == "semantic"
        and (entry.payload or {}).get("action") == "semantic_connection_test"
        and (entry.payload or {}).get("result") == "failed"
        for entry in audits
    )


# --- 证据生成 / 分析链路 ----------------------------------------------------


class _TextMatchStub:
    def __init__(self, blocks_a: list[str], blocks_b: list[str]):
        self.chunk_a = SimpleNamespace(block_ids=blocks_a)
        self.chunk_b = SimpleNamespace(block_ids=blocks_b)


def _semantic_match(block_a: str, block_b: str, score: float = 0.91):
    fragment_a = _fragment(block_a, f"甲侧文本 {block_a}", "c1")
    fragment_b = _fragment(block_b, f"乙侧文本 {block_b}", "c2")
    return semantic.SemanticMatch(
        score=score,
        source_a=fragment_a.source,
        source_b=fragment_b.source,
        reason=f"语义向量余弦相似度 {score * 100:.1f}%",
        text_a=fragment_a.text,
        text_b=fragment_b.text,
        fragment_a=fragment_a,
        fragment_b=fragment_b,
    )


def test_build_semantic_evidences_skips_character_level_block_pairs():
    matches = [
        _semantic_match("b1", "b2"),  # 已被字符级命中 -> 跳过
        _semantic_match("b3", "b4", 0.88),
    ]
    text_matches = [_TextMatchStub(["b1"], ["b2"])]

    drafts = build_semantic_evidences(matches, text_matches)

    assert len(drafts) == 1
    draft = drafts[0]
    assert draft.evidence_type == "text"
    assert draft.subtype == "semantic_similarity"
    assert draft.evidence_data["semantic_score"] == 0.88
    assert draft.evidence_data["local_similarity_percent"] == 88.0
    assert draft.evidence_data["matched_text"].startswith("甲侧文本")
    assert draft.evidence_data["block_a_id"] == "b3"
    assert draft.source_a["block_id"] == "b3"
    assert draft.source_b["block_id"] == "b4"


class _LastFragmentProvider(semantic.SemanticProvider):
    name = "测试语义召回"

    def match(self, fragments_a, fragments_b, *, top_k=20):
        if not fragments_a or not fragments_b:
            return []
        fragment_a = fragments_a[-1]
        fragment_b = fragments_b[-1]
        return [
            semantic.SemanticMatch(
                score=0.93,
                source_a=fragment_a.source,
                source_b=fragment_b.source,
                reason="语义向量余弦相似度 93.0%",
                text_a=fragment_a.text,
                text_b=fragment_b.text,
                fragment_a=fragment_a,
                fragment_b=fragment_b,
            )
        ]


class _ExplodingProvider(semantic.SemanticProvider):
    name = "测试语义异常"

    def match(self, fragments_a, fragments_b, *, top_k=20):
        raise semantic.EmbeddingError("connection refused")


def _enable_semantic_for_analysis(monkeypatch, provider_name: str):
    monkeypatch.setattr(
        rule_service,
        "active_semantic_config",
        lambda _db: {
            "semantic_enabled": True,
            "semantic_provider": provider_name,
            "semantic_endpoint": "http://embedding.internal/v1/embeddings",
            "semantic_model": "bge-m3",
            "semantic_api_key": "sk-test",
            "semantic_min_score": 0.85,
            "semantic_top_k": 20,
            "semantic_timeout_seconds": 5,
        },
    )


def test_analysis_pipeline_persists_semantic_similarity_evidence(db, monkeypatch):
    semantic.register_semantic_provider(
        "analysis-semantic-test", lambda _config: _LastFragmentProvider()
    )
    _enable_semantic_for_analysis(monkeypatch, "analysis-semantic-test")

    seed_demo(db)

    evidences = list(
        db.scalars(
            select(ComparisonEvidence).where(
                ComparisonEvidence.evidence_subtype == "semantic_similarity"
            )
        )
    )
    assert evidences
    evidence = evidences[0]
    assert evidence.evidence_type == "text"
    assert evidence.source_a["file_id"]
    assert evidence.source_a["page_index"] >= 1
    assert evidence.evidence_data["semantic_score"] >= 0.85
    assert "语义向量余弦相似度" in evidence.evidence_data["semantic_reason"]
    assert evidence.evidence_data["local_similarity_percent"] >= 85
    assert evidence.evidence_data["matched_text"]
    assert evidence.evidence_data["matched_text_b"]


def test_analysis_semantic_failure_degrades_without_failing_task(db, monkeypatch):
    semantic.register_semantic_provider(
        "analysis-semantic-boom", lambda _config: _ExplodingProvider()
    )
    _enable_semantic_for_analysis(monkeypatch, "analysis-semantic-boom")

    seed_demo(db)

    task = db.scalars(select(AnalysisTask)).first()
    assert task is not None
    # 外部接口异常只告警，任务本身仍应完成（或部分完成），不能整体失败
    assert task.status != "failed"
    messages = [
        row.message
        for row in db.scalars(
            select(AnalysisTaskLog).where(AnalysisTaskLog.task_id == task.id)
        )
    ]
    assert any("语义召回失败" in message for message in messages)
    # 没有伪造语义证据
    evidences = list(
        db.scalars(
            select(ComparisonEvidence).where(
                ComparisonEvidence.evidence_subtype == "semantic_similarity"
            )
        )
    )
    assert evidences == []
