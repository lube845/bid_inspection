from pydantic import BaseModel, Field


CATEGORY_PATTERN = "^(price_format|qualification|commercial|technical)$"
CHECK_KIND_PATTERN = (
    "^(control_price|boq_sum|keyword_group|numeric_min|blind_bid|keyword_presence|llm_semantic)$"
)


class ComplianceRuleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    category: str = Field(default="commercial", pattern=CATEGORY_PATTERN)
    check_kind: str = Field(default="keyword_presence", pattern=CHECK_KIND_PATTERN)
    is_critical: bool = True
    enabled: bool = True
    keywords: list[str] | None = None
    config_json: dict | None = None
    tender_requirement: str = Field(default="", max_length=4000)
    rule_code: str | None = Field(default=None, max_length=64)
    sort_order: int | None = None


class ComplianceRuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, pattern=CATEGORY_PATTERN)
    check_kind: str | None = Field(default=None, pattern=CHECK_KIND_PATTERN)
    is_critical: bool | None = None
    enabled: bool | None = None
    keywords: list[str] | None = None
    config_json: dict | None = None
    tender_requirement: str | None = Field(default=None, max_length=4000)
    rule_code: str | None = Field(default=None, max_length=64)
    sort_order: int | None = None


class ComplianceReviewRequest(BaseModel):
    manual_status: str | None = Field(
        default=None, pattern="^(pass|warn|fail)$"
    )
    manual_note: str = Field(default="", max_length=2000)
