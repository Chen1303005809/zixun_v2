from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx


class FetchError(RuntimeError):
    pass


class BrowserRenderUnavailable(FetchError):
    pass


@dataclass(frozen=True)
class HttpResponse:
    url: str
    status_code: int
    content: bytes
    headers: dict[str, str]
    restricted: bool


class HttpTransport:
    """Polite shared HTTP transport with retry, timeout and per-domain pacing."""

    _lock = threading.Lock()
    _last_request_by_host: dict[str, float] = {}

    def __init__(
        self,
        *,
        timeout_seconds: float = 20.0,
        interval_seconds: float = 2.0,
        max_retries: int = 3,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.interval_seconds = interval_seconds
        self.max_retries = max_retries
        self.client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Encoding": "gzip, deflate",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Connection": "keep-alive",
            },
        )

    def close(self) -> None:
        self.client.close()

    def _wait_for_turn(self, url: str, interval_seconds: float) -> None:
        host = urlsplit(url).netloc.lower()
        with self._lock:
            now = time.monotonic()
            last = self._last_request_by_host.get(host, 0.0)
            wait = max(0.0, interval_seconds - (now - last))
            self._last_request_by_host[host] = now + wait
        if wait:
            time.sleep(wait)

    def fetch(self, url: str, *, interval_seconds: float | None = None) -> HttpResponse:
        interval = self.interval_seconds if interval_seconds is None else interval_seconds
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self._wait_for_turn(url, interval)
            try:
                response = self.client.get(url)
                if response.status_code in {408, 429, 500, 502, 503, 504} and attempt < self.max_retries:
                    time.sleep(2**attempt)
                    continue
                content = response.content
                return HttpResponse(
                    url=str(response.url),
                    status_code=response.status_code,
                    content=content,
                    headers=dict(response.headers),
                    restricted=is_restricted_response(response.status_code, content),
                )
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < self.max_retries:
                    time.sleep(2**attempt)
        raise FetchError(f"request failed after {self.max_retries + 1} attempts: {url}: {last_error}")


def is_restricted_response(status_code: int, content: bytes) -> bool:
    if status_code in {401, 403, 451}:
        return True
    sample = content[:100_000].decode("utf-8", errors="ignore").lower()
    restricted_markers = (
        "登录后查看",
        "请先登录",
        "需要登录",
        "login required",
        "subscribe to continue",
        "若需浏览此条信息",
        "注册为会员，可获得相关产品",
        "安全验证",
        "安全检查",
        "正在进行安全检查",
        "hw_check",
        "请求已被阻断",
    )
    return any(marker in sample for marker in restricted_markers)


class PlaywrightTransport:
    """Optional public-page renderer; it never supplies credentials or cookies."""

    _lock = threading.Lock()
    _last_request_by_host: dict[str, float] = {}

    def __init__(self, *, timeout_seconds: float = 20.0, interval_seconds: float = 2.0) -> None:
        self.timeout_seconds = timeout_seconds
        self.interval_seconds = interval_seconds
        self._lifecycle_lock = threading.Lock()
        self._playwright = None
        self._browser = None
        self._context = None

    def close(self) -> None:
        with self._lifecycle_lock:
            context = self._context
            browser = self._browser
            playwright = self._playwright
            self._context = None
            self._browser = None
            self._playwright = None
            if context is not None:
                context.close()
            if browser is not None:
                browser.close()
            if playwright is not None:
                playwright.stop()

    def fetch(self, url: str, *, interval_seconds: float | None = None) -> HttpResponse:
        interval = self.interval_seconds if interval_seconds is None else interval_seconds
        self._wait_for_turn(url, interval)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise BrowserRenderUnavailable(
                "Playwright is unavailable; install the optional browser dependency and Chromium"
            ) from exc
        timeout_ms = int(self.timeout_seconds * 1000)
        try:
            context = self._get_context(sync_playwright)
            page = context.new_page()
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                # 100ppi's public check refreshes the page after a short delay.
                # Keep the wait inside the normal page lifecycle; no challenge
                # tokens, credentials or synthetic cookies are supplied here.
                page.wait_for_timeout(1000)
                content = page.content().encode("utf-8")
                final_url = page.url
                status_code = response.status if response else 200
            finally:
                page.close()
        except Exception as exc:
            raise FetchError(f"browser rendering failed for {url}: {exc}") from exc
        return HttpResponse(
            url=final_url,
            status_code=status_code,
            content=content,
            headers={},
            restricted=is_restricted_response(status_code, content),
        )

    def _get_context(self, sync_playwright):  # type: ignore[no-untyped-def]
        with self._lifecycle_lock:
            if self._context is None:
                playwright = sync_playwright().start()
                try:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                except Exception:
                    playwright.stop()
                    raise
                self._playwright = playwright
                self._browser = browser
                self._context = context
            return self._context

    def _wait_for_turn(self, url: str, interval_seconds: float) -> None:
        host = urlsplit(url).netloc.lower()
        with self._lock:
            now = time.monotonic()
            last = self._last_request_by_host.get(host, 0.0)
            wait = max(0.0, interval_seconds - (now - last))
            self._last_request_by_host[host] = now + wait
        if wait:
            time.sleep(wait)
