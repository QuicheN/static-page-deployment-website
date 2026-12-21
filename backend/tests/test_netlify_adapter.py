"""The Netlify adapter against a stateful fake of Netlify's API."""

import hashlib
from pathlib import Path

import httpx
import pytest

from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.integrations.hosts.netlify import SPA_REDIRECTS, NetlifyAdapter, is_valid_site_name

from .fake_netlify import TOKEN, FakeNetlify

KEY = "run-1:deploy_preview:1"


def adapter(fake: FakeNetlify, token: str = TOKEN, **kw) -> NetlifyAdapter:
    return NetlifyAdapter(token, fake.client(), poll_interval=0, **kw)


def build_dir(tmp_path: Path, **files: str) -> Path:
    root = tmp_path / "build"
    root.mkdir(exist_ok=True)
    for name, text in {"index.html": "<h1>Hi</h1>", **files}.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return root


def published_files(fake: FakeNetlify, name: str) -> dict[str, bytes]:
    site = fake.site_by_name(name)
    assert site.published is not None
    return fake.deploys[site.published].uploaded


# ---- account ------------------------------------------------------------------------------------


async def test_valid_token_names_the_account() -> None:
    account = await adapter(FakeNetlify()).validate_token()
    assert account.display_name == "Test User"


async def test_bad_token_is_auth_expired_and_never_echoed() -> None:
    bad = "nfp_" + "BAD" * 12
    with pytest.raises(IntegrationError) as exc:
        await adapter(FakeNetlify(), token=bad).validate_token()
    assert exc.value.code is IntegrationErrorCode.AUTH_EXPIRED
    assert bad not in str(exc.value)


# ---- preview deploys ----------------------------------------------------------------------------


async def test_new_site_gets_a_preview_that_is_not_live(tmp_path: Path) -> None:
    fake = FakeNetlify()
    out = build_dir(tmp_path, **{"assets/app.js": "console.log(1)"})
    preview = await adapter(fake).deploy_preview("my-site", out, KEY)

    assert preview.site_name == "my-site" and not preview.site_existed
    assert preview.preview_url == f"https://{preview.deploy_id}--my-site.netlify.app"
    assert fake.site_by_name("my-site").published is None  # nothing is live yet
    deploy = fake.deploys[preview.deploy_id]
    assert deploy.draft and deploy.title == f"deploy-assistant {KEY}"
    assert deploy.uploaded == {
        "/index.html": b"<h1>Hi</h1>",
        "/assets/app.js": b"console.log(1)",
    }


async def test_only_the_files_netlify_is_missing_are_uploaded(tmp_path: Path) -> None:
    fake = FakeNetlify()
    host = adapter(fake)
    out = build_dir(tmp_path, **{"a.css": "body{}"})
    await host.deploy_preview("my-site", out, "k1")
    uploads_before = fake.count("PUT", r"/files/")
    (out / "a.css").write_text("body{color:red}")  # one file changed
    await host.deploy_preview("my-site", out, "k2")
    assert fake.count("PUT", r"/files/") - uploads_before == 1


async def test_repeating_the_same_key_returns_the_same_deploy(tmp_path: Path) -> None:
    fake = FakeNetlify()
    host = adapter(fake)
    out = build_dir(tmp_path)
    first = await host.deploy_preview("my-site", out, KEY)
    second = await host.deploy_preview("my-site", out, KEY)
    assert second.deploy_id == first.deploy_id
    assert fake.count("POST", r"/deploys$") == 1  # one deploy, not two
    third = await host.deploy_preview("my-site", out, "another-key")
    assert third.deploy_id != first.deploy_id


async def test_existing_site_is_flagged_and_remembers_what_is_live(tmp_path: Path) -> None:
    fake = FakeNetlify()
    site = fake.add_site("my-site", published_files={"/index.html": b"old"})
    preview = await adapter(fake).deploy_preview("my-site", build_dir(tmp_path), KEY)
    assert preview.site_existed and preview.site_id == site.id
    assert preview.previous_deploy_id == site.published
    assert fake.count("POST", r"^/sites$") == 0  # not recreated


async def test_spa_fallback_adds_a_redirect_rule(tmp_path: Path) -> None:
    fake = FakeNetlify()
    preview = await adapter(fake).deploy_preview(
        "my-site", build_dir(tmp_path), KEY, spa_fallback=True
    )
    assert fake.deploys[preview.deploy_id].uploaded["/_redirects"] == SPA_REDIRECTS


