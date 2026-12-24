"""合规审查（标书符合性检测）的规则与预审结果.

- :class:`ComplianceRule`：项目级审查清单，默认内置 5 条硬规则，也可从招标
  文件抽取条款或人工新增；
- :class:`ComplianceResult`：规则 × 企业维度的机器预审结论；专家的人工裁定
  单独存放在 ``manual_*`` 字段，重跑预审只刷新机器结论，绝不覆盖人工裁定。
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, LONG_TEXT


class ComplianceRule(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "compliance_rule"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "rule_code",
            name="uq_compliance_rule_project_code",
        ),
    )

    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # price_format（报价与形式红线）/ qualification（资格性审查）
    # / commercial（商务符合性）/ technical（技术实质性）
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="commercial")
    rule_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # ★ 废标项
    is_critical: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # builtin / tender / custom
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="builtin")
    # control_price / boq_sum / keyword_group / numeric_min / blind_bid / keyword_presence
    check_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, default="keyword_presence"
    )
    config_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    tender_requirement: Mapped[str] = mapped_column(LONG_TEXT, nullable=False, default="")
    # {"file_id", "file_name", "page_index"}
    tender_source: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ComplianceResult(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "compliance_result"
    __table_args__ = (
        UniqueConstraint(
            "rule_id", "company_id", name="uq_compliance_result_rule_company"
        ),
    )

    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("compliance_rule.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    company_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    auto_status: Mapped[str] = mapped_column(String(16), nullable=False, default="warn")
    summary: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # {"file_id", "file_name", "page_index", "snippet"}
    bid_source: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    evidence_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    manual_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    manual_note: Mapped[str] = mapped_column(LONG_TEXT, nullable=False, default="")
    reviewed_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("app_user.id"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    evaluated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
