"""语义/向量与通用 OCR 扩展接口（A1 & A2）。

重点验证：
- 默认未启用时零副作用、零网络请求；
- 注册表与工厂能构造实现；
- 外部 OCR 容器协议的请求/响应与失败降级；
- 不引入任何本地重依赖。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse

import pytest

from app.analysis.sources import BlockRef
from app.analysis.text_similarity import supplement_semantic_matches
from app.services import ocr, semantic


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _block(
    text: str, company_id: str = "c1", block_type: str = "paragraph"
) -> BlockRef:
    return BlockRef(
        company_id=company_id,
        company_name="甲公司" if company_id == "c1" else "乙公司",
        file_id="f1",
        file_name="标书.pdf",
        file_type="pdf",
        file_version=1,
        page_index=1,
        printed_page_number=None,
        block_id="b1",
        block_index=0,
        content=text,
        normalized=text,
        block_type=block_type,
    )


# --- 语义接口 ---------------------------------------------------------------


class _RecordingProvider(semantic.SemanticProvider):
    name = "测试语义"

    def __init__(self):
        super().__init__()
        self.calls = 0

    def match(self, fragments_a, fragments_b, *, top_k: int = 20):
        self.calls += 1
        return [
            semantic.SemanticMatch(
                score=0.91,
                source_a=fragments_a[0].source,
                source_b=fragments_b[0].source,
                reason="测试向量余弦相似",
                text_a=fragments_a[0].text,
                text_b=fragments_b[0].text,
                fragment_a=fragments_a[0],
                fragment_b=fragments_b[0],
            )
        ]


def test_semantic_is_disabled_by_default_and_has_no_side_effects(monkeypatch):
    provider = semantic.build_semantic_provider(None)
    assert isinstance(provider, semantic.NullSemanticProvider)
    assert provider.match([], []) == []

    # 默认关闭时，连 provider 工厂都不应被调用
    def _explode(*args, **kwargs):
        raise AssertionError("默认关闭时不应构造语义提供方")

    monkeypatch.setattr(semantic, "build_semantic_provider", _explode)
    assert supplement_semantic_matches([_block("甲")], [_block("乙")], enabled=False) == []


def test_semantic_registry_and_factory():
    semantic.register_semantic_provider(
        "unit-test", lambda config: _RecordingProvider()
    )
    provider = semantic.build_semantic_provider(
        {"semantic_enabled": True, "semantic_provider": "unit-test"}
    )
    assert isinstance(provider, _RecordingProvider)
    assert "unit_test" in semantic.registered_semantic_providers()


def test_unknown_semantic_provider_falls_back_to_null():
    provider = semantic.build_semantic_provider(
        {"semantic_enabled": True, "semantic_provider": "not-registered"}
    )
    assert isinstance(provider, semantic.NullSemanticProvider)


def test_semantic_supplement_returns_explainable_matches():
    provider = _RecordingProvider()
    text = "技术方案正文：本方案涵盖系统架构设计、实施计划、质量保障与运维服务等完整内容。"
    matches = supplement_semantic_matches(
        [_block(text)],
        [_block(text, "c2")],
        provider=provider,
        enabled=True,
    )
    assert provider.calls == 1
    assert len(matches) == 1
    match = matches[0]
    assert match.score == 0.91
    assert match.reason
    assert match.source_a["file_name"] == "标书.pdf"
    assert match.source_b["company_name"] == "乙公司"
    assert match.as_evidence_data()["semantic_score"] == 0.91


def test_semantic_supplement_filters_headings_and_short_fragments():
    """短标题/过短正文不能占用语义召回 top_k（实测 12 字标题被当成查重证据）。"""
    provider = _RecordingProvider()
    heading = _block("二、售后服务与应急响应承诺", block_type="heading")
    long_heading = _block(
        "二、售后服务与应急响应承诺及质保期维护故障处理专项说明", block_type="heading"
    )
    short_body = _block("质保期维护")
    matches = supplement_semantic_matches(
        [heading, long_heading, short_body],
        [_block("二、质保期维护与故障处理承诺", "c2", block_type="heading")],
        provider=provider,
        enabled=True,
    )
    assert matches == []
    assert provider.calls == 0

    # 正文达到默认 30 字才参与召回；提高 min_chars 时同样生效
    body = _block("二、质保期维护与故障处理承诺。我方提供全天候响应服务，确保故障及时处理。")
    matches = supplement_semantic_matches(
        [heading, short_body, body],
        [heading, body],
        provider=provider,
        enabled=True,
        min_chars=30,
    )
    assert provider.calls == 1
    assert len(matches) == 1
    assert matches[0].fragment_a.fragment_id == "b1"
    assert len(matches[0].fragment_a.text) >= 30

    provider_strict = _RecordingProvider()
    assert (
        supplement_semantic_matches(
            [body],
            [body],
            provider=provider_strict,
            enabled=True,
            min_chars=len(body.content) + 1,
        )
        == []
    )
    assert provider_strict.calls == 0


# --- 通用 OCR ---------------------------------------------------------------


def test_ocr_provider_registry_contains_baidu_and_http():
    assert {"baidu", "http"} <= set(ocr.registered_ocr_providers())


def test_http_ocr_requires_endpoint():
    provider = ocr.build_ocr_provider(
        {"ocr_enabled": True, "ocr_provider": "http", "ocr_endpoint": ""}
    )
    assert isinstance(provider, ocr.NoopOCRProvider)


def test_http_ocr_provider_is_built_from_config():
    provider = ocr.build_ocr_provider(
        {
            "ocr_enabled": True,
            "ocr_provider": "http",
            "ocr_endpoint": "http://ocr.internal:9000/recognize",
            "ocr_api_token": "token-123",
            "ocr_timeout_seconds": 15,
        }
    )
    assert isinstance(provider, ocr.HttpOCRProvider)
    assert provider.endpoint.endswith("/recognize")
    assert provider.api_token == "token-123"


def test_http_ocr_posts_file_and_parses_pages(monkeypatch, tmp_path):
    path = tmp_path / "清单.pdf"
    path.write_bytes(b"%PDF-1.4 fake")
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse({"pages": {"1": "第一页文字", "2": "第二页文字"}})

    monkeypatch.setattr(ocr.urllib.request, "urlopen", fake_urlopen)
    provider = ocr.HttpOCRProvider(
        "http://ocr.internal:9000/recognize", api_token="secret-token", timeout=12
    )
    results = provider.extract_pages(path, [1, 2])

    assert results == {1: "第一页文字", 2: "第二页文字"}
    request = captured["request"]
    assert captured["timeout"] == 12
    assert request.get_header("Authorization") == "Bearer secret-token"
    body = json.loads(request.data.decode("utf-8"))
    assert body["file_name"] == "清单.pdf"
    assert body["page_indexes"] == [1, 2]
    assert body["file_base64"]


def test_http_ocr_parses_baidu_style_words(monkeypatch, tmp_path):
    path = tmp_path / "scan.png"
    path.write_bytes(b"\x89PNG fake")

    def fake_urlopen(request, timeout=None):
        return _FakeResponse({"words_result": [{"words": "第一行"}, {"words": "第二行"}]})

    monkeypatch.setattr(ocr.urllib.request, "urlopen", fake_urlopen)
    provider = ocr.HttpOCRProvider("http://ocr.internal/recognize")
    assert provider.extract_text(path, 1) == "第一行\n第二行"


def test_http_ocr_network_error_degrades_to_none(monkeypatch, tmp_path):
    path = tmp_path / "scan.png"
    path.write_bytes(b"\x89PNG fake")

    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(ocr.urllib.request, "urlopen", fake_urlopen)
    provider = ocr.HttpOCRProvider("http://ocr.internal/recognize")
    # 与百度实现一致：单页失败返回 None，由解析器标记为未识别
    assert provider.extract_text(path, 1) is None


def test_http_ocr_rejects_non_http_endpoint():
    with pytest.raises(ocr.OCRError):
        ocr.HttpOCRProvider("ocr.internal:9000")


def test_http_ocr_response_payload_is_json_url_safe(monkeypatch, tmp_path):
    """请求体是 JSON；base64 不应再被 urlencode（与百度表单协议区分）。"""
    path = tmp_path / "a.pdf"
    path.write_bytes(b"%PDF-1.4")
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["content_type"] = request.get_header("Content-type")
        seen["data"] = request.data
        return _FakeResponse({"text": "文字"})

    monkeypatch.setattr(ocr.urllib.request, "urlopen", fake_urlopen)
    provider = ocr.HttpOCRProvider("http://ocr.internal/recognize")
    assert provider.extract_text(path, 1) == "文字"
    assert seen["content_type"] == "application/json"
    # JSON 里的 base64 是原样字符串，不应出现 %2B 这类 urlencode 转义
    assert b"%2B" not in seen["data"]
    assert urllib.parse.unquote(seen["data"].decode()) == seen["data"].decode()
