"""Run endpoints: create, list, inspect, approve, cancel and fetch artifacts.

Every endpoint that names a run checks that it belongs to the signed-in user; someone else's run
looks exactly like a run that does not exist.
"""

import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select

from app.analysis.models import AnalysisPlan, ApprovalError, PlanApproval, check_approval
from app.api.deps import (
    ArtifactsDep,
    CurrentUser,
    SessionDep,
    api_error,
    load_owned_run,
)
from app.api.hosts import latest_plan
from app.db.models import HostConnection, Run, Step
from app.integrations.github.client import is_valid_repo_name
from app.integrations.hosts.base import DeployApproval, HostApproval, check_compatibility
from app.integrations.hosts.registry import HOSTS
from app.orchestrator.service import (
    ApprovalRejectedError,
    cancel_run,
    create_run,
    current_gate_attempt,
    submit_approval,
)
from app.orchestrator.states import GATE_STATE, Gate, State

router = APIRouter(tags=["runs"])

_BRANCH = re.compile(r"^[A-Za-z0-9._/@+-]{1,200}$")
MAX_APPROVAL_PAYLOAD_BYTES = 64 * 1024
ARTIFACT_URL_SECONDS = 900
_GATE_OF_STATE = {state.value: gate for gate, state in GATE_STATE.items()}


class CreateRunIn(BaseModel):
    repo_full_name: str
    branch: str

    @field_validator("repo_full_name")
    @classmethod
    def _repo(cls, value: str) -> str:
        if not is_valid_repo_name(value):
            raise ValueError("must look like owner/name")
        return value

    @field_validator("branch")
    @classmethod
    def _branch(cls, value: str) -> str:
        if not _BRANCH.match(value) or value.startswith("-") or ".." in value:
            raise ValueError("not a valid branch name")
        return value


class RunOut(BaseModel):
    id: UUID
    repo_full_name: str
    branch: str
    status: str
    current_step: str | None = None
    live_url: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class StepOut(BaseModel):
    name: str
    attempt: int
    status: str
    output: dict[str, Any] | None
    artifact_keys: list[str]
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None
    started_at: datetime | None
    finished_at: datetime | None


class AwaitingOut(BaseModel):
    """The approval the run is waiting for. Send `step_attempt` back with the approval."""

    gate: Gate
    step_attempt: int


class RunDetailOut(RunOut):
    commit_sha: str | None
    host: str | None
    site_name: str | None
    awaiting: AwaitingOut | None
    steps: list[StepOut]


class ApprovalIn(BaseModel):
    step_attempt: int = Field(ge=1, description="From `awaiting.step_attempt` of the run.")
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("payload")
    @classmethod
    def _small(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value)) > MAX_APPROVAL_PAYLOAD_BYTES:
            raise ValueError("payload is too large")
        return value


class ArtifactUrlOut(BaseModel):
    url: str
    expires_in_seconds: int


def _run_out(run: Run) -> RunOut:
    return RunOut.model_validate(run, from_attributes=True)


@router.post("/runs", response_model=RunOut, status_code=201)
async def post_run(body: CreateRunIn, user: CurrentUser, session: SessionDep) -> RunOut:
    """Start a deployment run: it is queued, and a worker picks up the clone step."""
    run = await create_run(session, user.id, body.repo_full_name, body.branch)
    await session.commit()
    await session.refresh(run)  # picks up the database-generated timestamps
    return _run_out(run)


