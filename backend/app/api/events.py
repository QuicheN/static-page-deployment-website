"""Live run events over Server-Sent Events.

The stream is built from the `events` table, so it works with any number of API processes and
survives restarts: a client that reconnects with `Last-Event-ID` gets exactly what it missed.
Each event's SSE `id` is the row id. When the run has ended, the stream sends a final `end`
event and closes; a client that reconnects to a finished run with nothing new gets 204, which
tells EventSource to stop reconnecting.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Header
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sse_starlette import EventSourceResponse

from app.api.deps import CurrentUser, SessionDep, SessionMakerDep, load_owned_run
from app.db.models import Event, Run
from app.orchestrator.states import TERMINAL_STATES, State

router = APIRouter(tags=["events"])

POLL_INTERVAL_SECONDS = 1.0  # tests shorten this
BATCH = 200


def _parse_last_id(header: str | None) -> int:
    try:
        return max(0, int(header)) if header else 0
    except ValueError:
        return 0


def _payload(event: Event) -> dict[str, Any]:
    ts: datetime = event.ts
    return {
        "id": event.id,
        "ts": ts.isoformat(),
        "type": event.type,
        "message": event.message,
        "data": event.data,
    }


async def _fetch(
    sm: async_sessionmaker[AsyncSession], run_id: UUID, after: int
) -> tuple[list[Event], bool]:
    """Events after `after`, and whether the run had ended *before* they were read. Reading the
    status first matters: the final event commits together with the status change, so if the run
    was already over, this batch is guaranteed to contain everything up to the end."""
    async with sm() as session:
        status = await session.scalar(select(Run.status).where(Run.id == run_id))
        rows = (
            (
                await session.execute(
                    select(Event)
                    .where(Event.run_id == run_id, Event.id > after)
                    .order_by(Event.id)
                    .limit(BATCH)
                )
            )
            .scalars()
            .all()
        )
    finished = status is not None and State(status) in TERMINAL_STATES
    return list(rows), finished


async def _stream(
    sm: async_sessionmaker[AsyncSession], run_id: UUID, after: int
) -> AsyncIterator[dict[str, str]]:
    last = after
    while True:
        rows, finished = await _fetch(sm, run_id, last)
        for event in rows:
            last = event.id
            yield {"id": str(event.id), "event": event.type, "data": json.dumps(_payload(event))}
        if len(rows) == BATCH:
            continue  # more waiting; do not sleep
        if finished:
            yield {"event": "end", "data": json.dumps({"last_id": last})}
            return
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


@router.get("/runs/{run_id}/events")
async def run_events(
    run_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    sm: SessionMakerDep,
    last_event_id: Annotated[str | None, Header()] = None,
) -> Response:
    """Stream the run's events. Send `Last-Event-ID` to resume after the last one you saw."""
    await load_owned_run(session, user, run_id)
    await session.close()  # do not hold a connection for as long as the stream stays open
    after = _parse_last_id(last_event_id)
    rows, finished = await _fetch(sm, run_id, after)
    if finished and not rows:
        return Response(status_code=204)
    return EventSourceResponse(_stream(sm, run_id, after))
