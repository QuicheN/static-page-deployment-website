"""The SSE event stream: replay, resume, live updates and the end of a run."""

import asyncio
import json
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import events as events_api
from app.db.models import Event
from app.orchestrator.events import add_event

from .api_helpers import create_run, run_to_plan_gate, signed_in

Sm = async_sessionmaker[AsyncSession]


def parse_sse(body: str) -> list[dict[str, str]]:
    """The events (not comments or pings) in an SSE body."""
    parsed = []
    for block in body.replace("\r\n", "\n").split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            name, _, value = line.partition(":")
            fields[name] = value.removeprefix(" ")
        if fields:
            parsed.append(fields)
    return parsed


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events_api, "POLL_INTERVAL_SECONDS", 0.05)


async def finish(client: httpx.AsyncClient, run_id: uuid.UUID) -> None:
    assert (await client.post(f"/runs/{run_id}/cancel")).status_code == 200


async def all_event_ids(sm: Sm, run_id: uuid.UUID) -> list[int]:
    async with sm() as s:
        return list(
            await s.scalars(select(Event.id).where(Event.run_id == run_id).order_by(Event.id))
        )


async def test_a_finished_run_replays_everything_then_ends(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        await finish(client, run_id)
        async with client.stream("GET", f"/runs/{run_id}/events") as r:
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
            body = (await r.aread()).decode()
    got = parse_sse(body)
    ids = await all_event_ids(sessionmaker, run_id)
    assert [int(e["id"]) for e in got[:-1]] == ids  # in order, none missing
    assert got[-1]["event"] == "end" and "id" not in got[-1]
    first = json.loads(got[0]["data"])
    assert first["type"] == "run_created" and first["id"] == ids[0]
    assert {"id", "ts", "type", "message", "data"} <= first.keys()
    assert got[0]["event"] == "run_created"


async def test_resuming_with_last_event_id_sends_only_what_was_missed(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        await finish(client, run_id)
        ids = await all_event_ids(sessionmaker, run_id)
        seen = ids[3]
        r = await client.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": str(seen)})
    got = parse_sse(r.text)
    assert [int(e["id"]) for e in got[:-1]] == [i for i in ids if i > seen]


async def test_reconnecting_to_a_finished_run_with_nothing_new_gets_204(
    sessionmaker: Sm,
) -> None:
    """204 is how a server tells EventSource to stop reconnecting."""
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        await finish(client, run_id)
        last = (await all_event_ids(sessionmaker, run_id))[-1]
        r = await client.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": str(last)})
    assert r.status_code == 204 and r.content == b""


@pytest.mark.parametrize("header", ["abc", "-5", "1.5", ""])
async def test_a_bad_last_event_id_means_start_from_the_beginning(
    sessionmaker: Sm, header: str
) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        await finish(client, run_id)
        r = await client.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": header})
    assert len(parse_sse(r.text)) - 1 == len(await all_event_ids(sessionmaker, run_id))


async def test_new_events_arrive_while_the_stream_is_open(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await create_run(client)
        reader = asyncio.create_task(client.get(f"/runs/{run_id}/events"))
        await asyncio.sleep(0.3)  # the stream is open and idle
        assert not reader.done()
        async with sessionmaker() as s, s.begin():
            add_event(s, run_id, "note", "something happened later", {"n": 1})
        await asyncio.sleep(0.2)
        assert not reader.done()  # still open: the run has not ended
        await finish(client, run_id)
        r = await asyncio.wait_for(reader, 5)
    got = parse_sse(r.text)
    types = [e["event"] for e in got]
    assert "note" in types and types.index("note") < types.index("state_changed", 2)
    assert types[-1] == "end"
    assert [int(e["id"]) for e in got[:-1]] == await all_event_ids(sessionmaker, run_id)


async def test_a_long_backlog_is_delivered_in_order_without_gaps(
    sessionmaker: Sm, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(events_api, "BATCH", 3)
    async with signed_in(sessionmaker) as client:
        run_id = await create_run(client)
        async with sessionmaker() as s, s.begin():
            for i in range(10):
                add_event(s, run_id, "tick", f"tick {i}")
        await finish(client, run_id)
        r = await client.get(f"/runs/{run_id}/events")
    got = parse_sse(r.text)
    assert [int(e["id"]) for e in got[:-1]] == await all_event_ids(sessionmaker, run_id)
    assert sum(e["event"] == "tick" for e in got) == 10


async def test_the_stream_does_not_leak_other_runs_events(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        mine = await create_run(client)
        other = await create_run(client)
        await finish(client, mine)
        await finish(client, other)
        r = await client.get(f"/runs/{mine}/events")
    for e in parse_sse(r.text)[:-1]:
        assert json.loads(e["data"])["id"] in await all_event_ids(sessionmaker, mine)