@router.get("/runs", response_model=list[RunOut])
async def list_runs(
    user: CurrentUser,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[RunOut]:
    """The signed-in user's runs, newest first."""
    result = await session.execute(
        select(Run)
        .where(Run.user_id == user.id)
        .order_by(Run.created_at.desc(), Run.id)
        .limit(limit)
        .offset(offset)
    )
    return [_run_out(r) for r in result.scalars()]


async def _detail(session: SessionDep, run: Run) -> RunDetailOut:
    steps = (
        (await session.execute(select(Step).where(Step.run_id == run.id).order_by(Step.id)))
        .scalars()
        .all()
    )
    gate = _GATE_OF_STATE.get(run.status)
    awaiting = (
        AwaitingOut(gate=gate, step_attempt=await current_gate_attempt(session, run.id))
        if gate
        else None
    )
    base = _run_out(run)
    return RunDetailOut(
        **base.model_dump(),
        commit_sha=run.commit_sha,
        host=run.host,
        site_name=run.site_name,
        awaiting=awaiting,
        steps=[
            StepOut(
                name=s.name,
                attempt=s.attempt,
                status=s.status,
                output=s.output,
                artifact_keys=s.artifact_keys or [],
                model=s.model,
                input_tokens=s.input_tokens,
                output_tokens=s.output_tokens,
                cost_usd=s.cost_usd,
                started_at=s.started_at,
                finished_at=s.finished_at,
            )
            for s in steps
        ],
    )


@router.get("/runs/{run_id}", response_model=RunDetailOut)
async def get_run(run_id: UUID, user: CurrentUser, session: SessionDep) -> RunDetailOut:
    return await _detail(session, await load_owned_run(session, user, run_id))


async def _check_plan_approval(session: SessionDep, run_id: UUID, payload: dict[str, Any]) -> dict:
    """Validate a plan approval against the plan the user was shown. Returns the clean payload."""
    output = (
        await session.execute(
            select(Step.output)
            .where(Step.run_id == run_id, Step.name == "analyze", Step.status == "succeeded")
            .order_by(Step.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    try:
        plan = AnalysisPlan.model_validate((output or {}).get("plan"))
        approval = PlanApproval.model_validate(payload)
        check_approval(plan, approval)
    except ValidationError as exc:
        raise api_error(422, "invalid_approval", _first_validation_message(exc)) from exc
    except ApprovalError as exc:
        raise api_error(422, "invalid_approval", str(exc)) from exc
    return approval.model_dump()


async def _check_host_approval(
    session: SessionDep, user: CurrentUser, run: Run, payload: dict[str, Any]
) -> dict[str, Any]:
    """The chosen host must exist, be connected for this user and be able to serve the site."""
    try:
        approval = HostApproval.model_validate(payload)
    except ValidationError as exc:
        raise api_error(422, "invalid_approval", _first_validation_message(exc)) from exc
    if approval.host not in HOSTS:
        raise api_error(422, "invalid_approval", f"There is no host called '{approval.host}'.")
    connected = await session.scalar(
        select(HostConnection.id).where(
            HostConnection.user_id == user.id, HostConnection.host == approval.host
        )
    )
    if connected is None:
        raise api_error(
            422,
            "host_not_connected",
            f"Connect your {HOSTS[approval.host].display_name} account first.",
        )
    ok, reason = check_compatibility(
        HOSTS[approval.host].capabilities(), await latest_plan(session, run.id)
    )
    if not ok:
        raise api_error(422, "host_unavailable", reason or "This host cannot serve the site.")
    return approval.model_dump()


def _check_deploy_approval(run: Run, payload: dict[str, Any]) -> dict[str, Any]:
    """Deploy to the host the user picked, under a site name that host accepts."""
    try:
        approval = DeployApproval.model_validate(payload)
    except ValidationError as exc:
        raise api_error(422, "invalid_approval", _first_validation_message(exc)) from exc
    if approval.host != run.host or run.host not in HOSTS:
        raise api_error(422, "invalid_approval", "That is not the host chosen earlier in this run.")
    if (problem := HOSTS[run.host].site_name_error(approval.site_name)) is not None:
        raise api_error(422, "invalid_site_name", problem)
    return approval.model_dump()


def _first_validation_message(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(p) for p in first["loc"])
    return f"{where}: {first['msg']}" if where else first["msg"]


@router.post("/runs/{run_id}/approvals/{gate}", response_model=RunDetailOut)
async def approve(
    run_id: UUID, gate: Gate, body: ApprovalIn, user: CurrentUser, session: SessionDep
) -> RunDetailOut:
    """Approve the gate the run is waiting at.

    Rejected with 409 if the run is not at that gate or `step_attempt` is stale, and with 422 if a
    plan approval names fixes or variables the plan never offered."""
    run = await load_owned_run(session, user, run_id)
    payload = body.payload
    if run.status == GATE_STATE[gate].value:  # otherwise submit_approval refuses with a 409
        if gate is Gate.PLAN:
            payload = await _check_plan_approval(session, run_id, payload)
        elif gate is Gate.HOST:
            payload = await _check_host_approval(session, user, run, payload)
        else:
            payload = _check_deploy_approval(run, payload)
    try:
        await submit_approval(session, run_id, gate, body.step_attempt, payload, user.id)
    except ApprovalRejectedError as exc:
        await session.rollback()
        raise api_error(409, exc.code, str(exc)) from exc
    if gate is Gate.HOST:
        run.host = payload["host"]
    elif gate is Gate.DEPLOY:
        run.site_name = payload["site_name"]
    await session.commit()
    await session.refresh(run)
    return await _detail(session, run)


@router.post("/runs/{run_id}/cancel", response_model=RunOut)
async def cancel(run_id: UUID, user: CurrentUser, session: SessionDep) -> RunOut:
    run = await load_owned_run(session, user, run_id)
    if not await cancel_run(session, run_id):
        await session.rollback()
        await session.refresh(run)
        if run.status == State.CANCELLED.value:
            return _run_out(run)  # cancelling twice is fine
        raise api_error(409, "already_finished", f"The run already ended ({run.status}).")
    await session.commit()
    await session.refresh(run)
    return _run_out(run)


@router.get("/runs/{run_id}/artifacts/{key:path}", response_model=ArtifactUrlOut)
async def get_artifact_url(
    run_id: UUID, key: str, user: CurrentUser, session: SessionDep, artifacts: ArtifactsDep
) -> ArtifactUrlOut:
    """A short-lived download link for a file one of this run's steps produced."""
    await load_owned_run(session, user, run_id)
    keys = (
        await session.execute(select(Step.artifact_keys).where(Step.run_id == run_id))
    ).scalars()
    if key not in {k for ks in keys for k in (ks or [])}:
        raise api_error(404, "artifact_not_found", "No such file for this run.")
    if not await artifacts.exists(key):
        raise api_error(404, "artifact_not_found", "That file is no longer available.")
    url = await artifacts.presigned_get_url(key, ARTIFACT_URL_SECONDS)
    return ArtifactUrlOut(url=url, expires_in_seconds=ARTIFACT_URL_SECONDS)
