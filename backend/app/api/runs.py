import re
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, field_validator

from app.api.deps import CurrentUser, SessionDep
from app.integrations.github.client import is_valid_repo_name
from app.orchestrator.service import create_run

router = APIRouter(tags=["runs"])

_BRANCH = re.compile(r"^[A-Za-z0-9._/@+-]{1,200}$")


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


@router.post("/runs", response_model=RunOut, status_code=201)
async def post_run(body: CreateRunIn, user: CurrentUser, session: SessionDep) -> RunOut:
    """Start a deployment run: it is queued, and a worker picks up the clone step."""
    run = await create_run(session, user.id, body.repo_full_name, body.branch)
    await session.commit()
    return RunOut(
        id=run.id, repo_full_name=run.repo_full_name, branch=run.branch, status=run.status
    )
