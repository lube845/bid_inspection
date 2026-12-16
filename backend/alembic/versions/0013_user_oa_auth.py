"""user oa auth

Revision ID: 0013_user_oa_auth
Revises: 0012_project_control_price
Create Date: 2026-12-16 00:00:00.000000

- ``app_user.auth_source``：账号来源（local / oa），默认 local。
- ``app_user.department``：部门（OA 账号从 OA 同步），默认空字符串。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0013_user_oa_auth"
down_revision: Union[str, None] = "0012_project_control_price"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("app_user"):
        return set()
    return {column["name"] for column in inspector.get_columns("app_user")}


def upgrade() -> None:
    existing = _existing_columns()
    to_add = [
        column
        for column in (
            sa.Column("auth_source", sa.String(16), nullable=False, server_default="local"),
            sa.Column("department", sa.String(128), nullable=False, server_default=""),
        )
        if column.name not in existing
    ]
    if not to_add:
        return
    with op.batch_alter_table("app_user", schema=None) as batch_op:
        for column in to_add:
            batch_op.add_column(column)


def downgrade() -> None:
    existing = _existing_columns()
    to_drop = [name for name in ("auth_source", "department") if name in existing]
    if not to_drop:
        return
    with op.batch_alter_table("app_user", schema=None) as batch_op:
        for name in to_drop:
            batch_op.drop_column(name)
