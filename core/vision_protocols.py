"""Vision protocol selection and Gemini endpoint helpers.

This module is deliberately free of KiraAI and AstrBot imports so the routing
rules can be tested in isolation and reused by both settings and the client.
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit, urlunsplit

from .errors import InsightError

VISION_PROTOCOLS = ("auto", "gemini_native", "openai_compat")
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


def effective_protocol(protocol: str, base_url: str, model: str) -> str:
    """Resolve auto/openai_compat/gemini_native into the transport to use.

    auto keeps every existing OpenAI-compatible relay untouched.  Only an
    official Gemini base URL without an /openai suffix, or an empty base URL
    together with a Gemini-looking model name, selects the native transport.
    """
    raw = (protocol or "").strip().lower()
    if raw in ("gemini_native", "openai_compat"):
        return raw
    url = (base_url or "").strip()
    if not url:
        return "gemini_native" if "gemini" in (model or "").lower() else "openai_compat"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "openai_compat"
    host = (parts.hostname or "").strip().lower()
    path = (parts.path or "").rstrip("/").lower()
    if host == "generativelanguage.googleapis.com" and not path.endswith("/openai"):
        return "gemini_native"
    return "openai_compat"


def normalize_gemini_base_url(base_url: str) -> str:
    """Return a base URL ending in /v1beta without any query or fragment.

    Accepts an empty value, a plain host, /v1, /v1beta, and a copy of the
    official OpenAI-compatibility address ending in /openai.  The result is
    used as the prefix for models/{model}:generateContent and Files API calls.
    """
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        return DEFAULT_GEMINI_BASE_URL
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise InsightError(
            "Gemini 接口地址格式不正确，请填写 Google 官方地址或留空"
        ) from exc
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise InsightError("Gemini 接口地址必须以 http:// 或 https:// 开头")
    path = (parts.path or "").rstrip("/")
    lowered = path.lower()
    if lowered.endswith("/openai"):
        path = path[:-7]
    lowered = path.lower()
    if lowered.endswith("/v1"):
        path = path[:-3] + "/v1beta"
    elif not lowered.endswith("/v1beta"):
        path = path + "/v1beta"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def gemini_model_endpoint(
    base_url: str, model: str, action: str = "generateContent"
) -> str:
    """Build {base}/models/{model}:{action}; model may be prefixed with models/."""
    base = normalize_gemini_base_url(base_url)
    name = (model or "").strip()
    name = name.removeprefix("models/")
    if not name:
        raise InsightError("未填写 Gemini 模型名称")
    encoded = quote(name, safe="._-")
    return f"{base}/models/{encoded}:{action}"


def gemini_upload_base_url(base_url: str) -> str:
    """Return the Files API root corresponding to the normalized Gemini base."""
    base = normalize_gemini_base_url(base_url)
    parts = urlsplit(base)
    path = parts.path or ""
    marker = "/v1beta"
    if marker in path:
        index = path.index(marker)
        path = path[:index] + "/upload" + path[index:]
    else:
        path = "/upload/v1beta"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def gemini_file_url(base_url: str, resource_name: str) -> str:
    """Build the metadata/delete URL for a Files API resource name."""
    base = normalize_gemini_base_url(base_url)
    name = (resource_name or "").strip()
    if name.startswith("files/"):
        return f"{base}/{name}"
    if name:
        return f"{base}/files/{quote(name, safe='._-')}"
    raise InsightError("Gemini 文件资源名称无效")
