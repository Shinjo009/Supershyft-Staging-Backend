"""Make users.privacypolicy_termsandconditions_consent nullable.

Revision ID: 0223_users_consent_nullable
Revises: 0222_users_privacy_terms_consent
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0223_users_consent_nullable"
down_revision = "0222_users_privacy_terms_consent"
branch_labels = None
depends_on = None


def _column_exists(inspector: sa.Inspector, table_name: str, column_name: str) -> bool:
    if table_name not in inspector.get_table_names():
        return False
    return any(col["name"] == column_name for col in inspector.get_columns(table_name))


def upgrade() -> None:
    connection = op.get_bind()
    inspector = inspect(connection)

    if not _column_exists(inspector, "users", "privacypolicy_termsandconditions_consent"):
        return

    op.alter_column(
        "users",
        "privacypolicy_termsandconditions_consent",
        existing_type=sa.Boolean(),
        nullable=True,
        server_default=None,
    )


def downgrade() -> None:
    connection = op.get_bind()
    inspector = inspect(connection)

    if not _column_exists(inspector, "users", "privacypolicy_termsandconditions_consent"):
        return

    op.execute(
        sa.text(
            "UPDATE users SET privacypolicy_termsandconditions_consent = false "
            "WHERE privacypolicy_termsandconditions_consent IS NULL"
        )
    )
    op.alter_column(
        "users",
        "privacypolicy_termsandconditions_consent",
        existing_type=sa.Boolean(),
        nullable=False,
        server_default=sa.text("false"),
    )
