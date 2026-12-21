import httpx
import pytest
import respx

from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.integrations.github.client import (
    API_BASE,
    GitHubClient,
    is_valid_repo_name,
    is_valid_sha,
)

TOKEN = "gho_testtoken1234567890abcdefghijklmnop"
SHA = "a" * 40


@pytest.fixture
async def client():
    c = GitHubClient()
    yield c
    await c.aclose()


def repo_json(name: str, private: bool = False) -> dict:
    return {
        "full_name": name,
        "default_branch": "main",
        "private": private,
        "description": f"about {name}",
    }


@respx.mock
async def test_list_repos_maps_fields_and_sends_auth(client: GitHubClient) -> None:
    route = respx.get(f"{API_BASE}/user/repos").respond(
        json=[repo_json("o/a"), {"full_name": "o/b", "default_branch": None, "private": True}]
    )
    repos = await client.list_repos(TOKEN)
    assert [(r.full_name, r.default_branch, r.private) for r in repos] == [
        ("o/a", "main", False),
        ("o/b", "main", True),  # missing default branch falls back to main
    ]
    request = route.calls.last.request
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["accept"] == "application/vnd.github+json"


@respx.mock
async def test_pagination_follows_next_links_and_is_bounded(client: GitHubClient) -> None:
    page2 = f"{API_BASE}/user/repos?page=2"
    respx.get(f"{API_BASE}/user/repos", params={"per_page": "100"}).respond(
        json=[repo_json("o/1")], headers={"Link": f'<{page2}>; rel="next"'}
    )
    respx.get(page2).respond(json=[repo_json("o/2")])
    assert [r.full_name for r in await client.list_repos(TOKEN)] == ["o/1", "o/2"]


@respx.mock
async def test_pagination_stops_after_max_pages(client: GitHubClient) -> None:
    loop = f"{API_BASE}/user/repos?page=2"
    route = respx.get(url__startswith=f"{API_BASE}/user/repos").respond(
        json=[repo_json("o/x")], headers={"Link": f'<{loop}>; rel="next"'}
    )
    repos = await client.list_repos(TOKEN)
    assert route.call_count == 5 and len(repos) == 5  # never loops forever


@respx.mock
async def test_list_branches(client: GitHubClient) -> None:
    respx.get(f"{API_BASE}/repos/o/r/branches").respond(
        json=[
            {"name": "main", "commit": {"sha": SHA}},
            {"name": "dev", "commit": {"sha": "b" * 40}},
        ]
    )
    branches = await client.list_branches(TOKEN, "o/r")
    assert [(b.name, b.sha) for b in branches] == [("main", SHA), ("dev", "b" * 40)]


@respx.mock
async def test_resolve_branch_returns_commit_sha(client: GitHubClient) -> None:
    respx.get(f"{API_BASE}/repos/o/r/branches/feature/x").respond(json={"commit": {"sha": SHA}})
    assert await client.resolve_branch(TOKEN, "o/r", "feature/x") == SHA


@respx.mock
async def test_resolve_branch_rejects_garbage_sha(client: GitHubClient) -> None:
    respx.get(f"{API_BASE}/repos/o/r/branches/main").respond(json={"commit": {"sha": "nope"}})
    with pytest.raises(IntegrationError) as exc:
        await client.resolve_branch(TOKEN, "o/r", "main")
    assert exc.value.code == IntegrationErrorCode.UNKNOWN


@pytest.mark.parametrize("repo", ["", "noslash", "a/b/c", "../etc", "o/..", "o/r;rm -rf", "-x/y"])
async def test_invalid_repo_names_never_reach_the_network(client: GitHubClient, repo: str) -> None:
    with respx.mock:  # any request would raise: nothing is mocked
        with pytest.raises(IntegrationError) as exc:
            await client.list_branches(TOKEN, repo)
    assert exc.value.code == IntegrationErrorCode.INVALID_CONFIG


@pytest.mark.parametrize("branch", ["", "-delete", "a/../b"])
async def test_invalid_branch_names_rejected(client: GitHubClient, branch: str) -> None:
    with pytest.raises(IntegrationError) as exc:
        await client.resolve_branch(TOKEN, "o/r", branch)
    assert exc.value.code == IntegrationErrorCode.INVALID_CONFIG


# ---- error mapping ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "headers", "body", "code"),
    [
        (401, {}, {}, IntegrationErrorCode.AUTH_EXPIRED),
        (403, {"x-ratelimit-remaining": "0"}, {}, IntegrationErrorCode.RATE_LIMITED),
        (403, {}, {"message": "API rate limit exceeded"}, IntegrationErrorCode.RATE_LIMITED),
        (429, {"retry-after": "30"}, {}, IntegrationErrorCode.RATE_LIMITED),
        (403, {}, {"message": "Forbidden"}, IntegrationErrorCode.INVALID_CONFIG),
        (404, {}, {}, IntegrationErrorCode.INVALID_CONFIG),
        (422, {}, {}, IntegrationErrorCode.INVALID_CONFIG),
        (500, {}, {}, IntegrationErrorCode.UNKNOWN),
        (502, {}, {}, IntegrationErrorCode.UNKNOWN),
    ],
)
@respx.mock
async def test_error_mapping(client: GitHubClient, status, headers, body, code) -> None:
    respx.get(f"{API_BASE}/repos/o/r/branches/main").respond(status, headers=headers, json=body)
    with pytest.raises(IntegrationError) as exc:
        await client.resolve_branch(TOKEN, "o/r", "main")
    assert exc.value.code == code
    assert TOKEN not in str(exc.value)


@respx.mock
async def test_rate_limit_carries_retry_after(client: GitHubClient) -> None:
    respx.get(f"{API_BASE}/user").respond(429, headers={"retry-after": "42"})
    with pytest.raises(IntegrationError) as exc:
        await client.get_user(TOKEN)
    assert exc.value.retry_after_seconds == 42.0 and exc.value.retryable


@respx.mock
async def test_network_failures_are_mapped(client: GitHubClient) -> None:
    respx.get(f"{API_BASE}/user").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(IntegrationError) as exc:
        await client.get_user(TOKEN)
    assert exc.value.code == IntegrationErrorCode.UNKNOWN
    respx.get(f"{API_BASE}/user").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(IntegrationError) as exc2:
        await client.get_user(TOKEN)
    assert exc2.value.code == IntegrationErrorCode.UNKNOWN


def test_auth_errors_are_not_retryable() -> None:
    assert not IntegrationError(IntegrationErrorCode.AUTH_EXPIRED, "x").retryable
    assert not IntegrationError(IntegrationErrorCode.INVALID_CONFIG, "x").retryable


def test_name_and_sha_validators() -> None:
    assert is_valid_repo_name("octocat/Hello-World") and is_valid_repo_name("a/b.c_d")
    assert not is_valid_repo_name("octocat") and not is_valid_repo_name("a/b c")
    assert is_valid_sha("a" * 40) and not is_valid_sha("A" * 40) and not is_valid_sha("a" * 39)
