"""本地辅助进程与翻译 API 的凭据边界。"""

import os


def local_helper_environment() -> dict[str, str]:
    """保留系统设置，但只在调用进程中保留 Gemini API 的环境密钥。"""

    environment = os.environ.copy()
    environment.pop("GEMINI_API_KEY", None)
    return environment
