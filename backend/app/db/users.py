from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.storage.secrets import SecretStore


async def upsert_github_user(
    session: AsyncSession, secrets: SecretStore, github_id: int, login: str, token: str
) -> User:
    """Create or update the user for this GitHub account and store their encrypted token."""
    user = (
        await session.execute(select(User).where(User.github_id == github_id))
    ).scalar_one_or_none()
    if user is None:
        user = User(github_id=github_id, github_login=login)
        session.add(user)
    user.github_login = login  # logins can be renamed on GitHub
    user.github_token_encrypted = secrets.encrypt(token)
    await session.flush()
    return user


async def get_github_token(
    session: AsyncSession, secrets: SecretStore, user_id: UUID
) -> str | None:
    user = await session.get(User, user_id)
    if user is None or user.github_token_encrypted is None:
        return None
    return secrets.decrypt(user.github_token_encrypted)
