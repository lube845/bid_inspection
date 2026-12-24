"""compliance review

Revision ID: 0014_compliance_review
Revises: 0013_user_oa_auth
Create Date: 2026-12-21 00:00:00.000000

- ``compliance_rule``：项目级合规审查清单（内置硬规则 / 招标提取 / 自定义）；
- ``compliance_result``：规则 × 企业维度的机器预审结论与专家人工裁定。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

LONG_TEXT = sa.Text().with_variant(mysql.LONGTEXT(), "mysql")


revision: str = "0014_compliance_review"
down_revision: Union[str, None] = "0013_user_oa_auth"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())

    if not inspector.has_table("compliance_rule"):
        op.create_table(
            "compliance_rule",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("project_id", sa.String(length=36), nullable=False),
            sa.Column("category", sa.String(length=32), nullable=False),
            sa.Column("rule_code", sa.String(length=64), nullable=True),
            sa.Column("name", sa.String(length=200), nullable=False),
            sa.Column("is_critical", sa.Boolean(), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("check_kind", sa.String(length=32), nullable=False),
            sa.Column("config_json", sa.JSON(), nullable=True),
            sa.Column("tender_requirement", LONG_TEXT, nullable=False),
            sa.Column("tender_source", sa.JSON(), nullable=True),
            sa.Column("sort_order", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        with op.batch_alter_table("compliance_rule", schema=None) as batch_op:
            batch_op.create_index(
                batch_op.f("ix_compliance_rule_project_id"), ["project_id"], unique=False
            )

    if not inspector.has_table("compliance_result"):
        op.create_table(
            "compliance_result",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("project_id", sa.String(length=36), nullable=False),
            sa.Column("rule_id", sa.String(length=36), nullable=False),
            sa.Column("company_id", sa.String(length=36), nullable=False),
            sa.Column("auto_status", sa.String(length=16), nullable=False),
            sa.Column("summary", sa.String(length=255), nullable=False),
            sa.Column("bid_source", sa.JSON(), nullable=True),
            sa.Column("evidence_json", sa.JSON(), nullable=True),
            sa.Column("manual_status", sa.String(length=16), nullable=True),
            sa.Column("manual_note", LONG_TEXT, nullable=False),
            sa.Column("reviewed_by", sa.String(length=36), nullable=True),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(
                ["rule_id"], ["compliance_rule.id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(["company_id"], ["company.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["reviewed_by"], ["app_user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "rule_id", "company_id", name="uq_compliance_result_rule_company"
            ),
        )
        with op.batch_alter_table("compliance_result", schema=None) as batch_op:
            batch_op.create_index(
                batch_op.f("ix_compliance_result_project_id"),
                ["project_id"],
                unique=False,
            )
            batch_op.create_index(
                batch_op.f("ix_compliance_result_rule_id"), ["rule_id"], unique=False
            )
            batch_op.create_index(
                batch_op.f("ix_compliance_result_company_id"),
                ["company_id"],
                unique=False,
            )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("compliance_result"):
        op.drop_table("compliance_result")
    if inspector.has_table("compliance_rule"):
        op.drop_table("compliance_rule")
