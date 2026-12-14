"""语义 / 向量召回扩展接口（A1 & A2）。

本模块只定义**稳定的契约**，默认实现不做任何事：

- :class:`EmbeddingProvider`：把文本转成向量；
- :class:`SemanticProvider`：在一批候选片段中召回语义相似片段，并给出
  可解释的 ``score`` / ``source_a`` / ``source_b`` / ``reason``；
- :class:`NullSemanticProvider`：默认空实现，保证未启用时零开销、零行为变化；
- 注册表 + :func:`build_semantic_provider`：按部署配置或规则快照构造实现。

刻意不引入 torch / transformers / sentence-transformers 等重依赖。需要语义
能力的部署方在**独立容器**里提供向量服务，然后注册一个只依赖标准库
（例如 ``urllib.request``）的实现即可。
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

import numpy as np

from app.core.config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SemanticFragment:
    """参与语义召回的一段文本及其原文定位信息。"""

    text: str
    source: dict = field(default_factory=dict)
    fragment_id: str | None = None
    company_id: str | None = None


@dataclass(frozen=True)
class SemanticMatch:
    """一条语义相似命中。

    ``source_a`` / ``source_b`` 必须与文本证据的 source 结构一致，直接复用
    ``BlockRef.source()`` 的字段（file_id / page_index / block_id / snippet 等），
    这样二阶段结果可以无缝进入现有证据展示与导出链路。
    """

    score: float
    source_a: dict
    source_b: dict
    reason: str = ""
    text_a: str = ""
    text_b: str = ""
    fragment_a: SemanticFragment | None = None
    fragment_b: SemanticFragment | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_evidence_data(self) -> dict:
        """转成证据 ``evidence_data`` 中的可解释字段。"""
        return {
            "semantic_score": round(float(self.score), 4),
            "semantic_reason": self.reason,
            "text_a": self.text_a,
            "text_b": self.text_b,
            "fragment_a": self.fragment_a.fragment_id if self.fragment_a else None,
            "fragment_b": self.fragment_b.fragment_id if self.fragment_b else None,
            **self.metadata,
        }


class EmbeddingProvider(ABC):
    """文本向量化接口。实现方自行决定批量大小、超时与缓存策略。"""

    name: str = "embedding"

    @abstractmethod
    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """返回与 ``texts`` 一一对应的向量列表。"""
        raise NotImplementedError

    def dimensions(self) -> int | None:
        """向量维度；未知时返回 None。"""
        return None

    def describe(self) -> str:
        return self.name


class NullEmbeddingProvider(EmbeddingProvider):
    name = "未启用向量化"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return []


class EmbeddingError(Exception):
    """外部 Embedding 接口的配置 / 网络 / 协议错误。"""


class HttpEmbeddingProvider(EmbeddingProvider):
    """OpenAI 兼容的 Embedding HTTP 客户端。

    本服务不加载任何本地向量模型，只把文本 POST 给部署方提供的外部服务：

        POST <SEMANTIC_ENDPOINT>
        Authorization: Bearer <SEMANTIC_API_KEY>        # 配置了密钥时
        {"model": "<SEMANTIC_MODEL>", "input": ["文本1", "文本2"]}

    响应遵循标准 OpenAI ``/v1/embeddings`` 协议::

        {"data": [{"index": 0, "embedding": [...]}, ...]}

    ``data`` 按 ``index`` 排序后与输入一一对应。请求按 ``batch_size`` 分批，
    单次调用受 ``timeout`` 控制；任何失败都抛 :class:`EmbeddingError`，由调用方
    决定降级方式，不在本层吞掉异常。
    """

    name = "外部 Embedding"

    def __init__(
        self,
        endpoint: str,
        *,
        model: str = "",
        api_key: str = "",
        timeout: int = 30,
        batch_size: int = 32,
    ):
        endpoint = (endpoint or "").strip()
        if not endpoint:
            raise EmbeddingError("语义查重需要配置 SEMANTIC_ENDPOINT")
        if not endpoint.lower().startswith(("http://", "https://")):
            raise EmbeddingError("SEMANTIC_ENDPOINT 必须是 http(s) 地址")
        self.endpoint = endpoint
        self.model = (model or "").strip()
        self.api_key = (api_key or "").strip()
        self.timeout = max(1, int(timeout or 30))
        self.batch_size = max(1, int(batch_size or 32))
        self._dimensions: int | None = None

    def dimensions(self) -> int | None:
        return self._dimensions

    def describe(self) -> str:
        if self.model:
            return f"{self.name}（{self.model}）"
        return self.name

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        items = [str(text or "") for text in texts]
        if not items:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(items), self.batch_size):
            vectors.extend(self._embed_batch(items[start : start + self.batch_size]))
        return vectors

    def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        body = {"model": self.model, "input": batch}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            raise EmbeddingError(
                f"Embedding 接口返回 HTTP {exc.code}：{detail or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise EmbeddingError(f"Embedding 接口网络请求失败：{exc}") from exc
        except json.JSONDecodeError as exc:
            raise EmbeddingError("Embedding 接口返回内容不是合法 JSON") from exc
        return self._parse_payload(payload, len(batch))

    def _parse_payload(self, payload: Any, expected: int) -> list[list[float]]:
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            raise EmbeddingError("Embedding 接口响应缺少 data 列表")
        if len(data) != expected:
            raise EmbeddingError(
                f"Embedding 接口返回 {len(data)} 条向量，与请求的 {expected} 条不一致"
            )
        ordered = sorted(
            enumerate(data),
            key=lambda item: (
                item[1].get("index", item[0]) if isinstance(item[1], dict) else item[0]
            ),
        )
        vectors: list[list[float]] = []
        for _, item in ordered:
            embedding = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(embedding, (list, tuple)) or not embedding:
                raise EmbeddingError("Embedding 接口返回的 embedding 为空或格式不正确")
            try:
                vector = [float(value) for value in embedding]
            except (TypeError, ValueError) as exc:
                raise EmbeddingError("Embedding 接口返回的向量包含非数值") from exc
            if self._dimensions is None:
                self._dimensions = len(vector)
            elif len(vector) != self._dimensions:
                raise EmbeddingError(
                    f"Embedding 向量维度不一致：{len(vector)} != {self._dimensions}"
                )
            vectors.append(vector)
        return vectors


class SemanticProvider(ABC):
    """语义相似召回接口。

    实现方接收两侧片段列表，返回按 ``score`` 降序排列的 :class:`SemanticMatch`。
    ``score`` 约定在 0~1，且必须能由 ``reason`` 解释（例如“向量余弦 0.86”
    或“关键词 + 向量综合 0.78”），不要把不可解释的黑盒分数直接写入证据。
    """

    name: str = "semantic"

    def __init__(
        self,
        embedding_provider: EmbeddingProvider | None = None,
        *,
        endpoint: str = "",
        timeout: int = 30,
    ):
        self.embedding_provider = embedding_provider
        self.endpoint = (endpoint or "").strip()
        self.timeout = max(1, int(timeout or 30))

    @abstractmethod
    def match(
        self,
        fragments_a: Sequence[SemanticFragment],
        fragments_b: Sequence[SemanticFragment],
        *,
        top_k: int = 20,
    ) -> list[SemanticMatch]:
        raise NotImplementedError

    def describe(self) -> str:
        return self.name


class NullSemanticProvider(SemanticProvider):
    """默认实现：永远返回空结果，不读取配置、不发起网络请求。"""

    name = "语义接口未启用"

    def match(
        self,
        fragments_a: Sequence[SemanticFragment],
        fragments_b: Sequence[SemanticFragment],
        *,
        top_k: int = 20,
    ) -> list[SemanticMatch]:
        return []


class EmbeddingSemanticProvider(SemanticProvider):
    """外部 Embedding 召回：L2 归一化后点积 = 余弦相似度。

    两侧片段批量向量化后计算 ``A · Bᵀ``，过滤低于 ``min_score`` 的命中并按
    分数降序截断到 ``top_k``。分数可解释（余弦相似度），直接写入证据。
    """

    name = "外部 Embedding 语义召回"

    def __init__(
        self,
        embedding_provider: EmbeddingProvider | None = None,
        *,
        endpoint: str = "",
        model: str = "",
        api_key: str = "",
        timeout: int = 30,
        min_score: float = 0.85,
        top_k: int = 20,
        batch_size: int = 32,
    ):
        super().__init__(embedding_provider, endpoint=endpoint, timeout=timeout)
        self.model = (model or "").strip()
        self.api_key = (api_key or "").strip()
        self.min_score = max(0.0, min(1.0, float(min_score)))
        self.top_k = max(1, int(top_k or 20))
        if self.embedding_provider is None:
            self.embedding_provider = HttpEmbeddingProvider(
                endpoint=endpoint,
                model=self.model,
                api_key=self.api_key,
                timeout=self.timeout,
                batch_size=batch_size,
            )

    def describe(self) -> str:
        if self.model:
            return f"{self.name}（{self.model}）"
        return self.name

    def match(
        self,
        fragments_a: Sequence[SemanticFragment],
        fragments_b: Sequence[SemanticFragment],
        *,
        top_k: int | None = 20,
    ) -> list[SemanticMatch]:
        if not fragments_a or not fragments_b:
            return []
        if self.embedding_provider is None:
            return []
        texts_a = [fragment.text for fragment in fragments_a]
        texts_b = [fragment.text for fragment in fragments_b]
        vectors_a = self.embedding_provider.embed(texts_a)
        vectors_b = self.embedding_provider.embed(texts_b)
        if len(vectors_a) != len(texts_a) or len(vectors_b) != len(texts_b):
            raise EmbeddingError("Embedding 返回的向量数量与输入片段数量不一致")
        if not vectors_a or not vectors_b:
            return []

        matrix_a = self._normalize(np.asarray(vectors_a, dtype=float))
        matrix_b = self._normalize(np.asarray(vectors_b, dtype=float))
        if matrix_a.shape[1] != matrix_b.shape[1]:
            raise EmbeddingError(
                f"两侧 Embedding 维度不一致：{matrix_a.shape[1]} != {matrix_b.shape[1]}"
            )
        similarities = matrix_a @ matrix_b.T

        limit = max(1, int(top_k or self.top_k))
        candidates: list[tuple[float, int, int]] = []
        for index_a, index_b in np.argwhere(similarities >= self.min_score):
            score = float(similarities[int(index_a), int(index_b)])
            candidates.append((score, int(index_a), int(index_b)))
        candidates.sort(key=lambda item: (-item[0], item[1], item[2]))

        matches: list[SemanticMatch] = []
        for score, index_a, index_b in candidates[:limit]:
            fragment_a = fragments_a[index_a]
            fragment_b = fragments_b[index_b]
            percent = round(score * 100, 1)
            matches.append(
                SemanticMatch(
                    score=score,
                    source_a=fragment_a.source,
                    source_b=fragment_b.source,
                    reason=f"语义向量余弦相似度 {percent}%",
                    text_a=fragment_a.text,
                    text_b=fragment_b.text,
                    fragment_a=fragment_a,
                    fragment_b=fragment_b,
                    metadata={
                        "semantic_model": self.model,
                        "semantic_provider": self.name,
                        "semantic_dimensions": int(matrix_a.shape[1]),
                    },
                )
            )
        return matches

    @staticmethod
    def _normalize(matrix: np.ndarray) -> np.ndarray:
        if matrix.ndim != 2 or matrix.size == 0:
            raise EmbeddingError("Embedding 向量矩阵为空或维度不正确")
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return matrix / norms


SemanticFactory = Callable[[dict], SemanticProvider]

_REGISTRY: dict[str, SemanticFactory] = {}


def _normalize_name(name: str) -> str:
    return (name or "").strip().lower().replace("-", "_")


def register_semantic_provider(name: str, factory: SemanticFactory) -> None:
    """注册一个语义提供方。

    名称统一按小写、``-`` 转 ``_`` 归一化；重复注册以最后一次为准，便于测试
    或部署方覆盖默认实现。
    """
    key = _normalize_name(name)
    if not key:
        raise ValueError("语义提供方名称不能为空")
    if not callable(factory):
        raise TypeError("语义提供方工厂必须可调用")
    _REGISTRY[key] = factory


def registered_semantic_providers() -> list[str]:
    return sorted(_REGISTRY)


def _config_value(config: dict, key: str, default):
    value = config.get(key) if config else None
    return default if value is None or value == "" else value


def build_semantic_provider(config: dict | None = None) -> SemanticProvider:
    """按配置构造语义提供方。

    ``config`` 可来自规则快照；缺省读取部署级环境变量。未启用、名称为
    ``none``、未注册或构造失败时统一退回 :class:`NullSemanticProvider`，
    分析流程不受影响。
    """
    config = config or {}
    enabled = _config_value(config, "semantic_enabled", settings.semantic_enabled)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return NullSemanticProvider()

    name = _normalize_name(
        str(_config_value(config, "semantic_provider", settings.semantic_provider))
    )
    if name in {"", "none", "null"}:
        return NullSemanticProvider()

    factory = _REGISTRY.get(name)
    if factory is None:
        logger.warning("语义提供方 %s 未注册，已退回空实现", name)
        return NullSemanticProvider()

    merged = {
        "semantic_enabled": True,
        "semantic_provider": name,
        "semantic_endpoint": _config_value(
            config, "semantic_endpoint", settings.semantic_endpoint
        ),
        "semantic_model": _config_value(
            config, "semantic_model", settings.semantic_model
        ),
        "semantic_api_key": _config_value(
            config, "semantic_api_key", settings.semantic_api_key
        ),
        "semantic_min_score": _config_value(
            config, "semantic_min_score", settings.semantic_min_score
        ),
        "semantic_top_k": _config_value(
            config, "semantic_top_k", settings.semantic_top_k
        ),
        "semantic_timeout_seconds": int(
            _config_value(
                config, "semantic_timeout_seconds", settings.semantic_timeout_seconds
            )
        ),
        **config,
    }
    try:
        provider = factory(merged)
    except Exception:  # noqa: BLE001 - 扩展实现失败不能拖垮主分析链路
        logger.exception("构造语义提供方 %s 失败，已退回空实现", name)
        return NullSemanticProvider()
    if not isinstance(provider, SemanticProvider):
        logger.warning("语义提供方 %s 未返回 SemanticProvider，已退回空实现", name)
        return NullSemanticProvider()
    return provider


def _build_embedding_semantic(config: dict) -> SemanticProvider:
    return EmbeddingSemanticProvider(
        endpoint=str(config.get("semantic_endpoint") or settings.semantic_endpoint or ""),
        model=str(config.get("semantic_model") or settings.semantic_model or ""),
        api_key=str(config.get("semantic_api_key") or settings.semantic_api_key or ""),
        timeout=int(
            config.get("semantic_timeout_seconds") or settings.semantic_timeout_seconds
        ),
        min_score=float(
            config.get("semantic_min_score") or settings.semantic_min_score
        ),
        top_k=int(config.get("semantic_top_k") or settings.semantic_top_k),
    )


# 两种名称指向同一个 OpenAI 兼容实现，便于部署方按习惯配置。
register_semantic_provider("http", _build_embedding_semantic)
register_semantic_provider("openai_compatible", _build_embedding_semantic)
# 内置名称 ``none`` 直接对应空实现，便于配置里显式书写。
register_semantic_provider("none", lambda _config: NullSemanticProvider())
