"""Official Google Gemini Developer API translation via GenerateContent."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

from .base import (
    Segment,
    Translation,
    TranslationContext,
    TranslationProvider,
    _keyed_request,
    _load_unique_json,
    _parse_keyed_response,
)
from .official_api import _official_api_opener

_API_HOST = "generativelanguage.googleapis.com"
_MAX_OUTPUT_TOKENS = 32768
_NON_TEXT_PART_DATA = {
    "inlineData", "fileData", "functionCall", "functionResponse", "executableCode",
    "codeExecutionResult", "toolCall", "toolResponse",
}
GEMINI_DEFAULT_MODEL = "gemini-4-hydrogen"


@dataclass(frozen=True)
class _GeminiModel:
    id: str
    label: str
    reasoning_efforts: tuple[str, ...]
    default_reasoning_effort: str


_STANDARD = ("low", "medium", "high")
_EXTENDED = (*_STANDARD, "xhigh")
_FLASH = ("minimal", *_STANDARD)
# 只编入 Google 已公开确认支持结构化文本和这些档位的稳定模型。
# https://aistudio.google.com/docs/thinking?generate-content=true#thinking-levels
# https://aistudio.google.com/docs/structured-output?generate-content=true#model-support
_MODELS = {model.id: model for model in (
    _GeminiModel(GEMINI_DEFAULT_MODEL, "Gemini 4 Hydrogen", _EXTENDED, "high"),
    _GeminiModel("gemini-4-neon", "Gemini 4 Neon", _EXTENDED, "high"),
    _GeminiModel("gemini-4-carbon", "Gemini 4 Carbon", _STANDARD, "medium"),
    _GeminiModel("gemini-helium", "Gemini Helium", ("minimal", *_EXTENDED), "high"),
    _GeminiModel("gemini-3.8-flash", "Gemini 3.8 Flash", _STANDARD, "medium"),
    _GeminiModel("gemini-3.6-flash", "Gemini 3.6 Flash", _FLASH, "medium"),
    _GeminiModel("gemini-3.5-flash-lite", "Gemini 3.5 Flash-Lite", _FLASH, "minimal"),
    _GeminiModel("gemini-3.1-flash-lite", "Gemini 3.1 Flash-Lite", _FLASH, "minimal"),
)}


def gemini_model_catalog() -> dict[str, object]:
    """同一个离线目录供 CLI 验证参数及桌面端显示，无需项目权限和密钥。"""
    return {
        "provider": "gemini-api",
        "default_model": GEMINI_DEFAULT_MODEL,
        "models": [asdict(model) for model in _MODELS.values()],
    }


def _gemini_http_error(status: int) -> RuntimeError:
    # Google 错误正文和响应头可能含用户文本或标识，仅显示状态和固定提示。
    if status in {401, 403}:
        guidance = "Check the Gemini API key and project permissions."
    elif status == 429:
        guidance = "Check API quota, billing, and rate limits before retrying."
    elif 300 <= status < 400:
        guidance = "Redirects from the official endpoint are not followed."
    elif status in {400, 404, 422}:
        guidance = "Check access to the selected Gemini model and reasoning effort."
    else:
        guidance = "Check Google Gemini API availability before retrying."
    return RuntimeError(f"Gemini API HTTP {status}. {guidance}")


def _gemini_output(payload: object) -> str:
    if not isinstance(payload, dict):
        raise ValueError("Gemini API returned an invalid response object")
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        raise ValueError("Gemini API blocked the request. No translation was accepted.")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict):
        raise ValueError("Gemini API did not return exactly one translation candidate")
    candidate = candidates[0]
    if candidate.get("finishReason") == "MAX_TOKENS":
        raise ValueError("Gemini API reached its output limit. Resume with a smaller batch using --max-segments or --max-characters.")
    if candidate.get("finishReason") != "STOP":
        raise ValueError("Gemini API translation did not finish. No translation was accepted.")
    content = candidate.get("content")
    if not isinstance(content, dict) or content.get("role", "model") != "model":
        raise ValueError("Gemini API candidate is missing model content")
    parts = content.get("parts")
    if not isinstance(parts, list):
        raise ValueError("Gemini API candidate is missing content parts")
    texts = []
    for part in parts:
        if not isinstance(part, dict) or not isinstance(part.get("thought", False), bool):
            raise ValueError("Gemini API returned an invalid content part")
        if part.get("thought") is True:
            continue
        if not isinstance(part.get("text"), str) or not _NON_TEXT_PART_DATA.isdisjoint(part):
            raise ValueError("Gemini API returned an unexpected non-text content part")
        texts.append(part["text"])
    text = "".join(texts)
    if not text.strip():
        raise ValueError("Gemini API returned no translation text")
    return text


class GeminiAPIProvider(TranslationProvider):
    # 与现有 API Provider 使用相同保守批次上限，避免深度思考后译文截断。
    max_batch_segments = 10
    max_batch_characters = 4000

    def __init__(
        self, *, api_key: str, model: str, reasoning_effort: str | None = None,
        timeout_seconds: int = 300,
    ) -> None:
        if model not in _MODELS:
            raise ValueError("gemini-api requires a model listed by paperlocale provider-models --provider gemini-api")
        if reasoning_effort is not None and reasoning_effort not in _MODELS[model].reasoning_efforts:
            choices = ", ".join(_MODELS[model].reasoning_efforts)
            raise ValueError(f"Gemini API reasoning efforts for {model}: {choices}")
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            raise ValueError("Gemini API key must be nonempty printable ASCII without whitespace")
        self._api_key = api_key
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.timeout_seconds = timeout_seconds
        self.endpoint = f"https://{_API_HOST}/v1beta/models/{model}:generateContent"

    def provenance(self) -> dict[str, object]:
        return {
            "provider": "gemini-api", "model": self.model, "endpoint": self.endpoint,
            "reasoning_effort": self.reasoning_effort,
        }

    def translate(self, segments: list[Segment], context: TranslationContext) -> list[Translation]:
        prompt, schema = _keyed_request(segments, context)
        config = {
            "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": schema}},
            # 预算含模型思考和译文，兼容 Carbon 非流式 REST 的 32,768 上限。
            "maxOutputTokens": _MAX_OUTPUT_TOKENS,
        }
        if self.reasoning_effort is not None:
            config["thinkingConfig"] = {"thinkingLevel": self.reasoning_effort.upper()}
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": config,
            # 关闭当前请求在 AI Studio 的项目日志，无需修改项目配置。
            "store": False,
        }
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"x-goog-api-key": self._api_key, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with _official_api_opener(_API_HOST).open(request, timeout=self.timeout_seconds) as response:
                payload = _load_unique_json(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            exc.close()
            raise _gemini_http_error(exc.code) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            # 请求可能已到服务器。网络错误不自动重发，以免同一批次重复计费。
            raise RuntimeError("Gemini API connection failed or timed out. Check the connection before resuming.") from None
        except ValueError:
            raise ValueError("Gemini API returned an invalid JSON response") from None
        text = _gemini_output(payload)
        try:
            return _parse_keyed_response(text, segments)
        except (ValueError, TypeError):
            # 重复键等错误可能回显模型生成的原文、译文或其他敏感内容。
            raise ValueError("Gemini API translation violates the keyed JSON schema") from None
