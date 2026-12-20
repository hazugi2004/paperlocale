"""HTTPS transport shared by the official API providers."""

import sys
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # 密钥和论文片段仅发送到 Provider 明确选定的官方地址。
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _official_api_opener(host: str):
    # macOS 的 urllib 遇到任意环境代理就跳过系统设置。若进程仅配置了
    # WSS 等与 HTTPS 无关的代理，继续遵守 Mac 的 HTTPS 代理与例外规则。
    if sys.platform == "darwin":
        environment = urllib.request.getproxies_environment()
        if environment and environment.keys().isdisjoint({"http", "https", "all", "no"}):
            system = urllib.request.getproxies_macosx_sysconf()
            if system.get("https") and not urllib.request.proxy_bypass_macosx_sysconf(host):
                return urllib.request.build_opener(urllib.request.ProxyHandler(system), _NoRedirect())
    return urllib.request.build_opener(_NoRedirect())
