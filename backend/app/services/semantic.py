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

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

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


# 内置名称 ``none`` 直接对应空实现，便于配置里显式书写。
register_semantic_provider("none", lambda _config: NullSemanticProvider())
