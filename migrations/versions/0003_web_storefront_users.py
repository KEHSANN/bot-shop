"""Support independent web storefront users (nullable telegram_id, email, password_hash, full_name).

Revision ID: 0003_web_storefront_users
Revises: 0002_user_language_selected
Create Date: 2026-12-02 21:00:00
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_web_storefront_users"
down_revision: Union[str, None] = "0002_user_language_selected"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("users", "telegram_id", existing_type=sa.BigInteger(), nullable=True)
    op.add_column("users", sa.Column("email", sa.String(length=255), nullable=True))
    op.add_column("users", sa.Column("password_hash", sa.String(length=255), nullable=True))
    op.add_column("users", sa.Column("full_name", sa.String(length=128), nullable=True))
    op.create_index("ix_users_email", "users", ["email"], unique=True)
    op.create_check_constraint(
        "user_identity_present",
        "users",
        "telegram_id IS NOT NULL OR email IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_constraint("user_identity_present", "users", type_="check")
    op.drop_index("ix_users_email", table_name="users")
    op.drop_column("users", "full_name")
    op.drop_column("users", "password_hash")
    op.drop_column("users", "email")
    op.alter_column("users", "telegram_id", existing_type=sa.BigInteger(), nullable=False)
