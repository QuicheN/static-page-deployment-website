"""host_connections: one connection per user and host

Revision ID: c4d9e1a07b25
Revises: 516eb5ec228f
Create Date: 2026-12-21 14:10:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4d9e1a07b25"
down_revision: str | Sequence[str] | None = "516eb5ec228f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_host_connections_user_host", "host_connections", ["user_id", "host"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_host_connections_user_host", "host_connections", type_="unique")
