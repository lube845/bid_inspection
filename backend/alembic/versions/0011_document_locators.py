"""document locators: Excel sheet name and DOCX section path

Revision ID: 0011_document_locators
Revises: 0010_text_v5_staleness
Create Date: 2026-12-12 00:00:00.000000

- ``document_page.sheet_name``：Excel 每个工作表映射为一页，保留工作表名，
  证据位置可展示为「Sheet: 报价明细 · 第 2 页」。
- ``document_block.section_path``：DOCX 解析期记录的章节路径（如
  「第三章 技术方案 > 3.2 施工组织」），供证据三栏定位与 Excel 导出使用。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0011_document_locators"
down_revision: Union[str, None] = "0010_text_v5_staleness"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("document_page", schema=None) as batch_op:
        batch_op.add_column(sa.Column("sheet_name", sa.String(length=255), nullable=True))
    with op.batch_alter_table("document_block", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("section_path", sa.String(length=1024), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("document_block", schema=None) as batch_op:
        batch_op.drop_column("section_path")
    with op.batch_alter_table("document_page", schema=None) as batch_op:
        batch_op.drop_column("sheet_name")
