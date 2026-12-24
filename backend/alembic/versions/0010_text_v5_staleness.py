"""text engine v5 metrics and analysis input snapshot

Revision ID: 0010_text_v5_staleness
Revises: 0009_drop_evidence_assignment
Create Date: 2026-12-11 00:00:00.000000

- ``analysis_task.input_snapshot``：任务完成时的输入快照，用于结果过期检测
  （公司/文件集合、解析页数与字数、算法版本）。
- ``comparison_pair.weighted_similarity / max_similarity / matched_chars``：
  v5 文本引擎的组合级指标；等级按加权相似度计算，同时供界面与报告展示。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0010_text_v5_staleness"
down_revision: Union[str, None] = "0009_drop_evidence_assignment"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _json_empty_default():
    """MySQL 8 的 JSON 列不接受字面量 DEFAULT，需使用表达式默认值。"""
    if op.get_bind().dialect.name == "mysql":
        return sa.text("(JSON_OBJECT())")
    return sa.text("'{}'")


def upgrade() -> None:
    with op.batch_alter_table("analysis_task", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "input_snapshot",
                sa.JSON(),
                nullable=False,
                server_default=_json_empty_default(),
            )
        )
    with op.batch_alter_table("comparison_pair", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "weighted_similarity",
                sa.Float(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch_op.add_column(
            sa.Column(
                "max_similarity",
                sa.Float(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch_op.add_column(
            sa.Column(
                "matched_chars",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("comparison_pair", schema=None) as batch_op:
        batch_op.drop_column("matched_chars")
        batch_op.drop_column("max_similarity")
        batch_op.drop_column("weighted_similarity")
    with op.batch_alter_table("analysis_task", schema=None) as batch_op:
        batch_op.drop_column("input_snapshot")