async def test_spa_fallback_never_overwrites_the_projects_own_redirects(tmp_path: Path) -> None:
    fake = FakeNetlify()
    out = build_dir(tmp_path, _redirects="/old /new 301\n")
    preview = await adapter(fake).deploy_preview("my-site", out, KEY, spa_fallback=True)
    assert fake.deploys[preview.deploy_id].uploaded["/_redirects"] == b"/old /new 301\n"


async def test_symlinks_in_the_build_are_not_uploaded(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("host secret")
    out = build_dir(tmp_path)
    (out / "leak.txt").symlink_to(secret)
    fake = FakeNetlify()
    preview = await adapter(fake).deploy_preview("my-site", out, KEY)
    uploaded = fake.deploys[preview.deploy_id].uploaded
    assert "/leak.txt" not in uploaded
    assert b"host secret" not in b"".join(uploaded.values())


async def test_a_build_without_index_html_is_refused_before_uploading(tmp_path: Path) -> None:
    out = tmp_path / "build"
    out.mkdir()
    (out / "page.html").write_text("x")
    fake = FakeNetlify()
    with pytest.raises(IntegrationError) as exc:
        await adapter(fake).deploy_preview("my-site", out, KEY)
    assert exc.value.code is IntegrationErrorCode.INVALID_CONFIG
    assert fake.count("POST", r"/deploys$") == 0


@pytest.mark.parametrize(
    "name", ["", "-a", "a-", "Upper", "has space", "a_b", "a.b", "x" * 64, "../x"]
)
async def test_invalid_site_names_never_reach_netlify(tmp_path: Path, name: str) -> None:
    fake = FakeNetlify()
    with pytest.raises(IntegrationError) as exc:
        await adapter(fake).deploy_preview(name, build_dir(tmp_path), KEY)
    assert exc.value.code is IntegrationErrorCode.INVALID_CONFIG
    assert fake.requests == []


def test_site_name_rules() -> None:
    assert all(is_valid_site_name(n) for n in ["a", "my-site", "site-2", "a" * 63])
    assert not any(is_valid_site_name(n) for n in ["-x", "x-", "X", "a b", "a" * 64])


async def test_taken_site_name_is_a_clear_error(tmp_path: Path) -> None:
    fake = FakeNetlify()
    fake.taken_names.add("popular")
    with pytest.raises(IntegrationError) as exc:
        await adapter(fake).deploy_preview("popular", build_dir(tmp_path), KEY)
    assert exc.value.code is IntegrationErrorCode.INVALID_CONFIG
    assert "already be taken" in str(exc.value)


async def test_a_failed_upload_is_retried(tmp_path: Path) -> None:
    fake = FakeNetlify()
    fake.fail("PUT", r"/files/", httpx.Response(500), times=2)
    preview = await adapter(fake).deploy_preview("my-site", build_dir(tmp_path), KEY)
    assert "/index.html" in fake.deploys[preview.deploy_id].uploaded
    assert fake.count("PUT", r"/files/") == 3


async def test_upload_gives_up_after_three_attempts(tmp_path: Path) -> None:
    fake = FakeNetlify()
    fake.fail("PUT", r"/files/", httpx.Response(500), times=5)
    with pytest.raises(IntegrationError) as exc:
        await adapter(fake).deploy_preview("my-site", build_dir(tmp_path), KEY)
    assert exc.value.code is IntegrationErrorCode.UNKNOWN
    assert fake.count("PUT", r"/files/") == 3


async def test_deploy_that_netlify_rejects_reports_why(tmp_path: Path) -> None:
    fake = FakeNetlify()
    original = fake._create_deploy

    def failing(request: httpx.Request, site_id: str) -> httpx.Response:
        response = original(request, site_id)
        deploy = next(reversed(fake.deploys.values()))
        deploy.forced_state, deploy.error_message = "error", "Invalid _redirects syntax"
        return response

    fake._create_deploy = failing  # type: ignore[method-assign]
    with pytest.raises(IntegrationError) as exc:
        await adapter(fake).deploy_preview("my-site", build_dir(tmp_path), KEY)
    assert exc.value.code is IntegrationErrorCode.INVALID_CONFIG
    assert "Invalid _redirects syntax" in str(exc.value)


async def test_deploy_that_never_becomes_ready_times_out(tmp_path: Path) -> None:
    fake = FakeNetlify(polls_until_ready=10**9)
    host = adapter(fake, ready_timeout=0.05)
    with pytest.raises(IntegrationError) as exc:
        await host.deploy_preview("my-site", build_dir(tmp_path), KEY)
    assert exc.value.code is IntegrationErrorCode.UNKNOWN and "too long" in str(exc.value)


# ---- promote and rollback -----------------------------------------------------------------------


async def test_promote_makes_the_preview_live(tmp_path: Path) -> None:
    fake = FakeNetlify()
    host = adapter(fake)
    preview = await host.deploy_preview("my-site", build_dir(tmp_path), KEY)
    live = await host.promote(preview)
    assert live.live_url == "https://my-site.netlify.app"
    assert fake.site_by_name("my-site").published == preview.deploy_id
    assert live.deploy_id == preview.deploy_id


async def test_promoting_twice_restores_only_once(tmp_path: Path) -> None:
    fake = FakeNetlify()
    host = adapter(fake)
    preview = await host.deploy_preview("my-site", build_dir(tmp_path), KEY)
    await host.promote(preview)
    again = await host.promote(preview)
    assert again.live_url == "https://my-site.netlify.app"
    assert fake.count("POST", r"/restore$") == 1


async def test_rollback_brings_back_the_previous_version(tmp_path: Path) -> None:
    fake = FakeNetlify()
    site = fake.add_site("my-site", published_files={"/index.html": b"old"})
    old = site.published
    host = adapter(fake)
    live = await host.promote(await host.deploy_preview("my-site", build_dir(tmp_path), KEY))
    assert fake.site_by_name("my-site").published != old
    restored = await host.rollback(live)
    assert restored.published_deploy_id == old
    assert published_files(fake, "my-site") == {"/index.html": b"old"}


async def test_rollback_of_a_first_deploy_explains_there_is_nothing_to_go_back_to(
    tmp_path: Path,
) -> None:
    fake = FakeNetlify()
    host = adapter(fake)
    live = await host.promote(await host.deploy_preview("my-site", build_dir(tmp_path), KEY))
    with pytest.raises(IntegrationError) as exc:
        await host.rollback(live)
    assert exc.value.code is IntegrationErrorCode.INVALID_CONFIG


# ---- error mapping ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "code", "retryable"),
    [
        (httpx.Response(401), IntegrationErrorCode.AUTH_EXPIRED, False),
        (httpx.Response(402), IntegrationErrorCode.QUOTA_EXCEEDED, False),
        (httpx.Response(403), IntegrationErrorCode.INVALID_CONFIG, False),
        (httpx.Response(429), IntegrationErrorCode.RATE_LIMITED, True),
        (httpx.Response(500, text="boom nfp_secret"), IntegrationErrorCode.UNKNOWN, True),
        (httpx.Response(503), IntegrationErrorCode.UNKNOWN, True),
    ],
)
async def test_http_errors_become_standard_codes(
    response: httpx.Response, code: IntegrationErrorCode, retryable: bool
) -> None:
    fake = FakeNetlify()
    fake.fail("GET", r"/user", response)
    with pytest.raises(IntegrationError) as exc:
        await adapter(fake).validate_token()
    assert exc.value.code is code and exc.value.retryable is retryable
    assert "nfp_secret" not in str(exc.value) and TOKEN not in str(exc.value)


