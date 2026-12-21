"""compliance rule unique code per project

Revision ID: 0015_compliance_rule_unique
Revises: 0014_compliance_review
Create Date: 2026-12-21 00:00:00.000000

- 为 ``compliance_rule`` 增加 ``(project_id, rule_code)`` 唯一约束，防止并发首次
  访问时重复插入内置规则；``rule_code`` 为 NULL 的自定义/招标提取规则在
  PostgreSQL 与 SQLite 中均互不冲突。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0015_compliance_rule_unique"
down_revision: Union[str, None] = "0014_compliance_review"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UNIQUE_NAME = "uq_compliance_rule_project_code"


def _has_unique(inspector) -> bool:
    for constraint in inspector.get_unique_constraints("compliance_rule"):
        columns = set(constraint.get("column_names") or [])
        if constraint.get("name") == UNIQUE_NAME or columns == {
            "project_id",
            "rule_code",
        }:
            return True
    for index in inspector.get_indexes("compliance_rule"):
        columns = set(index.get("column_names") or [])
        if index.get("name") == UNIQUE_NAME or (
            index.get("unique") and columns == {"project_id", "rule_code"}
        ):
            return True
    return False


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("compliance_rule"):
        return
    if _has_unique(inspector):
        return
    with op.batch_alter_table("compliance_rule", schema=None) as batch_op:
        batch_op.create_unique_constraint(
            UNIQUE_NAME, ["project_id", "rule_code"]
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("compliance_rule"):
        return
    if not _has_unique(inspector):
        return
    with op.batch_alter_table("compliance_rule", schema=None) as batch_op:
        batch_op.drop_constraint(UNIQUE_NAME, type_="unique")
