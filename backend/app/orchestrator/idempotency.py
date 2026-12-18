from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Step


def step_key(run_id: UUID, step_name: str, attempt: int) -> str:
    return f"{run_id}:{step_name}:{attempt}"


async def succeeded_step(session: AsyncSession, key: str) -> Step | None:
    """The finished step row for this key, if any. Check before repeating a side effect."""
    result = await session.execute(
        select(Step).where(Step.idempotency_key == key, Step.status == "succeeded")
    )
    return result.scalar_one_or_none()
