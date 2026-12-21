"""Headless Chromium check of a site, given only a URL.

The same code checks the local build (served from a temp directory) and, in Phase 8, the host's
preview URL. The site's JavaScript is untrusted, so the browser is locked down:
  - requests to anything but the site's own origin and the public internet are blocked
    (localhost, private, link-local and other non-public addresses, so a page cannot probe the
    machine this runs on or its network);
  - service workers are blocked, downloads are not accepted and the viewport is fixed.
Known limit: the guard looks at the host name in the URL and does not re-resolve DNS, so a name
that resolves to a private address could slip through. Production runs belong in a sandbox
(E2B) with its own network policy; this guard is the second layer.
"""

import asyncio
import ipaddress
from urllib.parse import urlsplit

import structlog
from playwright.async_api import (
    ConsoleMessage,
    Page,
    Request,
    Response,
    Route,
    ViewportSize,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError
from pydantic import BaseModel, Field

from app.core.redaction import redact

log = structlog.get_logger()

MAX_ITEMS = 50  # per list in the report
MAX_TEXT = 500  # characters per message
NAVIGATION_TIMEOUT_MS = 20_000
CLICK_TIMEOUT_MS = 5_000
SETTLE_MS = 400  # let late errors from a click or a load surface before reading them
MAX_CANDIDATES = 15
VIEWPORT: ViewportSize = {"width": 1280, "height": 800}
_ALLOWED_SCHEMES = {"http", "https", "ws", "wss", "data", "blob", "about"}


class FailedRequest(BaseModel):
    url: str
    status: int | None = None  # HTTP status, or None when the request never completed
    reason: str = ""
    resource_type: str = ""
    same_origin: bool = True


class CheckReport(BaseModel):
    passed: bool
    url: str
    http_status: int | None = None
    errors: list[str] = Field(default_factory=list)  # things that fail the check
    warnings: list[str] = Field(default_factory=list)  # worth knowing, but they don't fail it
    failed_requests: list[FailedRequest] = Field(default_factory=list)
    interaction: str | None = None  # what the basic interaction did, or None if skipped
    screenshot_key: str | None = None  # set by the step once the screenshot is stored


class CheckResult(BaseModel):
    model_config = {"arbitrary_types_allowed": True}

    report: CheckReport
    screenshot: bytes | None = None  # PNG of the page as first loaded


def _clip(text: str) -> str:
    text = redact(text)
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


def blocked_reason(url: str, origin_netloc: str) -> str | None:
    """Why the browser must not fetch `url`, or None when it may."""
    parts = urlsplit(url)
    if parts.scheme not in _ALLOWED_SCHEMES:
        return f"scheme '{parts.scheme}' is not allowed"
    if parts.scheme in {"data", "blob", "about"} or parts.netloc == origin_netloc:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return "no host"
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return f"'{host}' is a local address"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None  # an ordinary public name
    if not ip.is_global:
        return f"{host} is not a public address"
    return None


class _Collector:
    """Gathers what the page does while it loads and while we poke at it."""

    def __init__(self, origin_netloc: str) -> None:
        self.origin = origin_netloc
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.failed: list[FailedRequest] = []
        self.crashed = False
        self._blocked: set[str] = set()
        self._seen_failed: set[str] = set()

    def attach(self, page: Page) -> None:
        page.on("pageerror", lambda exc: self.errors.append(_clip(f"Uncaught error: {exc}")))
        page.on("console", self._on_console)
        page.on("response", self._on_response)
        page.on("requestfailed", self._on_request_failed)
        page.on("crash", lambda _p: setattr(self, "crashed", True))

    def _same_origin(self, url: str) -> bool:
        return urlsplit(url).netloc == self.origin

    def _on_console(self, msg: ConsoleMessage) -> None:
        if msg.type != "error":
            return
        # The browser logs every failed fetch as a console error too; those are already
        # reported, with more detail, as failed requests.
        if msg.text.startswith("Failed to load resource"):
            return
        self.errors.append(_clip(f"Console error: {msg.text}"))

    def _on_response(self, response: Response) -> None:
        if response.status < 400:
            return
        url = response.url
        req = response.request
        self._seen_failed.add(url)
        self.failed.append(
            FailedRequest(
                url=_clip(url),
                status=response.status,
                reason=response.status_text,
                resource_type=req.resource_type,
                same_origin=self._same_origin(url),
            )
        )

    def _on_request_failed(self, request: Request) -> None:
        if request.url in self._blocked:
            return  # our own guard; reported as a warning already
        if request.url in self._seen_failed:
            return  # the browser aborts a resource after an error response: one failure, not two
        self.failed.append(
            FailedRequest(
                url=_clip(request.url),
                reason=request.failure or "request failed",
                resource_type=request.resource_type,
                same_origin=self._same_origin(request.url),
            )
        )

    async def guard(self, route: Route) -> None:
        url = route.request.url
        reason = blocked_reason(url, self.origin)
        if reason is None:
            await route.continue_()
            return
        self._blocked.add(url)
        self.warnings.append(_clip(f"Blocked a request to {url}: {reason}."))
        await route.abort("blockedbyclient")


def _verdict(collector: _Collector, report_errors: list[str]) -> tuple[list[str], list[str]]:
    errors = [*report_errors, *collector.errors]
    warnings = list(collector.warnings)
    for f in collector.failed:
        what = f"{f.url} ({f.status or f.reason})"
        if f.same_origin:
            errors.append(f"A file the page needs failed to load: {what}")
        else:
            warnings.append(f"An outside resource failed to load: {what}")
    if collector.crashed:
        errors.append("The page crashed the browser tab.")
    return errors[:MAX_ITEMS], warnings[:MAX_ITEMS]


async def _body_has_content(page: Page) -> bool:
    count = await page.evaluate(
        """() => {
            const b = document.body;
            if (!b) return 0;
            const visual = b.querySelectorAll('img,canvas,svg,video,iframe,input,button').length;
            return b.innerText.trim().length + visual;
        }"""
    )
    return bool(count)


async def _interact(page: Page, origin_netloc: str) -> str | None:
    """Click the first sensible link or button. Returns a description, or None if none fits."""
    candidates = page.locator("a[href], button, [role=button]")
    total = min(await candidates.count(), MAX_CANDIDATES)
    for i in range(total):
        el = candidates.nth(i)
        tag = "element"
        try:
            if not (await el.is_visible() and await el.is_enabled()):
                continue
            info = await el.evaluate(
                """el => ({tag: el.tagName.toLowerCase(), href: el.href || '',
                    target: el.target || '', download: el.hasAttribute('download'),
                    type: el.type || '', inForm: !!el.form,
                    text: (el.innerText || el.ariaLabel || '').trim()})"""
            )
            tag = info["tag"]
            if info["tag"] == "a":
                href = urlsplit(info["href"])
                if info["download"] or info["target"] == "_blank":
                    continue
                if href.scheme not in {"http", "https"} or href.netloc != origin_netloc:
                    continue
            elif info["type"] == "submit" and info["inForm"]:
                continue  # would post a form to a static host
            await el.click(timeout=CLICK_TIMEOUT_MS)
            try:
                await page.wait_for_load_state("load", timeout=CLICK_TIMEOUT_MS)
            except PlaywrightError:
                pass
            await page.wait_for_timeout(SETTLE_MS)
            label = info["text"][:40] or info["href"] or info["tag"]
            return _clip(f"clicked the first {info['tag']} ('{label}')")
        except PlaywrightError as exc:
            return _clip(f"Could not click the first {tag}: {exc}")
    return None


async def _check(url: str) -> CheckResult:
    origin = urlsplit(url).netloc
    collector = _Collector(origin)
    report_errors: list[str] = []
    status: int | None = None
    screenshot: bytes | None = None
    interaction: str | None = None

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            context = await browser.new_context(
                viewport=VIEWPORT, service_workers="block", accept_downloads=False
            )
            await context.route("**/*", collector.guard)
            page = await context.new_page()
            collector.attach(page)
            try:
                response = await page.goto(url, wait_until="load", timeout=NAVIGATION_TIMEOUT_MS)
            except PlaywrightError as exc:
                report_errors.append(_clip(f"The page could not be loaded: {exc}"))
            else:
                status = response.status if response else None
                if status != 200:
                    report_errors.append(f"The page answered with HTTP {status}, not 200.")
                try:
                    await page.wait_for_load_state("networkidle", timeout=3_000)
                except PlaywrightError:
                    collector.warnings.append("The page kept making requests after loading.")
                await page.wait_for_timeout(SETTLE_MS)
                if not await _body_has_content(page):
                    report_errors.append("The page is blank: its <body> has no content.")
                screenshot = await page.screenshot(full_page=True, type="png")
                interaction = await _interact(page, origin)
                if interaction is None:
                    collector.warnings.append(
                        "No link or button to click, so the interaction check was skipped."
                    )
        finally:
            await browser.close()

    errors, warnings = _verdict(collector, report_errors)
    report = CheckReport(
        passed=not errors,
        url=url,
        http_status=status,
        errors=errors,
        warnings=warnings,
        failed_requests=collector.failed[:MAX_ITEMS],
        interaction=interaction,
    )
    return CheckResult(report=report, screenshot=screenshot)


async def run_check(url: str, *, time_limit: float = 60.0) -> CheckResult:
    """Open `url` in headless Chromium and report. Never raises for a bad site: a site that
    cannot be checked is a failed report. Raises `CheckerUnavailable` if Chromium itself
    cannot start (a problem with this machine, not with the site)."""
    if urlsplit(url).scheme not in {"http", "https"}:
        raise ValueError("the checker only opens http(s) URLs")
    try:
        return await asyncio.wait_for(_check(url), time_limit)
    except TimeoutError:
        return CheckResult(
            report=CheckReport(
                passed=False,
                url=url,
                errors=[f"The check did not finish within {time_limit:.0f}s."],
            )
        )
    except PlaywrightError as exc:
        if "Executable doesn't exist" in str(exc) or "browserType.launch" in str(exc):
            raise CheckerUnavailable(str(exc)) from exc
        raise


class CheckerUnavailable(Exception):
    """Chromium is missing or cannot start on this machine."""
