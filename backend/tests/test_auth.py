import time
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.db import get_session, get_sessionmaker
from app.core.security import (
    SESSION_COOKIE,
    AuthNotConfiguredError,
    issue_session,
    read_session,
)
from app.db.models import User
from app.main import create_app
from app.storage.artifacts import ArtifactStore
from app.storage.secrets import FernetSecretStore

SESSION_SECRET = "s" * 48
FERNET_KEY = Fernet.generate_key().decode()
GH_TOKEN = "gho_" + "x" * 36
TOKEN_URL = "https://github.com/login/oauth/access_token"
USER_URL = "https://api.github.com/user"

Sm = async_sessionmaker[AsyncSession]


def make_settings(**overrides: str) -> Settings:
    values = {
        "session_secret": SESSION_SECRET,
        "secret_encryption_key": FERNET_KEY,
        "github_client_id": "client-id-123",
        "github_client_secret": "client-secret-456",
        "frontend_url": "http://localhost:3000",
        "backend_url": "http://localhost:8000",
    } | overrides
    return Settings.model_validate(values)


class FakeGitHubOAuth:
    """Stands in for github.com/login/oauth. authlib talks httpx2, which respx cannot mock."""

    def __init__(self) -> None:
        self.token_response: dict = {"access_token": GH_TOKEN, "token_type": "bearer"}
        self.token_status = 200
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if str(request.url) == TOKEN_URL:
            return httpx2.Response(self.token_status, json=self.token_response)
        return httpx2.Response(500, json={"error": f"unexpected request to {request.url}"})


@pytest.fixture
def fake_oauth() -> FakeGitHubOAuth:
    return FakeGitHubOAuth()


def make_client(
    sm: Sm,
    fake: FakeGitHubOAuth,
    settings: Settings | None = None,
    artifacts: ArtifactStore | None = None,
    host_http: httpx.AsyncClient | None = None,
) -> httpx.AsyncClient:
    settings = settings or make_settings()
    app = create_app(settings, oauth_transport=httpx2.MockTransport(fake))
    # Secure cookies are only sent back over https, as a real browser would.
    base_url = "https://test" if settings.backend_url.startswith("https://") else "http://test"

    async def override():
        async with sm() as session:
            yield session

    app.dependency_overrides[get_session] = override
    app.dependency_overrides[get_sessionmaker] = lambda: sm
    if artifacts is not None:
        app.state.artifacts = artifacts
    if host_http is not None:
        app.state.host_http = host_http
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


async def start_login(client: httpx.AsyncClient) -> str:
    r = await client.get("/auth/github/login")
    assert r.status_code == 302
    return parse_qs(urlparse(r.headers["location"]).query)["state"][0]


def mock_github(
    fake: FakeGitHubOAuth, login: str = "octocat", gh_id: int = 583231, token: str = GH_TOKEN
) -> None:
    fake.token_response = {"access_token": token, "token_type": "bearer", "scope": "read:user"}
    respx.get(USER_URL).respond(json={"id": gh_id, "login": login})


async def sign_in(client: httpx.AsyncClient, fake: FakeGitHubOAuth, **kw) -> httpx.Response:
    state = await start_login(client)
    mock_github(fake, **kw)
    return await client.get("/auth/github/callback", params={"code": "abc", "state": state})


# ---- login redirect ---------------------------------------------------------------------------