async def test_rate_limit_reports_when_to_retry() -> None:
    fake = FakeNetlify()
    fake.fail("GET", r"/user", httpx.Response(429, headers={"Retry-After": "17"}))
    with pytest.raises(IntegrationError) as exc:
        await adapter(fake).validate_token()
    assert exc.value.retry_after_seconds == 17.0


async def test_network_failures_are_unknown_errors() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    host = NetlifyAdapter(TOKEN, httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    with pytest.raises(IntegrationError) as exc:
        await host.validate_token()
    assert exc.value.code is IntegrationErrorCode.UNKNOWN and exc.value.retryable


async def test_get_site_returns_none_for_a_missing_site() -> None:
    fake = FakeNetlify()
    host = adapter(fake)
    assert await host.get_site("nope") is None
    fake.add_site("there")
    site = await host.get_site("there")
    assert site is not None and site.url == "https://there.netlify.app"


def test_capabilities_say_what_netlify_can_serve() -> None:
    caps = NetlifyAdapter(TOKEN).capabilities()
    assert caps.static_sites and caps.spa_routing and caps.custom_headers


def test_sha1_matches_what_netlify_expects() -> None:
    assert hashlib.sha1(b"abc").hexdigest() == "a9993e364706816aba3e25717850c26c9cd0d89d"
