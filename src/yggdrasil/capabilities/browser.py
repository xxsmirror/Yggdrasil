"""Browser capability — dynamic page rendering (Playwright, lazily imported).

Exposes a small, backend-agnostic surface for plugins that need a *real*
browser: open a page, wait for a selector, click/interact, read the rendered
HTML, and inspect intercepted responses.

Heavy dependency policy (``docs/rules/10-architecture.md``): ``playwright`` is
imported **only** inside :class:`PlaywrightBrowserBackend` when a real browser
is actually started. Importing this module — and therefore the whole
``yggdrasil`` package — succeeds with zero playwright installed; only calling a
real-browser action without the ``[browser]`` extra raises a clear error.

Sensitive response headers (``Authorization``, ``Cookie``, ...) are redacted
before they ever leave the capability (``docs/rules/40-security.md``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol, Self, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from yggdrasil.capabilities.proxy import sanitize_headers

# Default navigation / action timeout (seconds).
DEFAULT_TIMEOUT = 30.0


class BrowserResponse(BaseModel):
    """One intercepted HTTP response, with sensitive headers redacted."""

    model_config = ConfigDict(extra="forbid")

    url: str
    status_code: int
    headers: dict[str, str] = Field(default_factory=dict)
    content_type: str | None = None


@runtime_checkable
class BrowserBackend(Protocol):
    """Minimal backend protocol implemented by real and fake browsers alike.

    ``page`` handles are opaque backend-owned objects; callers only ever pass
    them back to the backend (or wrap them in :class:`BrowserPage`).
    """

    def open_page(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> Any: ...
    def wait_for_selector(self, page: Any, selector: str, *, timeout: float) -> None: ...
    def click(self, page: Any, selector: str) -> None: ...
    def type_text(self, page: Any, selector: str, text: str) -> None: ...
    def page_html(self, page: Any) -> str: ...
    def page_title(self, page: Any) -> str: ...
    def page_url(self, page: Any) -> str: ...
    def page_responses(self, page: Any) -> list[BrowserResponse]: ...
    def export_cookies(self) -> dict[str, str]: ...
    def set_cookies(self, cookies: dict[str, str]) -> None: ...
    def close_page(self, page: Any) -> None: ...
    def close(self) -> None: ...


class BrowserPage:
    """Facade over a backend page handle — the object plugins actually use."""

    def __init__(self, backend: BrowserBackend, page: Any, url: str) -> None:
        self._backend = backend
        self._page = page
        self._url = url

    @property
    def url(self) -> str:
        """Current page URL."""
        return self._backend.page_url(self._page)

    @property
    def title(self) -> str:
        """Rendered document title."""
        return self._backend.page_title(self._page)

    @property
    def html(self) -> str:
        """Fully rendered HTML after JS execution + interactions."""
        return self._backend.page_html(self._page)

    @property
    def responses(self) -> list[BrowserResponse]:
        """Intercepted responses with sensitive headers redacted."""
        return self._backend.page_responses(self._page)

    def wait_for_selector(self, selector: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        """Block until ``selector`` exists in the rendered DOM."""
        self._backend.wait_for_selector(self._page, selector, timeout=timeout)

    def click(self, selector: str) -> None:
        """Click the first element matching ``selector``."""
        self._backend.click(self._page, selector)

    def type_text(self, selector: str, text: str) -> None:
        """Type ``text`` into the element matching ``selector``."""
        self._backend.type_text(self._page, selector, text)

    def export_cookies(self) -> dict[str, str]:
        """Export the browser session cookies as a flat ``name -> value`` map."""
        return self._backend.export_cookies()

    def set_cookies(self, cookies: dict[str, str]) -> None:
        """Inject ``cookies`` into the browser session (Browser -> HTTP handoff)."""
        self._backend.set_cookies(cookies)

    def close(self) -> None:
        """Close this page (the backend itself stays usable)."""
        self._backend.close_page(self._page)


def _content_type_from(headers: Mapping[str, str]) -> str | None:
    for key, value in headers.items():
        if str(key).lower() == "content-type":
            return str(value)
    return None


class PlaywrightBrowserBackend:
    """Real browser backend driving ``playwright`` (imported lazily).

    ``playwright`` is imported inside :meth:`_ensure_started`, never at module
    import time, so importing ``yggdrasil`` never requires the ``[browser]``
    optional dependency group.
    """

    def __init__(self, *, proxy: str | None = None, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._proxy = proxy
        self._timeout = timeout
        self._pw: Any = None
        self._browser: Any = None
        self._cookies: dict[str, str] = {}

    def set_cookies(self, cookies: dict[str, str]) -> None:
        """Remember cookies for later injection into real browser contexts."""
        self._cookies.update(cookies)

    def export_cookies(self) -> dict[str, str]:
        """Return a copy of the accumulated browser session cookies."""
        return dict(self._cookies)

    def _ensure_started(self) -> None:
        """Start playwright + a browser, raising a clear error when missing."""
        if self._browser is not None:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "playwright is not installed; install the [browser] extra "
                "(pip install yggdrasil[browser]) to use the real browser backend"
            ) from exc
        self._pw = sync_playwright().start()
        launch_kwargs: dict[str, Any] = {"timeout": self._timeout * 1000}
        if self._proxy:
            launch_kwargs["proxy"] = {"server": self._proxy}
        self._browser = self._pw.chromium.launch(**launch_kwargs)

    def open_page(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> Any:
        """Open ``url`` in a new page and return its backend handle."""
        self._ensure_started()
        page = self._browser.new_page()
        page.set_default_timeout(timeout * 1000)
        if self._cookies:
            try:
                page.context.add_cookies(
                    [
                        {"name": name, "value": value, "url": url}
                        for name, value in self._cookies.items()
                    ]
                )
            except Exception:  # noqa: BLE001, S110 - cookie injection must never break navigation
                pass
        captured: list[dict[str, Any]] = []

        def _on_response(response: Any) -> None:
            try:
                captured.append(
                    {
                        "url": str(response.url),
                        "status": int(response.status),
                        "headers": dict(response.headers or {}),
                    }
                )
            except Exception:  # noqa: BLE001, S110 - telemetry must never break navigation
                pass

        page.on("response", _on_response)
        page.goto(url, timeout=timeout * 1000)
        page._ygg_captured = captured  # type: ignore[attr-defined]
        return page

    def wait_for_selector(self, page: Any, selector: str, *, timeout: float) -> None:
        page.wait_for_selector(selector, timeout=timeout * 1000)

    def click(self, page: Any, selector: str) -> None:
        page.click(selector)

    def type_text(self, page: Any, selector: str, text: str) -> None:
        page.fill(selector, text)

    def page_html(self, page: Any) -> str:
        return str(page.content())

    def page_title(self, page: Any) -> str:
        return str(page.title())

    def page_url(self, page: Any) -> str:
        return str(page.url)

    def page_responses(self, page: Any) -> list[BrowserResponse]:
        captured: list[dict[str, Any]] = getattr(page, "_ygg_captured", [])
        return [
            BrowserResponse(
                url=entry["url"],
                status_code=entry["status"],
                headers=sanitize_headers(entry["headers"]),
                content_type=_content_type_from(entry["headers"]),
            )
            for entry in captured
        ]

    def close_page(self, page: Any) -> None:
        try:
            page.close()
        except Exception:  # noqa: BLE001, S110 - closing an already-dead page is a no-op
            pass

    def close(self) -> None:
        """Shut the browser and playwright down (idempotent)."""
        try:
            if self._browser is not None:
                self._browser.close()
        finally:
            self._browser = None
            if self._pw is not None:
                self._pw.stop()
                self._pw = None


class FakeBrowserBackend:
    """Deterministic, fully-offline browser backend (no Chromium needed).

    Pages are scripted from a mapping ``url -> spec`` where each spec is a
    mapping with:

    * ``initial`` — HTML served on :meth:`open_page`,
    * ``after_clicks`` — optional mapping ``selector -> html`` applied when
      that selector is clicked (models "load more" style interactions),
    * ``responses`` — optional list of intercepted-response dicts
      (``url`` / ``status`` / ``headers``).

    Every interaction is recorded in :attr:`clicks` / :attr:`actions` so tests
    can assert the plugin drove the right sequence of browser actions.
    """

    def __init__(
        self,
        pages: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        responses: list[dict[str, Any]] | None = None,
    ) -> None:
        self._pages = dict(pages or {})
        self._responses = list(responses or [])
        self.clicks: list[tuple[str, str]] = []
        self.actions: list[str] = []
        self.cookies: dict[str, str] = {}

    def set_cookies(self, cookies: dict[str, str]) -> None:
        """Inject cookies (Browser -> HTTP handoff; recorded for tests)."""
        self.cookies.update(cookies)
        self.actions.append(f"set_cookies:{len(cookies)}")

    def export_cookies(self) -> dict[str, str]:
        """Return a copy of the accumulated browser session cookies."""
        return dict(self.cookies)

    def open_page(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> Any:
        """Return a scripted page handle for ``url`` (records the open)."""
        self.actions.append(f"open:{url}")
        spec = self._pages.get(url, {})
        return {
            "url": url,
            "html": spec.get("initial", "<html><body></body></html>"),
            "after_clicks": dict(spec.get("after_clicks", {})),
            "responses": [
                {
                    "url": entry.get("url", url),
                    "status": entry.get("status", 200),
                    "headers": entry.get("headers", {}),
                }
                for entry in spec.get("responses", self._responses)
            ],
        }

    def wait_for_selector(self, page: Any, selector: str, *, timeout: float) -> None:
        self.actions.append(f"wait:{selector}")

    def click(self, page: Any, selector: str) -> None:
        self.clicks.append((str(page["url"]), selector))
        self.actions.append(f"click:{selector}")
        after = page.get("after_clicks", {})
        if selector in after:
            page["html"] = after[selector]

    def type_text(self, page: Any, selector: str, text: str) -> None:
        self.actions.append(f"type:{selector}={text}")

    def page_html(self, page: Any) -> str:
        return str(page["html"])

    def page_title(self, page: Any) -> str:
        return str(page["html"])

    def page_url(self, page: Any) -> str:
        return str(page["url"])

    def page_responses(self, page: Any) -> list[BrowserResponse]:
        return [
            BrowserResponse(
                url=entry["url"],
                status_code=entry["status"],
                headers=sanitize_headers(entry["headers"]),
                content_type=_content_type_from(entry["headers"]),
            )
            for entry in page.get("responses", [])
        ]

    def close_page(self, page: Any) -> None:
        self.actions.append(f"close:{page['url']}")

    def close(self) -> None:
        self.actions.append("close")


class BrowserCapability:
    """Site-facing browser facade: proxy + timeout + redaction, one object.

    A backend can be injected (tests pass :class:`FakeBrowserBackend`); when
    omitted the real :class:`PlaywrightBrowserBackend` is constructed but
    playwright itself is only loaded when a page is actually opened.
    """

    def __init__(
        self,
        backend: BrowserBackend | None = None,
        *,
        proxy: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self._backend = backend or PlaywrightBrowserBackend(proxy=proxy, timeout=timeout)
        self._proxy = proxy
        self._timeout = timeout
        self._headers = dict(headers or {})

    @property
    def backend(self) -> BrowserBackend:
        """Underlying backend (real or injected fake)."""
        return self._backend

    def open_page(self, url: str, *, timeout: float | None = None) -> BrowserPage:
        """Open ``url`` and return a :class:`BrowserPage` handle."""
        return BrowserPage(
            self._backend, self._backend.open_page(url, timeout=timeout or self._timeout), url
        )

    def render(
        self,
        url: str,
        *,
        wait_selector: str | None = None,
        click_selector: str | None = None,
        timeout: float | None = None,
    ) -> str:
        """One-shot convenience: open, wait, click, return rendered HTML.

        The page is always closed before returning, so a connector can drive a
        full "load more" flow in three lines.
        """
        page = self.open_page(url, timeout=timeout)
        try:
            if wait_selector is not None:
                page.wait_for_selector(wait_selector, timeout=timeout or self._timeout)
            if click_selector is not None:
                page.click(click_selector)
            return page.html
        finally:
            page.close()

    def close(self) -> None:
        """Release the underlying backend."""
        self._backend.close()

    def export_cookies(self) -> dict[str, str]:
        """Export the browser session cookies for handoff to HTTPClient."""
        return self._backend.export_cookies()

    def set_cookies(self, cookies: dict[str, str]) -> None:
        """Inject cookies into the browser session (HTTP -> Browser handoff)."""
        self._backend.set_cookies(cookies)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
