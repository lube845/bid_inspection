"""project control price

Revision ID: 0012_project_control_price
Revises: 0011_document_locators
Create Date: 2026-12-15 00:00:00.000000

- ``project.control_price``：招标控制价（元），可空；用于价格比对页展示
  相对控制价的下浮/上浮率，并标记超过控制价的报价。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0012_project_control_price"
down_revision: Union[str, None] = "0011_document_locators"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("project", schema=None) as batch_op:
        batch_op.add_column(sa.Column("control_price", sa.Numeric(18, 2), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("project", schema=None) as batch_op:
        batch_op.drop_column("control_price")
