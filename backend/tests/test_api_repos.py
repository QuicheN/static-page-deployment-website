import pytest
import respx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import User

from .api_helpers import signed_in
from .test_auth import GH_TOKEN, FakeGitHubOAuth, make_client

Sm = async_sessionmaker[AsyncSession]
API = "https://api.github.com"


def repo_json(name: str = "octocat/Hello-World") -> dict:
    return {
        "full_name": name,
        "default_branch": "trunk",
        "private": False,
        "description": "My first repo",
    }


async def test_repos_require_sign_in(sessionmaker: Sm) -> None:
    async with make_client(sessionmaker, FakeGitHubOAuth()) as anon:
        assert (await anon.get("/repos")).status_code == 401
        assert (await anon.get("/repos/o/r/branches")).status_code == 401


@respx.mock
async def test_lists_the_users_repos_with_their_own_token(sessionmaker: Sm) -> None:
    route = respx.get(f"{API}/user/repos").respond(json=[repo_json()])
    async with signed_in(sessionmaker) as client:
        r = await client.get("/repos")
    assert r.status_code == 200
    assert r.json() == [
        {
            "full_name": "octocat/Hello-World",
            "default_branch": "trunk",
            "private": False,
            "description": "My first repo",
        }
    ]
    assert route.calls.last.request.headers["authorization"] == f"Bearer {GH_TOKEN}"


@respx.mock
async def test_lists_branches(sessionmaker: Sm) -> None:
    respx.get(f"{API}/repos/octocat/Hello-World/branches").respond(
        json=[
            {"name": "main", "commit": {"sha": "a" * 40}},
            {"name": "dev", "commit": {"sha": "b" * 40}},
        ]
    )
    async with signed_in(sessionmaker) as client:
        r = await client.get("/repos/octocat/Hello-World/branches")
    assert r.json() == [{"name": "main", "sha": "a" * 40}, {"name": "dev", "sha": "b" * 40}]


@respx.mock
async def test_unknown_repository_is_a_404_with_a_code(sessionmaker: Sm) -> None:
    respx.get(f"{API}/repos/o/missing/branches").respond(404)
    async with signed_in(sessionmaker) as client:
        r = await client.get("/repos/o/missing/branches")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "github_not_found"


@pytest.mark.parametrize("name", ["bad..name", "semi;colon", "a%20b"])
@respx.mock
async def test_invalid_repository_names_never_reach_github(sessionmaker: Sm, name: str) -> None:
    async with signed_in(sessionmaker) as client:
        route = respx.get(url__startswith=API).respond(json=[])
        r = await client.get(f"/repos/octocat/{name}/branches")
    assert r.status_code == 404
    assert not route.called


@respx.mock
async def test_expired_github_token_asks_the_user_to_sign_in_again(sessionmaker: Sm) -> None:
    respx.get(f"{API}/user/repos").respond(401)
    async with signed_in(sessionmaker) as client:
        r = await client.get("/repos")
    assert r.status_code == 401
    assert r.json()["detail"]["code"] == "github_auth_expired"


@respx.mock
async def test_rate_limit_is_a_429_with_retry_after(sessionmaker: Sm) -> None:
    respx.get(f"{API}/user/repos").respond(429, headers={"retry-after": "30"})
    async with signed_in(sessionmaker) as client:
        r = await client.get("/repos")
    assert r.status_code == 429
    assert r.json()["detail"]["code"] == "github_rate_limited"
    assert int(r.headers["retry-after"]) >= 30


@respx.mock
async def test_github_outage_is_a_502_without_internal_detail(sessionmaker: Sm) -> None:
    respx.get(f"{API}/user/repos").respond(500, text="stack trace secret")
    async with signed_in(sessionmaker) as client:
        r = await client.get("/repos")
    assert r.status_code == 502
    assert "secret" not in r.text


@respx.mock
async def test_user_without_a_stored_token_must_sign_in_again(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        route = respx.get(url__startswith=API).respond(json=[])
        async with sessionmaker() as s, s.begin():
            await s.execute(update(User).values(github_token_encrypted=None))
        r = await client.get("/repos")
    assert r.status_code == 401 and r.json()["detail"]["code"] == "github_auth_expired"
    assert not route.called
