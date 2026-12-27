"""Bilibili platform shared helpers: headers, WBI signing, buvid3 cookie, JSON fetch."""

import hashlib
import json
import time
import urllib.parse

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

WBI_CACHE_TTL_SECONDS = 3600
BUVID3_CACHE_TTL_SECONDS = 3600
_WBI_FORBIDDEN_CHARS = "!'()*"

_wbi_cache: dict = {"mixin_key": None, "expires_at": 0.0}
_buvid3_cache: dict = {"buvid3": None, "expires_at": 0.0}


def reset_caches() -> None:
    """Clear in-process WBI and buvid3 caches (mainly for tests)."""
    _wbi_cache["mixin_key"] = None
    _wbi_cache["expires_at"] = 0.0
    _buvid3_cache["buvid3"] = None
    _buvid3_cache["expires_at"] = 0.0


def _key_stem(url: str) -> str:
    if not url:
        return ""
    filename = url.rsplit("/", 1)[-1]
    return filename.split(".")[0]


def _clean_value(value) -> str:
    text = str(value)
    return "".join(ch for ch in text if ch not in _WBI_FORBIDDEN_CHARS)


def wbi_sign(params: dict, mixin_key: str, wts: int | None = None) -> dict:
    """Sort params, strip forbidden chars, append wts and compute w_rid."""
    timestamp = int(time.time()) if wts is None else int(wts)
    merged = {k: v for k, v in dict(params or {}).items() if v is not None}
    merged["wts"] = timestamp
    cleaned = {k: _clean_value(merged[k]) for k in sorted(merged)}
    query = urllib.parse.urlencode(cleaned)
    cleaned["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return cleaned


def get_mixin_key(ctx, *, force_refresh: bool = False) -> str:
    """Fetch WBI keys from /nav and derive a 32-char mixin key (cached)."""
    now = time.time()
    if not force_refresh and _wbi_cache["mixin_key"] and _wbi_cache["expires_at"] > now:
        return _wbi_cache["mixin_key"]

    resp = ctx.http.get(
        NAV_URL,
        headers=dict(DEFAULT_HEADERS),
        impersonate="chrome",
        timeout=15,
    )
    payload = json.loads(resp.content.decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("code") != 0:
        code = payload.get("code") if isinstance(payload, dict) else None
        message = payload.get("message") if isinstance(payload, dict) else payload
        raise RuntimeError(f"Bilibili nav API error: code={code}, message={message}")

    wbi_img = (payload.get("data") or {}).get("wbi_img") or {}
    raw_key = _key_stem(wbi_img.get("img_url", "")) + _key_stem(wbi_img.get("sub_url", ""))
    if not raw_key:
        raise RuntimeError("Bilibili nav API missing wbi_img keys")
    mixin_key = "".join(raw_key[i] for i in MIXIN_KEY_ENC_TAB if i < len(raw_key))[:32]
    _wbi_cache["mixin_key"] = mixin_key
    _wbi_cache["expires_at"] = now + WBI_CACHE_TTL_SECONDS
    return mixin_key


def get_buvid3(ctx, *, force_refresh: bool = False) -> str | None:
    """Fetch anonymous buvid3 from /spi (cached, gracefully degrades to None)."""
    now = time.time()
    if not force_refresh and _buvid3_cache["buvid3"] and _buvid3_cache["expires_at"] > now:
        return _buvid3_cache["buvid3"]

    try:
        resp = ctx.http.get(
            SPI_URL,
            headers=dict(DEFAULT_HEADERS),
            impersonate="chrome",
            timeout=15,
        )
        payload = json.loads(resp.content.decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("code") != 0:
            return None
        buvid3 = ((payload.get("data") or {}).get("b_3")) or ""
        buvid3 = str(buvid3).strip()
    except Exception:
        return None

    if not buvid3:
        return None
    _buvid3_cache["buvid3"] = buvid3
    _buvid3_cache["expires_at"] = now + BUVID3_CACHE_TTL_SECONDS
    return buvid3


def fetch_bili_json(ctx, url: str, params: dict | None = None, *, sign_wbi: bool = True) -> dict:
    """GET a Bilibili JSON endpoint with Chrome TLS impersonation and validate code == 0."""
    headers = dict(DEFAULT_HEADERS)
    buvid3 = get_buvid3(ctx)
    cookies = {"buvid3": buvid3} if buvid3 else None

    query_params = dict(params or {})
    if sign_wbi:
        mixin_key = get_mixin_key(ctx)
        query_params = wbi_sign(query_params, mixin_key)

    resp = ctx.http.get(
        url,
        headers=headers,
        cookies=cookies,
        params=query_params or None,
        impersonate="chrome",
        timeout=20,
    )
    try:
        payload = json.loads(resp.content.decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(
            f"Bilibili API returned non-JSON response (http_status={resp.status_code}, url={url})"
        ) from exc

    if not isinstance(payload, dict):
        raise RuntimeError(f"Bilibili API returned non-object JSON (url={url})")
    code = payload.get("code")
    if code != 0:
        message = payload.get("message") or payload.get("msg") or ""
        raise RuntimeError(f"Bilibili API error: code={code}, message={message} (url={url})")
    return payload
