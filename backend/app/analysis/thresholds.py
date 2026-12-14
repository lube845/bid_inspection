"""分析阈值读取。

检测引擎的阈值优先取「分析任务启动时的规则快照」（analysis_config["thresholds"]），
缺失或非法时回落到部署配置（core/config.py）的默认值。这样历史任务即使在规则
被修改之后重跑，用的仍然是启动时的那一版规则。
"""

from app.core.config import settings


def threshold(thresholds: dict | None, key: str, default=None):
    """从阈值快照取一个数值；快照缺失、值为空或类型不符时返回 default。"""
    if thresholds:
        value = thresholds.get(key)
        if value is not None:
            try:
                if isinstance(default, bool):
                    return bool(value)
                if isinstance(default, float):
                    return float(value)
                if isinstance(default, int):
                    return int(value)
                return value
            except (TypeError, ValueError):
                return default
    return default


def text_thresholds(thresholds: dict | None) -> dict:
    """文本相似维度使用的阈值集合。"""
    return {
        "text_similarity": threshold(
            thresholds, "text_similarity", settings.text_similarity_threshold
        ),
        "text_min_match_chars": threshold(
            thresholds, "text_min_match_chars", settings.text_min_match_chars
        ),
        "text_min_block_chars": threshold(
            thresholds, "text_min_block_chars", settings.text_min_block_chars
        ),
        "text_chunk_target_min": threshold(
            thresholds, "text_chunk_target_min", settings.text_chunk_target_min
        ),
        "text_chunk_target_max": threshold(
            thresholds, "text_chunk_target_max", settings.text_chunk_target_max
        ),
        "text_chunk_max_chars": threshold(
            thresholds, "text_chunk_max_chars", settings.text_chunk_max_chars
        ),
        "text_chunk_min_chars": threshold(
            thresholds, "text_chunk_min_chars", settings.text_chunk_min_chars
        ),
        "text_shingle_size": threshold(
            thresholds, "text_shingle_size", settings.text_shingle_size
        ),
        "text_minhash_num_perm": threshold(
            thresholds, "text_minhash_num_perm", settings.text_minhash_num_perm
        ),
        "text_lsh_threshold": threshold(
            thresholds, "text_lsh_threshold", settings.text_lsh_threshold
        ),
        "max_candidate_pairs": threshold(
            thresholds, "max_candidate_pairs", settings.max_candidate_pairs
        ),
        "max_matches_per_pair": threshold(
            thresholds, "max_matches_per_pair", settings.max_matches_per_pair
        ),
        # 相邻证据融合：两侧间隔不超过该字符数时合并成连续片段
        "merge_gap_chars": threshold(
            thresholds, "merge_gap_chars", settings.merge_gap_chars
        ),
        # 跨章节类型（技术标/商务标等）的命中需要达到的长度才成证据
        "text_cross_type_guard_chars": threshold(
            thresholds, "text_cross_type_guard_chars", 120
        ),
        "tender_exclusion_ratio": threshold(thresholds, "tender_exclusion_ratio", 0.85),
        # 文本风险按加权相似度定级
        "risk_text_high_similarity": threshold(
            thresholds, "risk_text_high_similarity", settings.text_weighted_high_threshold
        ),
        "risk_text_medium_similarity": threshold(
            thresholds, "risk_text_medium_similarity", settings.text_weighted_medium_threshold
        ),
        # 批次共同模板：至少几家企业共现 + 信息量上限 + 长段豁免
        "template_min_companies": threshold(
            thresholds, "template_min_companies", 3
        ),
        "template_max_informativeness": threshold(
            thresholds, "template_max_informativeness", 0.12
        ),
        "template_max_chars_guard": threshold(
            thresholds, "template_max_chars_guard", 200
        ),
    }


def price_thresholds(thresholds: dict | None) -> dict:
    """价格异常维度使用的阈值集合。"""
    return {
        "price_cv": threshold(thresholds, "price_cv", settings.price_cv_threshold),
        "price_close_deviation": threshold(
            thresholds, "price_close_deviation", settings.price_close_deviation
        ),
        "price_sequence_tolerance": threshold(
            thresholds, "price_sequence_tolerance", settings.price_sequence_tolerance
        ),
        # 逐项单价雷同：共同分项数 / 完全相同条数 / 相同比例三条门槛
        "price_line_item_min_shared": threshold(
            thresholds, "price_line_item_min_shared", 5
        ),
        "price_line_item_min_identical": threshold(
            thresholds, "price_line_item_min_identical", 4
        ),
        "price_line_item_min_ratio": threshold(
            thresholds, "price_line_item_min_ratio", 0.6
        ),
        # 价格比对矩阵：同项单价被视为「完全相同」的容差（相对值），
        # 以及与同项中位价偏差超过多少判为「偏离」
        "price_line_item_identical_tolerance": threshold(
            thresholds, "price_line_item_identical_tolerance", 0.0001
        ),
        "price_matrix_outlier_ratio": threshold(
            thresholds, "price_matrix_outlier_ratio", 0.3
        ),
        # 逐项单价「等比例系数浮动」：共同分项的最少数量、中位数偏离 1.0 的
        # 最小幅度、围绕中位数的相对容差、命中条数与命中占比门槛
        "price_proportional_min_shared": threshold(
            thresholds, "price_proportional_min_shared", 5
        ),
        "price_proportional_min_ratio_diff": threshold(
            thresholds, "price_proportional_min_ratio_diff", 0.005
        ),
        "price_proportional_tolerance": threshold(
            thresholds, "price_proportional_tolerance", 0.01
        ),
        "price_proportional_min_count": threshold(
            thresholds, "price_proportional_min_count", 4
        ),
        "price_proportional_min_ratio": threshold(
            thresholds, "price_proportional_min_ratio", 0.6
        ),
        # 单家「申报总价 vs 分项汇总」质量项：相对偏差容差（>= 0）
        "price_total_sum_tolerance": threshold(
            thresholds, "price_total_sum_tolerance", 0.02
        ),
        # 尾数特征：特殊尾数取值与尾数集中的最少家数
        "special_tail": threshold(
            thresholds, "special_tail", ["888", "999", "998"]
        ),
        "tail_concentration_min_count": threshold(
            thresholds, "tail_concentration_min_count", 3
        ),
        # 常见的取整尾数（整数万元等）默认忽略，避免整批报价都被报「尾数集中」
        "common_tail_values": threshold(
            thresholds, "common_tail_values", ["000", "500"]
        ),
        # 单家大小写金额一致性检查（质量项，不计入组合价格风险）
        "price_amount_case_consistency": threshold(
            thresholds, "price_amount_case_consistency", True
        ),
    }


def personnel_thresholds(thresholds: dict | None) -> dict:
    """人员重复维度使用的阈值集合。"""
    return {
        "similar_name_ratio": threshold(thresholds, "similar_name_ratio", 0.85),
        # 关键岗位范围：为空表示不按岗位筛选，全部岗位都参与比对。
        # 非空时只保留岗位命中这些关键词（子串匹配）的人员。
        "key_positions": threshold(thresholds, "key_positions", []) or [],
    }
