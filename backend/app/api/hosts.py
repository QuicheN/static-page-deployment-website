"""Hosting providers: which ones can serve a run's site, and connecting the user's account.

A host token is checked with the host the moment it is submitted, stored encrypted, and never
sent back: the API only ever shows its last four characters.
"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import structlog
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from app.analysis.models import AnalysisPlan
from app.api.deps import (
    CurrentUser,
    SecretsDep,
    SessionDep,
    api_error,
    host_http_client,
    load_owned_run,
)
from app.db.models import HostConnection, Step
from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.integrations.hosts.base import check_compatibility
from app.integrations.hosts.registry import HOSTS, make_adapter

log = structlog.get_logger()
router = APIRouter(tags=["hosts"])

MAX_TOKEN_LENGTH = 500


class CapabilitiesOut(BaseModel):
    spa_routing: bool
    custom_headers: bool


class HostOut(BaseModel):
    name: str
    display_name: str
    connected: bool
    token_hint: str | None = None
    available: bool
    reason: str | None = None  # why it is greyed out
    capabilities: CapabilitiesOut


class ConnectIn(BaseModel):
    token: str = Field(min_length=8, max_length=MAX_TOKEN_LENGTH)

    @field_validator("token")
    @classmethod
    def _clean(cls, value: str) -> str:
        value = value.strip()
        if not value or any(c.isspace() for c in value):
            raise ValueError("a token has no spaces or line breaks")
        return value


class ConnectionOut(BaseModel):
    host: str
    token_hint: str
    account: str  # who the host says the token belongs to
    validated_at: datetime


def require_host(name: str) -> None:
    if name not in HOSTS:
        raise api_error(404, "unknown_host", f"There is no host called '{name}'.")


async def latest_plan(session: SessionDep, run_id: UUID) -> AnalysisPlan | None:
    output = (
        await session.execute(
            select(Step.output)
            .where(Step.run_id == run_id, Step.name == "analyze", Step.status == "succeeded")
            .order_by(Step.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if not output or "plan" not in output:
        return None
    return AnalysisPlan.model_validate(output["plan"])


@router.get("/hosts", response_model=list[HostOut])
async def list_hosts(
    user: CurrentUser,
    session: SessionDep,
    run_id: Annotated[
        UUID | None, Query(description="Grey out hosts that cannot serve this run's site.")
    ] = None,
) -> list[HostOut]:
    plan = None
    if run_id is not None:
        run = await load_owned_run(session, user, run_id)
        plan = await latest_plan(session, run.id)
    connections = {
        c.host: c
        for c in (
            await session.execute(select(HostConnection).where(HostConnection.user_id == user.id))
        ).scalars()
    }
    out = []
    for name, cls in HOSTS.items():
        caps = cls.capabilities()
        available, reason = check_compatibility(caps, plan)
        conn = connections.get(name)
        out.append(
            HostOut(
                name=name,
                display_name=cls.display_name,
                connected=conn is not None,
                token_hint=conn.token_hint if conn else None,
                available=available,
                reason=reason,
                capabilities=CapabilitiesOut(
                    spa_routing=caps.spa_routing, custom_headers=caps.custom_headers
                ),
            )
        )
    return out


@router.post("/hosts/{host}/connect", response_model=ConnectionOut)
async def connect_host(
    host: str,
    body: ConnectIn,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    secrets: SecretsDep,
) -> ConnectionOut:
    """Check the token with the host right now and, if it works, keep it (encrypted)."""
    require_host(host)
    adapter = make_adapter(host, body.token, host_http_client(request))
    try:
        account = await adapter.validate_token()
    except IntegrationError as exc:
        raise _connect_error(host, exc) from exc

    now = datetime.now(UTC)
    encrypted = secrets.encrypt(body.token)
    hint = body.token[-4:]
    conn = (
        await session.execute(
            select(HostConnection).where(
                HostConnection.user_id == user.id, HostConnection.host == host
            )
        )
    ).scalar_one_or_none()
    if conn is None:
        conn = HostConnection(
            user_id=user.id, host=host, encrypted_token=encrypted, token_hint=hint, validated_at=now
        )
        session.add(conn)
    else:
        conn.encrypted_token, conn.token_hint, conn.validated_at = encrypted, hint, now
    await session.commit()
    log.info("host_connected", host=host, user_id=str(user.id))
    return ConnectionOut(host=host, token_hint=hint, account=account.display_name, validated_at=now)


def _connect_error(host: str, exc: IntegrationError):
    match exc.code:
        case IntegrationErrorCode.AUTH_EXPIRED:
            return api_error(
                422,
                "invalid_token",
                f"{HOSTS[host].display_name} did not accept that token. "
                "Check that you copied all of it, or create a new one.",
            )
        case IntegrationErrorCode.RATE_LIMITED | IntegrationErrorCode.QUOTA_EXCEEDED:
            return api_error(429, "host_rate_limited", str(exc))
        case IntegrationErrorCode.INVALID_CONFIG:
            return api_error(422, "invalid_token", str(exc))
        case _:
            return api_error(
                502, "host_unavailable", f"{HOSTS[host].display_name} is not responding. Try again."
            )
