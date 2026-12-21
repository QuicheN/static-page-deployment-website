"""The headless checker against small static sites, with real Chromium."""

from pathlib import Path

import pytest

from app.checks.browser import CheckResult, blocked_reason, run_check
from app.checks.static_server import serve_directory

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"


async def check_dir(directory: Path, path: str = "/") -> CheckResult:
    with serve_directory(directory) as base:
        return await run_check(base + path)


def site(tmp_path: Path, index: str, **files: str) -> Path:
    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text(index)
    for name, text in files.items():
        (root / name).write_text(text)
    return root


# ---- the three fixtures the plan asks for ---------------------------------------------------


async def test_healthy_site_passes_with_a_screenshot() -> None:
    result = await check_dir(FIXTURES / "check-ok")
    r = result.report
    assert r.passed, r.errors
    assert r.http_status == 200
    assert r.errors == [] and r.failed_requests == []
    assert r.interaction is not None and "button" in r.interaction
    assert result.screenshot is not None and result.screenshot.startswith(b"\x89PNG")


async def test_console_error_fails_the_check() -> None:
    result = await check_dir(FIXTURES / "check-console-error")
    r = result.report
    assert not r.passed
    assert any("config value missing: API_URL" in e for e in r.errors)
    assert result.screenshot is not None  # still shows what the user would have seen


async def test_broken_asset_path_is_reported_as_a_failed_request() -> None:
    result = await check_dir(FIXTURES / "check-broken-asset")
    r = result.report
    assert not r.passed
    [failed] = r.failed_requests
    assert failed.url.endswith("/assets/missing-site.css")
    assert failed.status == 404 and failed.same_origin
    assert any("missing-site.css" in e for e in r.errors)
    # the browser's own "Failed to load resource" console line is not counted twice
    assert not any(e.startswith("Console error") for e in r.errors)


# ---- other failure modes ---------------------------------------------------------------------


async def test_uncaught_exception_fails(tmp_path: Path) -> None:
    root = site(tmp_path, "<h1>Hi</h1><script>throw new Error('kaboom');</script>")
    r = (await check_dir(root)).report
    assert not r.passed
    assert any("kaboom" in e for e in r.errors)


async def test_blank_body_fails(tmp_path: Path) -> None:
    root = site(tmp_path, '<!doctype html><html><body><div id="root"></div></body></html>')
    r = (await check_dir(root)).report
    assert not r.passed
    assert any("blank" in e for e in r.errors)


async def test_missing_page_fails_with_the_status(tmp_path: Path) -> None:
    root = site(tmp_path, "<h1>Hi</h1>")
    result = await check_dir(root, "/nope.html")
    assert not result.report.passed
    assert result.report.http_status == 404
    assert any("404" in e for e in result.report.errors)


async def test_click_that_throws_fails_the_check(tmp_path: Path) -> None:
    root = site(
        tmp_path, "<h1>Hi</h1><button onclick=\"throw new Error('click exploded')\">Go</button>"
    )
    r = (await check_dir(root)).report
    assert not r.passed
    assert r.interaction is not None
    assert any("click exploded" in e for e in r.errors)


async def test_link_to_a_missing_page_fails(tmp_path: Path) -> None:
    root = site(tmp_path, '<h1>Hi</h1><a href="/gone.html">Gone</a>')
    r = (await check_dir(root)).report
    assert not r.passed
    assert any("gone.html" in f.url and f.status == 404 for f in r.failed_requests)


async def test_submit_button_in_a_form_is_not_clicked(tmp_path: Path) -> None:
    root = site(tmp_path, '<h1>Hi</h1><form action="/post"><button>Send</button></form>')
    r = (await check_dir(root)).report
    assert r.passed, r.errors
    assert r.interaction is None


async def test_site_with_nothing_to_click_passes_with_a_warning(tmp_path: Path) -> None:
    root = site(tmp_path, "<h1>Just text</h1>")
    r = (await check_dir(root)).report
    assert r.passed and r.interaction is None
    assert any("No link or button" in w for w in r.warnings)


async def test_missing_favicon_does_not_fail_a_site(tmp_path: Path) -> None:
    # Headless Chromium never fetches the favicon, so a static site without one must pass.
    root = site(tmp_path, '<h1>Hi</h1><link rel="icon" href="/favicon.ico">')
    r = (await check_dir(root)).report
    assert r.passed, r.errors
    assert r.failed_requests == []


async def test_unreachable_url_gives_a_failed_report_not_an_exception() -> None:
    result = await run_check("http://127.0.0.1:9/")  # nothing listens on the discard port
    assert not result.report.passed
    assert result.screenshot is None
    assert any("could not be loaded" in e for e in result.report.errors)


async def test_non_http_urls_are_refused() -> None:
    with pytest.raises(ValueError):
        await run_check("file:///etc/passwd")


# ---- the browser must not be a way into the machine it runs on ---------------------------------


async def test_page_cannot_reach_other_local_services(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "index.html").write_text("TOP-SECRET")
    with serve_directory(secret) as private:  # a second local server, another origin
        root = site(
            tmp_path,
            "<h1>Hi</h1><div id=out></div>"
            f"<script>fetch('{private}/').then(r => r.text())"
            ".then(t => { document.getElementById('out').textContent = t; });</script>",
        )
        result = await check_dir(root)
    r = result.report
    assert any("Blocked a request" in w and "not a public address" in w for w in r.warnings)
    # blocking is a warning about the site, not a reason to fail it (the page may just have a
    # leftover localhost URL), and the secret never reached the page
    assert result.screenshot is not None


@pytest.mark.parametrize(
    ("url", "blocked"),
    [
        ("http://127.0.0.1:8000/x", True),
        ("http://localhost/x", True),
        ("http://app.localhost/x", True),
        ("http://printer.local/x", True),
        ("http://10.0.0.5/x", True),
        ("http://192.168.1.1/x", True),
        ("http://169.254.169.254/latest/meta-data", True),
        ("http://[::1]/x", True),
        ("http://0.0.0.0/x", True),
        ("ftp://example.com/x", True),
        ("file:///etc/passwd", True),
        ("https://cdn.example.com/lib.js", False),
        ("https://8.8.8.8/x", False),
        ("data:text/plain,hi", False),
        ("http://127.0.0.1:5000/own", False),  # the site's own origin below
    ],
)
def test_blocked_reason(url: str, blocked: bool) -> None:
    assert (blocked_reason(url, "127.0.0.1:5000") is not None) is blocked
