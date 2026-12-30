"""使用小红书网页版登录态请求笔记搜索。"""

import json

from aiohttp import ClientError, ClientSession

from ...exception import (
    ContentUnavailableError,
    LoginRequiredError,
    VerificationRequiredError,
)
from ...utils.cookie import CookieJar, is_safe_cookie_value
from ...utils.webpage import read_page_body
from .login import XhshowRequestSigner, XiaohongshuLoginProvider

_SEARCH_PATH = "/api/sns/web/v1/search/notes"
_SEARCH_URL = XiaohongshuLoginProvider.API_ORIGIN + _SEARCH_PATH


async def search_notes(
    session: ClientSession, cookies: CookieJar, keyword: str, *, page: int, count: int
) -> list:
    """按页请求笔记，保留平台实际返回的整批条目。"""
    values = cookies.get(path=_SEARCH_PATH, domain="edith.xiaohongshu.com")
    required = XiaohongshuLoginProvider.required_cookies
    if not all(is_safe_cookie_value(values.get(name)) for name in required):
        raise LoginRequiredError("小红书搜索需要网页版登录态")

    signer = XhshowRequestSigner()
    payload = {
        "keyword": keyword,
        "page": page,
        "page_size": count,
        "search_id": signer.get_search_id(),
        "sort": "general",
        "note_type": 0,
        "image_formats": ["jpg", "webp", "avif"],
    }
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json;charset=UTF-8",
        "User-Agent": XiaohongshuLoginProvider.USER_AGENT,
        "Origin": "https://www.xiaohongshu.com",
        "Referer": "https://www.xiaohongshu.com/",
        "Cookie": "; ".join(f"{name}={values[name]}" for name in required),
        **signer.sign("POST", _SEARCH_PATH, values["a1"], payload),
    }
    # 请求体与签名所用的 JSON 保持一致，包括中文和分隔符。
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    try:
        async with session.post(
            _SEARCH_URL, data=body, headers=headers, allow_redirects=False
        ) as response:
            if response.status in XiaohongshuLoginProvider.RISK_HTTP_STATUS_CODES:
                raise VerificationRequiredError("小红书搜索需要完成验证")
            if response.status in (401, 403):
                raise LoginRequiredError("小红书登录态已失效")
            if response.status != 200:
                raise ContentUnavailableError(f"小红书搜索返回 HTTP {response.status}")
            data = json.loads(await read_page_body(response))
    except (ClientError, TimeoutError) as exc:
        raise ContentUnavailableError("小红书搜索请求失败") from exc
    except (ValueError, RecursionError) as exc:
        raise ContentUnavailableError("小红书搜索响应无效") from exc

    if not isinstance(data, dict) or type(code := data.get("code")) is not int:
        raise ContentUnavailableError("小红书搜索响应无效")
    if code in XiaohongshuLoginProvider.RISK_CODES:
        raise VerificationRequiredError("小红书搜索需要完成验证")
    if code in (-100, -101):
        raise LoginRequiredError("小红书登录态已失效")
    if code != 0 or data.get("success") is False:
        raise ContentUnavailableError(f"小红书搜索失败（{code}）")
    result = data.get("data")
    if not isinstance(result, dict) or not isinstance(
        items := result.get("items"), list
    ):
        raise ContentUnavailableError("小红书搜索结果格式无效")
    return items
