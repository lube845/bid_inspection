from datetime import datetime

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utcnow, LONG_TEXT
from app.models.enums import PairStatus, RiskLevel, TaskStatus


class AnalysisTask(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "analysis_task"

    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True
    )
    task_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=TaskStatus.QUEUED.value, index=True
    )
    analysis_config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    tender_file_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    company_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 任务完成时的项目输入快照（公司/文件集合、页数/字数、算法版本），
    # 之后任何增删文件或重新解析都通过它判断结果是否过期。
    input_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    progress: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 本次任务使用的模板库片段（id 列表 + 捕获时间）。单独存列而不是塞进
    # analysis_config：任务详情会把 analysis_config 整个下发，片段列表可能很大。
    template_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    error_message: Mapped[str | None] = mapped_column(LONG_TEXT, nullable=True)

    project = relationship("Project", back_populates="tasks")
    pairs = relationship(
        "ComparisonPair", back_populates="task", cascade="all, delete-orphan"
    )
    company_snapshots = relationship(
        "AnalysisCompanySnapshot", back_populates="task", cascade="all, delete-orphan"
    )
    logs = relationship(
        "AnalysisTaskLog", back_populates="task", cascade="all, delete-orphan",
        order_by="AnalysisTaskLog.created_at",
    )


class AnalysisTaskLog(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "analysis_task_log"

    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("analysis_task.id", ondelete="CASCADE"), nullable=False, index=True
    )
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="info")
    message: Mapped[str] = mapped_column(LONG_TEXT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    task = relationship("AnalysisTask", back_populates="logs")


class AnalysisCompanySnapshot(Base, UUIDPrimaryKeyMixin):
    """分析快照：记录本次分析中每家企业使用的文件版本与逻辑标书版本。"""

    __tablename__ = "analysis_company_snapshot"

    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("analysis_task.id", ondelete="CASCADE"), nullable=False, index=True
    )
    company_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    logical_document_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    file_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    files: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    total_pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    complete: Mapped[bool] = mapped_column(default=True, nullable=False)

    task = relationship("AnalysisTask", back_populates="company_snapshots")


class ComparisonPair(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "comparison_pair"
    __table_args__ = (
        UniqueConstraint(
            "analysis_task_id", "company_a_id", "company_b_id", name="uq_pair_task_companies"
        ),
    )

    analysis_task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("analysis_task.id", ondelete="CASCADE"), nullable=False, index=True
    )
    company_a_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    company_b_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    # 文本组合级指标：加权相似度 = Σ(similarity × effective_chars) / Σ effective_chars
    weighted_similarity: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    max_similarity: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    matched_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    text_risk: Mapped[str] = mapped_column(String(16), nullable=False, default=RiskLevel.NONE.value)
    personnel_risk: Mapped[str] = mapped_column(String(16), nullable=False, default=RiskLevel.NONE.value)
    price_risk: Mapped[str] = mapped_column(String(16), nullable=False, default=RiskLevel.NONE.value)
    # 文件级取证：同一份文件被两家提交 / 文档元数据同源。它独立于三个分析维度，
    # 但必须参与综合风险——否则一条 high 的文件指纹证据会被价格阶段的重算覆盖掉。
    forensic_risk: Mapped[str] = mapped_column(
        String(16), nullable=False, default=RiskLevel.NONE.value
    )
    overall_risk: Mapped[str] = mapped_column(String(16), nullable=False, default=RiskLevel.NONE.value)
    risk_reasons: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PairStatus.PENDING.value
    )
    error_message: Mapped[str | None] = mapped_column(LONG_TEXT, nullable=True)

    task = relationship("AnalysisTask", back_populates="pairs")
    evidences = relationship(
        "ComparisonEvidence", back_populates="pair", cascade="all, delete-orphan"
    )
    results = relationship(
        "AnalysisPairResult", back_populates="pair", cascade="all, delete-orphan"
    )


class TextSimilarityResult(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """文本块对的 Jaccard 精确计算结果（方案 12.1 text_similarity_result）.

    每个企业组合下，通过候选召回并完成局部对齐的文本块对保存一条记录。
    原始 Shingle 集合不落库，可通过 chunk 指纹和算法版本重新计算。
    """

    __tablename__ = "text_similarity_result"

    analysis_task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("analysis_task.id", ondelete="CASCADE"), nullable=False, index=True
    )
    pair_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("comparison_pair.id", ondelete="CASCADE"), nullable=False, index=True
    )
    company_a_id: Mapped[str] = mapped_column(String(36), nullable=False)
    company_b_id: Mapped[str] = mapped_column(String(36), nullable=False)
    chunk_a_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    chunk_b_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    file_a_id: Mapped[str] = mapped_column(String(36), nullable=False)
    file_b_id: Mapped[str] = mapped_column(String(36), nullable=False)
    jaccard_similarity: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    effective_similarity: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    containment: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    intersection_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    union_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    effective_intersection_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    effective_union_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    baseline_ratio: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    matched_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_local_ratio: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    excluded_by_tender: Mapped[bool] = mapped_column(default=False, nullable=False)
    localization_status: Mapped[str] = mapped_column(String(16), nullable=False, default="local")
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    result_status: Mapped[str] = mapped_column(String(16), nullable=False, default="completed")


class AnalysisPairResult(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "analysis_pair_result"

    pair_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("comparison_pair.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dimension: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    metrics: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    message: Mapped[str | None] = mapped_column(LONG_TEXT, nullable=True)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    pair = relationship("ComparisonPair", back_populates="results")
