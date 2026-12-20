"""PaperLocale 翻译 Provider。

每个 Provider 只负责结构化片段翻译，不允许绕过内容门禁或直接渲染 PDF。
"""

from .antigravity_local import AntigravityLocalProvider
from .base import Segment, Translation, TranslationContext, TranslationProvider
from .codex_local import REASONING_EFFORTS, CodexLocalProvider
from .gemini_api import GeminiAPIProvider
from .openai_api import OpenAIAPIProvider
from .openai_compatible import OpenAICompatibleProvider
from .qwen_mt import QwenMTProvider

__all__ = [
    "REASONING_EFFORTS",
    "AntigravityLocalProvider",
    "CodexLocalProvider",
    "GeminiAPIProvider",
    "OpenAICompatibleProvider",
    "OpenAIAPIProvider",
    "QwenMTProvider",
    "Segment",
    "Translation",
    "TranslationContext",
    "TranslationProvider",
]
