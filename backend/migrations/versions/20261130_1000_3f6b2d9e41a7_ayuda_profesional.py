"""ayuda profesional (SSA-15)

Tabla nueva professional_help_flags. No cambia ni borra ninguna tabla o columna existente.

Revision ID: 3f6b2d9e41a7
Revises: 8a85cbc1c1c0
Create Date: 2026-11-30 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f6b2d9e41a7"
down_revision: str | None = "8a85cbc1c1c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "professional_help_flags",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("scale", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["voice_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_professional_help_flags_session_id"),
        "professional_help_flags",
        ["session_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_professional_help_flags_user_id"),
        "professional_help_flags",
        ["user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_professional_help_flags_user_id"), table_name="professional_help_flags")
    op.drop_index(
        op.f("ix_professional_help_flags_session_id"), table_name="professional_help_flags"
    )
    op.drop_table("professional_help_flags")
