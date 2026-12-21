"""轻量 OpenAI 兼容大模型（LLM）客户端。

只依赖 Python 标准库 ``urllib.request`` / ``urllib.error`` / ``json``，不引入
任何第三方 SDK。默认不启用；通过规则配置或 ``LLM_*`` 环境变量选择 HTTP
端点与模型。日志与异常信息绝不输出 API Key。
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request

from app.core.config import settings

logger = logging.getLogger(__name__)


class LLMError(Exception):
    """大模型接口的配置 / 网络 / 协议 / 解析错误。"""


class HttpLLMProvider:
    """OpenAI 兼容 Chat Completions HTTP 客户端。

    请求格式::

        POST <LLM_ENDPOINT>
        Authorization: Bearer <LLM_API_KEY>        # 配置了密钥时
        {"model": "<LLM_MODEL>", "messages": [...], "max_tokens": ..., "temperature": ...}

    兼容端点示例：SiliconFlow、DeepSeek、行内 Ollama 等。
    """

    name = "OpenAI 兼容大模型"

    def __init__(
        self,
        endpoint: str,
        *,
        model: str = "",
        api_key: str = "",
        timeout: int = 60,
        temperature: float = 0.1,
    ):
        endpoint = (endpoint or "").strip()
        if not endpoint:
            raise LLMError("大模型需要配置 LLM_ENDPOINT")
        if not endpoint.lower().startswith(("http://", "https://")):
            raise LLMError("LLM_ENDPOINT 必须是 http(s) 地址")
        self.endpoint = endpoint
        self.model = (model or "").strip()
        self.api_key = (api_key or "").strip()
        try:
            self.timeout = max(1, int(timeout or 60))
        except (TypeError, ValueError) as exc:
            raise LLMError("LLM_TIMEOUT_SECONDS 必须是数值") from exc
        try:
            self.temperature = float(temperature if temperature is not None else 0.1)
        except (TypeError, ValueError) as exc:
            raise LLMError("LLM_TEMPERATURE 必须是数值") from exc

    def _redact(self, text: str) -> str:
        """避免密钥出现在异常信息或日志中。"""
        message = str(text)
        if self.api_key:
            message = message.replace(self.api_key, "***")
        return message

    def chat(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 2048,
        temperature: float | None = None,
        json_mode: bool = False,
    ) -> str:
        """发送一次 Chat Completions 请求并返回助手文本。"""
        if not self.model:
            raise LLMError("大模型需要配置 LLM_MODEL")
        payload: dict = {
            "model": self.model,
            "messages": list(messages or []),
            "max_tokens": int(max_tokens or 2048),
            "temperature": self.temperature if temperature is None else float(temperature),
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "ignore")[:300]
            except Exception:  # noqa: BLE001 - 仅用于错误说明
                detail = ""
            raise LLMError(
                self._redact(
                    f"大模型接口返回 HTTP {exc.code}：{detail or exc.reason}"
                )
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(
                self._redact(f"大模型接口网络请求失败：{exc}")
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 兜底为统一 LLMError
            raise LLMError(self._redact(f"大模型接口调用失败：{exc}")) from exc

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMError("大模型接口返回内容不是合法 JSON") from exc
        return self._extract_content(data)

    @staticmethod
    def _extract_content(data) -> str:
        if not isinstance(data, dict):
            raise LLMError("大模型接口响应格式不正确")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError("大模型接口响应缺少 choices")
        first = choices[0]
        if not isinstance(first, dict):
            raise LLMError("大模型接口响应 choice 格式不正确")
        message = first.get("message")
        if not isinstance(message, dict):
            raise LLMError("大模型接口响应缺少 message")
        content = message.get("content")
        if isinstance(content, list):
            # 少数兼容端点以分段数组返回文本
            parts = []
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item, str):
                    parts.append(item)
            content = "".join(parts)
        if not isinstance(content, str):
            raise LLMError("大模型接口响应缺少 choices[0].message.content")
        return content

    def chat_json(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 2048,
        temperature: float | None = None,
    ) -> dict | list:
        """调用大模型并解析 JSON 对象或数组。"""
        content = self.chat(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=True,
        )
        try:
            parsed = _parse_json_content(content)
        except LLMError as exc:
            raise LLMError(self._redact(str(exc))) from exc
        if not isinstance(parsed, (dict, list)):
            raise LLMError("大模型返回的 JSON 不是对象或数组")
        return parsed


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


def _parse_json_content(content: str):
    raw = str(content or "").strip()
    if not raw:
        raise LLMError("大模型返回内容为空")
    candidates: list[str] = [raw]

    for match in _FENCE_RE.finditer(raw):
        inner = match.group(1).strip()
        if inner:
            candidates.append(inner)

    # 剥离前后非 JSON 文本：优先按首个 { / [ 到最后一个 } / ] 截取
    for opener, closer in (("{", "}"), ("[", "]")):
        start = raw.find(opener)
        end = raw.rfind(closer)
        if start >= 0 and end > start:
            candidates.append(raw[start : end + 1])

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc
            continue
    preview = re.sub(r"\s+", " ", raw)[:120]
    raise LLMError(f"大模型返回内容无法解析为 JSON：{preview}") from last_error


def _config_value(config: dict | None, key: str, default):
    value = config.get(key) if config else None
    return default if value is None or value == "" else value


def build_llm_provider(config: dict | None = None) -> HttpLLMProvider | None:
    """按配置构造大模型客户端。

    未启用、provider 为 none、或 endpoint/model 无效时返回 None；调用方据此
    自动降级为确定性规则，绝不因 LLM 配置问题阻断主流程。
    """
    config = config or {}
    enabled = _config_value(config, "llm_enabled", settings.llm_enabled)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return None

    provider = str(
        _config_value(config, "llm_provider", settings.llm_provider) or ""
    ).strip().lower().replace("-", "_")
    if provider in {"", "none", "null"}:
        return None
    if provider not in {"http", "openai_compatible"}:
        logger.warning("未知的大模型调用方式 %s，已停用", provider)
        return None

    endpoint = str(
        _config_value(config, "llm_endpoint", settings.llm_endpoint) or ""
    ).strip()
    model = str(_config_value(config, "llm_model", settings.llm_model) or "").strip()
    if not endpoint or not model:
        return None
    api_key = str(
        _config_value(config, "llm_api_key", settings.llm_api_key) or ""
    ).strip()
    timeout = _config_value(
        config, "llm_timeout_seconds", settings.llm_timeout_seconds
    )
    temperature = _config_value(
        config, "llm_temperature", settings.llm_temperature
    )
    try:
        return HttpLLMProvider(
            endpoint,
            model=model,
            api_key=api_key,
            timeout=int(timeout),
            temperature=float(temperature),
        )
    except (LLMError, TypeError, ValueError) as exc:
        logger.warning("构造大模型客户端失败，已停用：%s", exc)
        return None
