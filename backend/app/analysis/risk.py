"""可解释的风险等级规则.

风险等级由确定性规则计算，每个等级都带原因说明；大模型不参与风险分计算。
阈值由分析任务启动时的规则快照提供（analysis_config["thresholds"]），缺失时回落
到部署配置的默认值，便于在「检测规则管理」中配置化调整。
"""

from app.analysis.thresholds import threshold
from app.models.enums import RiskLevel

_ORDER = {
    RiskLevel.NONE.value: 0,
    RiskLevel.LOW.value: 1,
    RiskLevel.MEDIUM.value: 2,
    RiskLevel.HIGH.value: 3,
}

_DEFAULTS = {
    "risk_text_high_similarity": 0.80,
    "risk_text_medium_similarity": 0.60,
    "risk_personnel_high_count": 3,
    "risk_personnel_medium_count": 1,
}


def max_risk(*levels: str) -> str:
    return max(levels, key=lambda level: _ORDER.get(level, 0)) if levels else RiskLevel.NONE.value


def _rule(thresholds: dict | None, key: str):
    return threshold(thresholds, key, _DEFAULTS[key])


def text_risk(
    weighted_similarity: float,
    evidence_count: int,
    thresholds: dict | None = None,
) -> tuple[str, list[str]]:
    """按组合加权相似度定级。

    v5 起不再用「证据条数 + 单条最高相似度」双门槛：分数与等级同源，避免
    出现「加权 82% 却是低等级」这类自相矛盾的展示。无有效证据直接判无。
    """
    if evidence_count <= 0 or weighted_similarity <= 0:
        return RiskLevel.NONE.value, []
    high = _rule(thresholds, "risk_text_high_similarity")
    medium = _rule(thresholds, "risk_text_medium_similarity")
    if weighted_similarity >= high:
        return RiskLevel.HIGH.value, [
            f"文本加权相似度 {weighted_similarity:.0%}（阈值 {high:.0%}），"
            f"有效证据 {evidence_count} 条"
        ]
    if weighted_similarity >= medium:
        return RiskLevel.MEDIUM.value, [
            f"文本加权相似度 {weighted_similarity:.0%}（阈值 {medium:.0%}），"
            f"有效证据 {evidence_count} 条"
        ]
    return RiskLevel.LOW.value, [
        f"文本加权相似度 {weighted_similarity:.0%}，有效证据 {evidence_count} 条"
    ]


def personnel_risk(
    exact_count: int,
    similar_count: int,
    thresholds: dict | None = None,
    *,
    strong_anchor_count: int = 0,
) -> tuple[str, list[str]]:
    reasons: list[str] = []
    high_count = _rule(thresholds, "risk_personnel_high_count")
    medium_count = _rule(thresholds, "risk_personnel_medium_count")
    # 强身份锚点（相同身份证号/执业证书/手机号）是比“同名”更强的信号：
    # 命中任意一条即可直接把人员维度提升为高风险。
    if strong_anchor_count > 0:
        return RiskLevel.HIGH.value, [
            f"人员身份强锚点命中 {strong_anchor_count} 条（相同身份证号/执业证书/手机号）"
        ]
    if exact_count >= high_count:
        return RiskLevel.HIGH.value, [f"重复人员姓名 {exact_count} 人（阈值 {high_count} 人）"]
    if exact_count >= medium_count:
        return RiskLevel.MEDIUM.value, [f"重复人员姓名 {exact_count} 人（阈值 {medium_count} 人）"]
    if similar_count >= 1:
        return RiskLevel.LOW.value, [f"疑似相似姓名 {similar_count} 人"]
    return RiskLevel.NONE.value, reasons


def price_risk(severities: list[str]) -> tuple[str, list[str]]:
    """组合价格风险等级。

    所有非质量类的价格证据都按严重度计入，包括总报价规则以及清单明细的
    ``line_item_duplicate`` / ``line_item_proportional``。调用方在汇总前已排除
    ``QUALITY_RULES``（大小写不一致、总价与分项汇总不符等单家质量项）。
    """
    level = max_risk(*severities) if severities else RiskLevel.NONE.value
    reasons = [] if level == RiskLevel.NONE.value else [f"涉及 {len(severities)} 条价格异常规则"]
    return level, reasons


def overall_risk(text: str, personnel: str, price: str) -> str:
    return max_risk(text, personnel, price)