async def test_login_redirects_to_github_with_read_only_scope(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        r = await client.get("/auth/github/login")
    assert r.status_code == 302
    url = urlparse(r.headers["location"])
    q = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://github.com/login/oauth/authorize"
    assert q["client_id"] == ["client-id-123"]
    assert q["scope"] == ["read:user"]  # nothing that can write
    assert q["redirect_uri"] == ["http://localhost:8000/auth/github/callback"]
    assert q["state"][0]
    assert "client-secret-456" not in r.headers["location"]


async def test_login_unconfigured_returns_503(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    settings = make_settings(github_client_id="", github_client_secret="")
    async with make_client(sessionmaker, fake_oauth, settings) as client:
        assert (await client.get("/auth/github/login")).status_code == 503


# ---- callback ---------------------------------------------------------------------------------


@respx.mock
async def test_successful_sign_in(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        r = await sign_in(client, fake_oauth)
        assert r.status_code == 302 and r.headers["location"] == "http://localhost:3000/"
        cookie = r.headers.get_list("set-cookie")
        session_cookie = next(c for c in cookie if c.startswith(f"{SESSION_COOKIE}="))
        lowered = session_cookie.lower()
        assert "httponly" in lowered and "samesite=lax" in lowered
        assert "secure" not in lowered  # plain-http local development

        me = await client.get("/me")
        assert me.status_code == 200 and me.json()["github_login"] == "octocat"

    # the cookie carries a signed user id only: no GitHub token, no GitHub identity
    assert GH_TOKEN not in session_cookie and "octocat" not in session_cookie


@respx.mock
async def test_token_is_stored_encrypted(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        await sign_in(client, fake_oauth)
    async with sessionmaker() as s:
        user = (await s.execute(select(User))).scalar_one()
    assert user.github_id == 583231 and user.github_login == "octocat"
    assert user.github_token_encrypted is not None
    assert GH_TOKEN.encode() not in user.github_token_encrypted
    assert user.github_token_encrypted is not None
    assert FernetSecretStore(FERNET_KEY).decrypt(user.github_token_encrypted) == GH_TOKEN


@respx.mock
async def test_signing_in_again_updates_the_same_user(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        await sign_in(client, fake_oauth, login="octocat", token="gho_" + "a" * 36)
    async with make_client(sessionmaker, fake_oauth) as client:
        await sign_in(client, fake_oauth, login="octocat-renamed", token="gho_" + "b" * 36)
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(User)) == 1
        user = (await s.execute(select(User))).scalar_one()
    assert user.github_login == "octocat-renamed"
    assert user.github_token_encrypted is not None
    assert FernetSecretStore(FERNET_KEY).decrypt(user.github_token_encrypted) == "gho_" + "b" * 36


@respx.mock
async def test_wrong_state_is_rejected_and_creates_nothing(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        await start_login(client)
        mock_github(fake_oauth)
        r = await client.get("/auth/github/callback", params={"code": "abc", "state": "forged"})
        assert r.status_code == 302 and "auth_error=denied" in r.headers["location"]
        assert (await client.get("/me")).status_code == 401
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(User)) == 0


@respx.mock
async def test_callback_without_starting_login_is_rejected(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    mock_github(fake_oauth)
    async with make_client(sessionmaker, fake_oauth) as client:  # no oauth_state cookie at all
        r = await client.get("/auth/github/callback", params={"code": "abc", "state": "x"})
        assert "auth_error=denied" in r.headers["location"]
        assert (await client.get("/me")).status_code == 401


@respx.mock
async def test_state_cannot_be_replayed(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        state = await start_login(client)
        mock_github(fake_oauth)
        first = await client.get("/auth/github/callback", params={"code": "a", "state": state})
        assert first.headers["location"] == "http://localhost:3000/"
        await client.post("/auth/logout")
        second = await client.get("/auth/github/callback", params={"code": "a", "state": state})
        assert "auth_error=denied" in second.headers["location"]
        assert (await client.get("/me")).status_code == 401


@respx.mock
async def test_user_denied_access_at_github(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        state = await start_login(client)
        r = await client.get(
            "/auth/github/callback", params={"error": "access_denied", "state": state}
        )
        assert "auth_error=denied" in r.headers["location"]
        assert (await client.get("/me")).status_code == 401


@respx.mock
async def test_github_token_exchange_failure(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        state = await start_login(client)
        fake_oauth.token_response = {
            "error": "bad_verification_code",
            "error_description": "The code is wrong",
        }
        r = await client.get("/auth/github/callback", params={"code": "bad", "state": state})
        assert "auth_error=denied" in r.headers["location"]
        assert (await client.get("/me")).status_code == 401


@respx.mock
async def test_github_profile_failure_does_not_sign_in(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        state = await start_login(client)
        respx.get(USER_URL).respond(502)
        r = await client.get("/auth/github/callback", params={"code": "a", "state": state})
        assert "auth_error=github_unavailable" in r.headers["location"]
        assert (await client.get("/me")).status_code == 401
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(User)) == 0


@respx.mock
async def test_session_cookie_is_secure_on_https(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    settings = make_settings(backend_url="https://api.example.com")
    async with make_client(sessionmaker, fake_oauth, settings) as client:
        state = await start_login(client)
        mock_github(fake_oauth)
        r = await client.get("/auth/github/callback", params={"code": "a", "state": state})
    session_cookie = next(
        c for c in r.headers.get_list("set-cookie") if c.startswith(f"{SESSION_COOKIE}=")
    )
    assert "secure" in session_cookie.lower()


# ---- /me and logout ---------------------------------------------------------------------------


async def test_me_requires_sign_in(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        assert (await client.get("/me")).status_code == 401


async def test_tampered_or_foreign_cookie_is_rejected(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        client.cookies.set(SESSION_COOKIE, "not-a-real-cookie")
        assert (await client.get("/me")).status_code == 401
        forged = issue_session(uuid.uuid4(), "another-secret-" + "z" * 40)  # wrong signing key
        client.cookies.set(SESSION_COOKIE, forged)
        assert (await client.get("/me")).status_code == 401


async def test_cookie_for_a_deleted_user_is_rejected(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        client.cookies.set(SESSION_COOKIE, issue_session(uuid.uuid4(), SESSION_SECRET))
        assert (await client.get("/me")).status_code == 401  # signed correctly, but no such user


@respx.mock
async def test_logout_clears_the_session(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        await sign_in(client, fake_oauth)
        assert (await client.get("/me")).status_code == 200
        out = await client.post("/auth/logout")
        assert out.status_code == 204
        assert (await client.get("/me")).status_code == 401


async def test_logout_is_post_only(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        assert (await client.get("/auth/logout")).status_code == 405  # no logout-by-link CSRF


async def test_me_never_exposes_the_token(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth) -> None:
    with respx.mock:
        async with make_client(sessionmaker, fake_oauth) as client:
            await sign_in(client, fake_oauth)
            body = (await client.get("/me")).text
    assert GH_TOKEN not in body and "token" not in body.lower()


async def test_misconfigured_session_secret_refuses_service(
    sessionmaker: Sm, fake_oauth: FakeGitHubOAuth
) -> None:
    async with make_client(
        sessionmaker, fake_oauth, make_settings(session_secret="short")
    ) as client:
        assert (await client.get("/me")).status_code == 503


# ---- session cookie unit tests ----------------------------------------------------------------


def test_session_round_trip_and_expiry() -> None:
    uid = uuid.uuid4()
    cookie = issue_session(uid, SESSION_SECRET)
    assert read_session(cookie, SESSION_SECRET) == uid
    time.sleep(1.1)  # itsdangerous ages are whole seconds, so >1s old is older than max_age=0
    assert read_session(cookie, SESSION_SECRET, max_age=0) is None  # expired


@pytest.mark.parametrize("secret", ["", "short", "x" * 31])
def test_weak_secrets_cannot_issue_sessions(secret: str) -> None:
    with pytest.raises(AuthNotConfiguredError):
        issue_session(uuid.uuid4(), secret)
