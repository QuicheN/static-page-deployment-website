from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Event


def add_event(
    session: AsyncSession,
    run_id: UUID,
    type_: str,
    message: str,
    data: dict[str, Any] | None = None,
) -> None:
    """Append an event in the caller's transaction, so it commits or rolls back with the change."""
    session.add(Event(run_id=run_id, type=type_, message=message, data=data))
