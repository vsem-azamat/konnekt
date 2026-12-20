"""When a newcomer's own invitation went out in the chat.

The captcha asked in the chat first invites the newcomer with a message only
they see (Bot API ephemeral messages); the public card names them only if they
have not opened the bot a while after it. Nullable, no default: every captcha
open at the upgrade is one nobody invited, and the card goes on naming it.

Revision ID: a9d3e5c7f214
Revises: c3a8f2d61e47
Create Date: 2026-12-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9d3e5c7f214"
down_revision: str | None = "c3a8f2d61e47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("join_captchas", sa.Column("invited_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("join_captchas", "invited_at")
