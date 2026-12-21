"""Host listing and connecting, and the host and deploy approval gates."""

import httpx
import pytest
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analysis.models import Framework, PackageManager
from app.db.models import HostConnection, Run
from app.orchestrator.states import State
from app.storage.secrets import FernetSecretStore

from .api_helpers import (
    approve_gate,
    connect_netlify,
    plan,
    run_to_host_gate,
    run_to_plan_gate,
    signed_in,
)
from .fake_netlify import TOKEN, FakeNetlify
from .test_auth import make_settings

Sm = async_sessionmaker[AsyncSession]


async def connections(sm: Sm) -> list[HostConnection]:
    async with sm() as s:
        return list((await s.execute(select(HostConnection))).scalars())


async def test_hosts_are_listed_with_what_they_can_do(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
        r = await client.get("/hosts")
    assert r.status_code == 200
    [netlify] = r.json()
    assert netlify["name"] == "netlify" and netlify["display_name"] == "Netlify"
    assert netlify["connected"] is False and netlify["token_hint"] is None
    assert netlify["available"] is True and netlify["reason"] is None
    assert netlify["capabilities"] == {"spa_routing": True, "custom_headers": True}


async def test_connecting_checks_the_token_and_stores_it_encrypted(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
        r = await connect_netlify(client, TOKEN)
        listed = (await client.get("/hosts")).json()[0]
    assert r.status_code == 200
    body = r.json()
    assert body["host"] == "netlify" and body["account"] == "Test User"
    assert body["token_hint"] == TOKEN[-4:]
    assert TOKEN not in r.text  # the token is never sent back
    assert listed["connected"] is True and listed["token_hint"] == TOKEN[-4:]
    assert TOKEN not in str(listed)

    [conn] = await connections(sessionmaker)
    assert TOKEN.encode() not in conn.encrypted_token  # stored encrypted
    secrets = FernetSecretStore(make_settings().secret_encryption_key)
    assert secrets.decrypt(conn.encrypted_token) == TOKEN
    assert conn.validated_at is not None


async def test_a_wrong_token_is_refused_and_nothing_is_stored(sessionmaker: Sm) -> None:
    bad = "nfp_" + "WRONG" * 8
    async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
        r = await connect_netlify(client, bad)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_token"
    assert bad not in r.text
    assert await connections(sessionmaker) == []


async def test_connecting_again_replaces_the_token(sessionmaker: Sm) -> None:
    fake = FakeNetlify()
    async with signed_in(sessionmaker, host_http=fake.client()) as client:
        await connect_netlify(client, TOKEN)
        fake.token = "nfp_" + "n" * 35 + "Z"
        r = await connect_netlify(client, fake.token)
    assert r.json()["token_hint"] == fake.token[-4:]
    assert len(await connections(sessionmaker)) == 1


@pytest.mark.parametrize(
    "token", ["abc1234", "has a space in it", "x" * 501, "line\nbreak-token", "", "   "]
)
async def test_malformed_tokens_are_rejected_without_echoing_them(
    sessionmaker: Sm, token: str
) -> None:
    fake = FakeNetlify()
    async with signed_in(sessionmaker, host_http=fake.client()) as client:
        r = await connect_netlify(client, token)
    assert r.status_code == 422
    assert token.strip() == "" or token not in r.text
    assert fake.requests == []  # never sent to the host
    assert await connections(sessionmaker) == []


async def test_unknown_host_is_a_404(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
        r = await client.post("/hosts/geocities/connect", json={"token": TOKEN})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "unknown_host"


async def test_host_trouble_is_reported_without_storing_anything(sessionmaker: Sm) -> None:
    fake = FakeNetlify()
    async with signed_in(sessionmaker, host_http=fake.client()) as client:
        fake.fail("GET", "/user", httpx.Response(429, headers={"Retry-After": "5"}))
        limited = await connect_netlify(client, TOKEN)
        fake.fail("GET", "/user", httpx.Response(500))
        down = await connect_netlify(client, TOKEN)
    assert limited.status_code == 429 and down.status_code == 502
    assert await connections(sessionmaker) == []


async def test_the_token_never_reaches_the_logs(sessionmaker: Sm) -> None:
    with structlog.testing.capture_logs() as logs:
        async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
            await connect_netlify(client, TOKEN)
            await connect_netlify(client, "nfp_" + "WRONG" * 8)
    assert TOKEN not in str(logs)


async def test_connections_belong_to_one_user(sessionmaker: Sm) -> None:
    fake = FakeNetlify()
    async with (
        signed_in(sessionmaker, host_http=fake.client()) as alice,
        signed_in(sessionmaker, "bob", 2, host_http=fake.client()) as bob,
    ):
        await connect_netlify(alice, TOKEN)
        assert (await bob.get("/hosts")).json()[0]["connected"] is False
        assert (await alice.get("/hosts")).json()[0]["connected"] is True


# ---- greying out hosts for a run ----------------------------------------------------------------


async def test_a_site_that_needs_a_backend_has_no_available_host(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
        run_id = await run_to_plan_gate(
            sessionmaker,
            client,
            the_plan=plan(
                framework=Framework.UNKNOWN,
                package_manager=PackageManager.NONE,
                unsupported_reason="Uses a server",
            ),
        )
        [netlify] = (await client.get("/hosts", params={"run_id": str(run_id)})).json()
    assert netlify["available"] is False and "backend" in netlify["reason"]


async def test_hosts_for_a_run_you_do_not_own_is_a_404(sessionmaker: Sm) -> None:
    async with (
        signed_in(sessionmaker, host_http=FakeNetlify().client()) as owner,
        signed_in(sessionmaker, "bob", 2, host_http=FakeNetlify().client()) as other,
    ):
        run_id = await run_to_plan_gate(sessionmaker, owner)
        r = await other.get("/hosts", params={"run_id": str(run_id)})
    assert r.status_code == 404


# ---- the host and deploy gates ------------------------------------------------------------------


async def test_host_must_be_connected_before_it_can_be_picked(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
        run_id = await run_to_host_gate(sessionmaker, client)
        r = await approve_gate(client, run_id, "host", {"host": "netlify"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "host_not_connected"


@pytest.mark.parametrize("payload", [{}, {"host": "geocities"}, {"host": 5}, {"hosts": "netlify"}])
async def test_host_choice_must_name_a_real_host(sessionmaker: Sm, payload: dict) -> None:
    async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
        await connect_netlify(client, TOKEN)
        run_id = await run_to_host_gate(sessionmaker, client)
        r = await approve_gate(client, run_id, "host", payload)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_approval"


async def test_someone_elses_connection_does_not_count(sessionmaker: Sm) -> None:
    fake = FakeNetlify()
    async with (
        signed_in(sessionmaker, host_http=fake.client()) as alice,
        signed_in(sessionmaker, "bob", 2, host_http=fake.client()) as bob,
    ):
        await connect_netlify(alice, TOKEN)
        run_id = await run_to_host_gate(sessionmaker, bob)
        r = await approve_gate(bob, run_id, "host", {"host": "netlify"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "host_not_connected"


async def test_deploy_approval_checks_host_and_site_name(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker, host_http=FakeNetlify().client()) as client:
        await connect_netlify(client, TOKEN)
        run_id = await run_to_host_gate(sessionmaker, client)
        await approve_gate(client, run_id, "host", {"host": "netlify"})
        for bad in ("Has Caps", "-lead", "trail-", "a b", "x" * 64, "", "../x"):
            r = await approve_gate(client, run_id, "deploy", {"host": "netlify", "site_name": bad})
            assert r.status_code == 422, bad
            assert r.json()["detail"]["code"] == "invalid_site_name"
        other = await approve_gate(client, run_id, "deploy", {"host": "vercel", "site_name": "ok"})
        assert other.status_code == 422 and other.json()["detail"]["code"] == "invalid_approval"
        missing = await approve_gate(client, run_id, "deploy", {"host": "netlify"})
        assert missing.status_code == 422
    async with sessionmaker() as s:
        run = (await s.execute(select(Run))).scalar_one()
    assert run.status == State.AWAITING_DEPLOY_APPROVAL and run.site_name is None
