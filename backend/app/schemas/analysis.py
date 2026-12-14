from pydantic import BaseModel, Field, field_validator

from app.models.enums import Dimension


class StartAnalysisRequest(BaseModel):
    company_ids: list[str] | None = None
    # 可选：只使用企业部分文件参与分析；不传则使用全部已解析有效文件
    company_file_ids: dict[str, list[str]] | None = None
    dimensions: list[str] = Field(
        default_factory=lambda: [Dimension.TEXT.value, Dimension.PERSONNEL.value, Dimension.PRICE.value]
    )
    exclude_tender_public_content: bool = True
    confirm_partial: bool = False

    @field_validator("dimensions")
    @classmethod
    def validate_dimensions(cls, value: list[str]) -> list[str]:
        allowed = {d.value for d in Dimension}
        invalid = set(value) - allowed
        if invalid:
            raise ValueError(f"不支持的分析维度: {', '.join(sorted(invalid))}")
        if not value:
            raise ValueError("至少选择一个分析维度")
        return list(dict.fromkeys(value))


class ReviewRequest(BaseModel):
    # pending 用于「撤回本次审核」：追加一条记录把状态改回待审核，历史记录不删除也不修改。
    status: str = Field(pattern="^(pending|confirmed|excluded|undecided)$")
    comment: str | None = None
    # 「排除并记为模板」：当前结论是 excluded 时生效
    learn_as_template: bool = False
    template_scope: str = Field(default="project", pattern="^(project|global)$")


class ClusterReviewRequest(BaseModel):
    """按线索审核：一次操作覆盖同一线索下的全部证据。"""

    evidence_ids: list[str] = Field(min_length=1)
    status: str = Field(pattern="^(confirmed|excluded|undecided)$")
    comment: str | None = Field(default=None, max_length=1000)
    skip_reviewed: bool = Field(default=True)


class BatchReviewRequest(BaseModel):
    """三栏证据的批量审核：对一组证据套用同一个结论。"""

    evidence_ids: list[str] = Field(min_length=1)
    status: str = Field(pattern="^(confirmed|excluded|undecided|pending)$")
    comment: str | None = Field(default=None, max_length=1000)
