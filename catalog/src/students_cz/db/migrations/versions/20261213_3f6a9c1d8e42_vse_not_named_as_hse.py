"""VŠE is not «Высшая школа экономики»: its Russian and Ukrainian names

To a Russian reader «Высшая школа экономики» (ВШЭ) is the Moscow university,
so VŠE was named as somebody else. The seed carries the new names for a
fresh database; this renames the rows a running one already has. Only a row
that still has the old name is changed, so a name set since by hand stays.
A rename of reference data the previous release reads as it is. The short
name, VŠE, is shown beside it already, so the name does not repeat it.

Search by name follows: «экономический университет» finds VŠE now, and the
spelled-out «высшая школа экономики» no longer does; «ВШЭ» and «вше» still
do, through the short name.

Revision ID: 3f6a9c1d8e42
Revises: b7d2e94a1c58
Create Date: 2026-12-13

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f6a9c1d8e42"
down_revision: str | Sequence[str] | None = "b7d2e94a1c58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (language, old name, new name)
RENAMES = (
    ("ru", "Высшая школа экономики в Праге", "Экономический университет в Праге"),
    ("uk", "Вища школа економіки у Празі", "Економічний університет у Празі"),
)

_RENAME = sa.text(
    """
    UPDATE institution_i18n SET name = :to
    WHERE lang = CAST(:lang AS ui_lang) AND name = :was
      AND institution_id = (SELECT id FROM institutions WHERE code = 'vse')
    """
)


def upgrade() -> None:
    for lang, old, new in RENAMES:
        op.execute(_RENAME.bindparams(lang=lang, was=old, to=new))


def downgrade() -> None:
    for lang, old, new in RENAMES:
        op.execute(_RENAME.bindparams(lang=lang, was=new, to=old))
