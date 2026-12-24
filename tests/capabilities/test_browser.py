"""Offline tests for the browser capability (no Chromium, no playwright import)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from yggdrasil.capabilities.browser import (
    BrowserCapability,
    BrowserResponse,
    FakeBrowserBackend,
)
from yggdrasil.contracts.errors import CapabilityNotDeclaredError

BROWSER_SOURCE = (
    Path(__file__).resolve().parents[2]
    / "src" / "yggdrasil" / "capabilities" / "browser.py"
)

PAGE = "https://dynamic.test/list"
INITIAL = (
    "<html><body><ul id='items'>"
    '<li class="item" data-id="a"><a href="https://dynamic.test/a">A</a></li>'
    '<li class="item" data-id="b"><a href="https://dynamic.test/b">B</a></li>'
    "</ul><button id='load-more'>load more</button></body></html>"
)
AFTER_MORE = INITIAL.replace(
    "</ul>",
    '<li class="item" data-id="c"><a href="https://dynamic.test/c">C</a></li>'
    '<li class="item" data-id="d"><a href="https://dynamic.test/d">D</a></li></ul>',
)


def _fake_capability() -> BrowserCapability:
    backend = FakeBrowserBackend(
        pages={PAGE: {"initial": INITIAL, "after_clicks": {"#load-more": AFTER_MORE}}},
        responses=[
            {
                "url": PAGE,
                "status": 200,
                "headers": {
                    "Content-Type": "text/html",
                    "Authorization": "Bearer super-secret",
                    "Set-Cookie": "sid=1",
                },
            }
        ],
    )
    return BrowserCapability(backend=backend)


def test_module_level_source_never_imports_playwright() -> None:
    """AST audit: playwright must only appear inside functions (lazy import)."""
    tree = ast.parse(BROWSER_SOURCE.read_text(encoding="utf-8"))
    top_level_playwright = []
    for node in tree.body:  # only module-level statements
        if isinstance(node, ast.Import):
            top_level_playwright.extend(a.name for a in node.names if a.name == "playwright")
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("playwright"):
            top_level_playwright.append(node.module)
    assert top_level_playwright == []


def test_fake_backend_drives_open_wait_click_html() -> None:
    cap = _fake_capability()
    page = cap.open_page(PAGE)
    try:
        assert page.url == PAGE
        assert page.html == INITIAL  # first paint: only 2 items
        page.wait_for_selector("#items")
        page.click("#load-more")
        assert page.html == AFTER_MORE  # rendered DOM after the click
    finally:
        page.close()
    assert cap.backend.clicks == [(PAGE, "#load-more")]  # type: ignore[attr-defined]


def test_intercepted_responses_are_redacted() -> None:
    cap = _fake_capability()
    page = cap.open_page(PAGE)
    try:
        responses = page.responses
        assert len(responses) == 1
        resp = responses[0]
        assert isinstance(resp, BrowserResponse)
        assert resp.status_code == 200
        assert resp.headers["authorization"] == "***REDACTED***"
        assert resp.headers["set-cookie"] == "***REDACTED***"
        assert resp.headers["content-type"] == "text/html"
        assert resp.content_type == "text/html"
    finally:
        page.close()


def test_render_convenience_closes_page() -> None:
    cap = _fake_capability()
    html = cap.render(PAGE, wait_selector="#items", click_selector="#load-more")
    assert html == AFTER_MORE
    assert cap.backend.actions[-1].startswith("close:")  # page closed after render  # type: ignore[attr-defined]


def test_capability_is_a_context_manager() -> None:
    cap = _fake_capability()
    with cap as entered:
        assert entered is cap
    assert cap.backend.actions[-1] == "close"  # type: ignore[attr-defined]


def test_undeclared_browser_access_still_raises() -> None:
    """Gating is unchanged: a manifest without browser must not expose it."""
    from yggdrasil.contracts.capabilities import GatedCapabilityContext

    ctx = GatedCapabilityContext(declared=["http"])
    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.browser


# --------------------------------------------------------------------------
# Slice 6A — Browser <-> HTTP session handoff (export_cookies / set_cookies)
# --------------------------------------------------------------------------


def test_fake_backend_round_trips_cookies() -> None:
    backend = FakeBrowserBackend()
    backend.set_cookies({"sid": "abc", "token": "xyz"})
    assert backend.export_cookies() == {"sid": "abc", "token": "xyz"}
    # export returns a copy — mutating it must not leak back into the backend.
    exported = backend.export_cookies()
    exported["sid"] = "hacked"
    assert backend.export_cookies() == {"sid": "abc", "token": "xyz"}


def test_browser_cookie_handoff_to_http_client_is_sanitized() -> None:
    """Login via FakeBrowser -> export cookies -> HTTPClient carries them, and
    the response headers (the only thing that could hit disk) stay redacted."""
    import httpx

    from yggdrasil.capabilities.http import HTTPClient

    backend = FakeBrowserBackend()
    backend.set_cookies({"sid": "secret-session", "role": "admin"})

    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["cookie"] = request.headers.get("Cookie", "")
        return httpx.Response(
            200,
            content=b"welcome",
            headers={"Content-Type": "text/html", "Set-Cookie": "new=sid"},
        )

    client = HTTPClient(transport=httpx.MockTransport(handler), retry={"max_attempts": 1})
    resp = client.get("https://example.test/me", cookies=backend.export_cookies())
    assert seen["cookie"] == "sid=secret-session; role=admin"
    assert resp.status_code == 200
    # The response header (what would ever be logged) is strictly redacted.
    assert resp.headers["set-cookie"] == "***REDACTED***"
    client.close()


def test_browser_cookie_port_protocol_matches_backend() -> None:
    """The contracts BrowserCookiePort Protocol is satisfied by the backend."""
    from yggdrasil.contracts.capabilities import BrowserCookiePort

    backend = FakeBrowserBackend()
    assert isinstance(backend, BrowserCookiePort)
    backend.set_cookies({"a": "b"})
    assert backend.export_cookies() == {"a": "b"}
