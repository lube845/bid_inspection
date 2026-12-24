"""检测规则版本管理。

一条记录 = 某个检测维度的某一版参数。修改规则时不覆盖旧记录，而是新建一条版本；
同一维度同时只有一条 active 版本，旧版本转 archived 保留，保证历史分析任务仍能
追溯到启动时使用的规则版本（PRD 4.13.3 / 5.4）。

规则参数保存在数据库里，部署配置（core/config.py）只在首次初始化时作为种子。
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import DetectionRuleVersion, User
from app.models.base import utcnow
from app.models.enums import RuleStatus
from app.services.ocr import BAIDU_LANGUAGE_TYPES, MAX_RAW_FILE_MB


class RuleError(Exception):
    """检测规则相关的业务校验错误。"""


# 各维度的参数目录。键名刻意与 core/config.py 中的设置同名，使解析出的阈值
# 结构与历史分析任务 analysis_config["thresholds"] 保持一致。
TEXT_PARAMS = {
    "text_similarity": 0.6,
    "text_min_match_chars": 40,
    "text_min_block_chars": 50,
    # 按规范化字符数每 150～400 字切块，切点与段落边界无关
    "text_chunk_target_min": 150,
    "text_chunk_target_max": 400,
    "text_chunk_max_chars": 400,
    "text_chunk_min_chars": 150,
    # 字符级 Shingle，不依赖中文分词；3-gram 对少量标点/空格变化有容忍度
    "text_shingle_size": 3,
    "max_candidate_pairs": 800,
    "max_matches_per_pair": 100,
    # 相邻证据融合：两侧间隔不超过该字符数时合并为连续片段
    "merge_gap_chars": 60,
    # 招标文件公共内容排除：命中招标文件的 3-gram 占比达到该值即标记豁免，
    # 权重始终按实际占比连续扣减
    "tender_exclusion_ratio": 0.85,
    # 批次共同模板：至少几家企业共现、信息量上限、长段豁免长度
    "template_min_companies": 3,
    "template_max_informativeness": 0.12,
    "template_max_chars_guard": 200,
    # 跨章节类型命中（技术标 vs 商务标等）需达到的长度才成证据
    "text_cross_type_guard_chars": 120,
    # 结构指纹：至少几个非公共标题按同序命中、占各自标题的比例、表格门槛
    "structure_min_titles": 3,
    "structure_title_ratio": 0.5,
    "structure_table_min": 3,
    # 文本风险按加权相似度定级（高 / 中两个阈值均可配置）
    "risk_text_high_similarity": 0.80,
    "risk_text_medium_similarity": 0.60,
}

PERSONNEL_PARAMS = {
    "similar_name_ratio": 0.85,
    "name_match_modes": ["exact", "similar"],
    # 关键岗位范围：空列表 = 不按岗位筛选（全部岗位参与比对）。
    # 填写后只比对岗位命中这些关键词的人员；改动会在下一次分析任务中生效。
    "key_positions": [],
    "risk_personnel_high_count": 3,
    "risk_personnel_medium_count": 1,
}

PRICE_PARAMS = {
    "price_cv": 0.05,
    "price_close_deviation": 0.01,
    "price_sequence_tolerance": 0.005,
    "special_tail": ["888", "999", "998"],
    "tail_concentration_min_count": 3,
    # 整数万元/整数百元这类取整尾数在采购中很常见，默认不作为「尾数集中」信号
    "common_tail_values": ["000", "500"],
    # 逐项单价雷同（清单明细）：三条门槛同时满足才报
    "price_line_item_min_shared": 5,
    "price_line_item_min_identical": 4,
    "price_line_item_min_ratio": 0.6,
    # 价格比对矩阵：同项单价被视为「完全相同」的相对容差（>= 0）；
    # 与同项中位价的偏差达到该比例时标为「偏离」（0～1）。
    # 矩阵与逐项单价证据共用这一套口径，不另设参数。
    "price_line_item_identical_tolerance": 0.0001,
    "price_matrix_outlier_ratio": 0.3,
    # 逐项单价「等比例系数浮动」：两家共同分项的单价比值围绕某个中位数
    # 系统性缩放。最少共同分项数、中位数偏离 1.0 的最小幅度、围绕中位数
    # 的最大相对容差、最少命中条数与命中占比（0～1）。
    "price_proportional_min_shared": 5,
    "price_proportional_min_ratio_diff": 0.005,
    "price_proportional_tolerance": 0.01,
    "price_proportional_min_count": 4,
    "price_proportional_min_ratio": 0.6,
    # 单家「申报总价 vs 分项汇总」校验：相对偏差超过该比例时提示（>= 0）。
    # 这是单家质量项，不参与组合串标价格风险。
    "price_total_sum_tolerance": 0.02,
    # 单家大小写金额一致性（质量项）
    "price_amount_case_consistency": True,
}

# OCR 识别属于解析期设置，不参与比对判定，但同样走规则版本管理：
# 开关、调用方式与凭据都有版本记录，改动可追溯。
OCR_PARAMS = {
    # 是否启用 OCR：只影响没有原生文本层的扫描页
    "ocr_enabled": False,
    # 调用方式，V1 只提供百度 OCR
    "ocr_provider": "baidu",
    # 百度智能云 OCR 凭据（API Key / Secret Key），对外展示时脱敏
    "baidu_api_key": "",
    "baidu_secret_key": "",
    "baidu_language_type": "CHN_ENG",
    "baidu_detect_direction": True,
    "baidu_probability": False,
    "ocr_timeout_seconds": 60,
    # 单次 OCR 上传的原始文件大小上限（MB），超过时 PDF 自动拆分成多个文件
    "ocr_max_file_mb": 6,
    # 通用外部 OCR 容器协议（OCR_PROVIDER=http 时使用）
    "ocr_endpoint": "",
    "ocr_api_token": "",
}

# 语义查重同样属于二阶段增强能力：默认关闭，不加载任何本地模型；启用后把
# 文本分块 POST 给部署方的外部 Embedding 服务（OpenAI 兼容协议）。
SEMANTIC_PARAMS = {
    "semantic_enabled": False,
    "semantic_provider": "none",
    "semantic_endpoint": "",
    "semantic_model": "",
    "semantic_api_key": "",
    "semantic_min_score": 0.85,
    "semantic_top_k": 20,
    "semantic_timeout_seconds": 30,
}


# 合规审查两套默认 Prompt 的单一来源：compliance_service 直接引用这里，
# 避免“默认提示词”与“系统配置默认值”两处写死导致不一致。
DEFAULT_LLM_EXTRACT_PROMPT = (
    "你是银行招投标评审专家，精通招标文件实质性条款识别与废标风险审查。"
    "请从招标文件中完整提取所有可核验的实质性审查项，不遗漏关键条款，不限制审查项数量。\n\n"
    "提取优先级：\n"
    "1. 带 ★、▲、“实质性要求”“无效投标”“否决”“废标”标记的硬条款；\n"
    "2. 关键资格条件（营业执照、资质等级、业绩、人员、社保、纳税、保证金等）；\n"
    "3. 商务条款（质保期/保修期、工期/交货期、付款方式与比例、投标有效期等）；\n"
    "4. 核心技术指标、参数下限或强制配置要求；\n"
    "5. 报价红线（最高限价、报价唯一性、税率、币种、大小写金额等）。\n"
    "忽略装订、封面排版、页码格式、目录样式等非实质性细枝末节。\n\n"
    "每条审查项须给出可核验的招标原文要求与页码，关键词用于在投标文件中检索。"
    "只输出 JSON 对象，不要输出 Markdown 代码块或解释文字，格式严格为：\n"
    '{"rules":[{"name":"审查项名称","category":"qualification|commercial|technical|price_format",'
    '"is_critical":true,"tender_requirement":"招标原文要求","page_index":1,'
    '"keywords":["关键词"],"min_value":null,"unit":""}]}\n'
    "其中 category 必须是 qualification/commercial/technical/price_format 之一；"
    "is_critical 为布尔值；没有明确数值要求时 min_value 为 null、unit 为空字符串；"
    '若没有可提取的实质性审查项，输出 {"rules":[]}。'
)

DEFAULT_LLM_REVIEW_PROMPT = (
    "你是银行招投标评审专家，负责逐条核验投标文件对招标要求的响应是否符合。"
    "只能依据用户提供的投标原文片段作出判断，严禁编造原文、页码、附件或未出现的信息；"
    "引用原文必须来自片段。\n\n"
    "三档判别红线：\n"
    "- pass（符合）：投标原文明确作出正面响应，且满足招标要求；\n"
    "- fail（疑似废标/偏离）：仅当投标原文明确给出低于、相反或违背招标要求的承诺或参数时，才判 fail；\n"
    "- warn（待核实）：片段中未提及、信息不全、表述模糊，或需核对扫描件/附件时，一律判 warn；"
    "不得仅因片段未提及就直接判 fail。\n\n"
    "只输出 JSON 对象，不要输出 Markdown 代码块或解释文字，格式严格为：\n"
    '{"status":"pass|warn|fail","summary":"不超过28字的简短结论","reason":"简短判定依据",'
    '"page_index":1,"quote":"原文关键句"}\n'
    "status 必须是 pass/warn/fail 之一；page_index 为提供片段所在页码；"
    'quote 为片段原文关键句，无原文依据时为空字符串。'
)

LLM_PROMPT_MAX_CHARS = 4000

# 大模型（LLM）配置，与语义查重 / OCR 一样走规则版本管理：开关、接口、
# 模型与凭据均可在线配置、留痕并脱敏展示。
LLM_PARAMS = {
    "llm_enabled": False,
    "llm_provider": "none",
    "llm_endpoint": "",
    "llm_model": "",
    "llm_api_key": "",
    "llm_reasoning_effort": "",
    "llm_timeout_seconds": 60,
    "llm_temperature": 0.1,
    "llm_extract_prompt": DEFAULT_LLM_EXTRACT_PROMPT,
    "llm_review_prompt": DEFAULT_LLM_REVIEW_PROMPT,
}

# 行内 OA 登录配置：默认值来自 .env，网页系统配置可在线覆盖并保留版本历史。
OA_PARAMS = {
    "oa_base_url": "",
    "oa_secret_key": "",
    "oa_api_identifier": "",
    "oa_token_expire_minutes": 5,
    "oa_time_offset_seconds": 0,
}

# 业务限额：单项目企业数与单目标文档份数。
LIMITS_PARAMS = {
    "max_companies_per_project": 20,
    "max_documents_per_target": 30,
}

DIMENSION_PARAMS: dict[str, dict] = {
    "text": TEXT_PARAMS,
    "personnel": PERSONNEL_PARAMS,
    "price": PRICE_PARAMS,
    "ocr": OCR_PARAMS,
    "semantic": SEMANTIC_PARAMS,
    "llm": LLM_PARAMS,
    "oa": OA_PARAMS,
    "limits": LIMITS_PARAMS,
}

DIMENSION_LABELS = {
    "text": "文本相似",
    "personnel": "人员重复",
    "price": "价格异常",
    "ocr": "OCR 识别",
    "semantic": "语义查重",
    "llm": "大模型（LLM）",
    "oa": "行内 OA 登录",
    "limits": "业务限额",
}

# 这些参数在 V1.0 只存储与展示，尚未接入检测引擎。
NOT_ENFORCED_PARAMS: dict[str, set[str]] = {}

# 敏感参数：对外只返回脱敏占位符，只有管理员能读写真实值
SENSITIVE_PARAMS = {
    "baidu_api_key",
    "baidu_secret_key",
    "ocr_api_token",
    "semantic_api_key",
    "llm_api_key",
    "oa_secret_key",
}
# 对外契约别名：敏感参数键集合
SECRET_PARAM_KEYS = SENSITIVE_PARAMS
SECRET_MASK = "********"

# OCR / 语义查重 / 大模型属于阶段增强设置：不进入分析任务的规则快照，
# 既避免把调用参数混进分析配置，也避免密钥被写进任务记录。
SNAPSHOT_EXCLUDED_DIMENSIONS = {"ocr", "semantic", "llm", "oa", "limits"}


def default_params(dimension: str) -> dict:
    """该维度的出厂参数（以部署配置为种子）。"""
    if dimension == "text":
        return {
            "text_similarity": settings.text_similarity_threshold,
            "text_min_match_chars": settings.text_min_match_chars,
            "text_min_block_chars": settings.text_min_block_chars,
            "text_chunk_target_min": settings.text_chunk_target_min,
            "text_chunk_target_max": settings.text_chunk_target_max,
            "text_chunk_max_chars": settings.text_chunk_max_chars,
            "text_chunk_min_chars": settings.text_chunk_min_chars,
            "text_shingle_size": settings.text_shingle_size,
            "max_candidate_pairs": settings.max_candidate_pairs,
            "max_matches_per_pair": settings.max_matches_per_pair,
            "merge_gap_chars": settings.merge_gap_chars,
            "tender_exclusion_ratio": 0.85,
            "template_min_companies": 3,
            "template_max_informativeness": 0.12,
            "template_max_chars_guard": 200,
            "text_cross_type_guard_chars": 120,
            # 结构指纹：仅标题一致不成立证据，表格/图片信号才计入
            "structure_min_titles": 3,
            "structure_title_ratio": 0.5,
            "structure_table_min": 3,
            "risk_text_high_similarity": settings.text_weighted_high_threshold,
            "risk_text_medium_similarity": settings.text_weighted_medium_threshold,
        }
    if dimension == "price":
        return {
            "price_cv": settings.price_cv_threshold,
            "price_close_deviation": settings.price_close_deviation,
            "price_sequence_tolerance": settings.price_sequence_tolerance,
            "special_tail": ["888", "999", "998"],
            "tail_concentration_min_count": 3,
            "price_line_item_min_shared": 5,
            "price_line_item_min_identical": 4,
            "price_line_item_min_ratio": 0.6,
            # 价格比对矩阵共用口径
            "price_line_item_identical_tolerance": 0.0001,
            "price_matrix_outlier_ratio": 0.3,
            # 逐项单价等比例系数浮动
            "price_proportional_min_shared": 5,
            "price_proportional_min_ratio_diff": 0.005,
            "price_proportional_tolerance": 0.01,
            "price_proportional_min_count": 4,
            "price_proportional_min_ratio": 0.6,
            # 单家申报总价 vs 分项汇总（质量项）
            "price_total_sum_tolerance": 0.02,
            "price_amount_case_consistency": True,
        }
    if dimension == "ocr":
        return {
            "ocr_enabled": settings.ocr_enabled,
            "ocr_provider": settings.ocr_provider,
            "baidu_api_key": settings.baidu_api_key,
            "baidu_secret_key": settings.baidu_secret_key,
            "baidu_language_type": settings.baidu_language_type,
            "baidu_detect_direction": settings.baidu_detect_direction,
            "baidu_probability": settings.baidu_probability,
            "ocr_timeout_seconds": settings.ocr_timeout_seconds,
            "ocr_max_file_mb": settings.ocr_max_file_mb,
            "ocr_endpoint": settings.ocr_endpoint,
            "ocr_api_token": settings.ocr_api_token,
        }
    if dimension == "semantic":
        return {
            "semantic_enabled": settings.semantic_enabled,
            "semantic_provider": settings.semantic_provider,
            "semantic_endpoint": settings.semantic_endpoint,
            "semantic_model": settings.semantic_model,
            "semantic_api_key": settings.semantic_api_key,
            "semantic_min_score": settings.semantic_min_score,
            "semantic_top_k": settings.semantic_top_k,
            "semantic_timeout_seconds": settings.semantic_timeout_seconds,
        }
    if dimension == "oa":
        base_url = (settings.oa_base_url or "").strip()
        if base_url == "<your_oa_base_url>":
            base_url = ""
        return {
            "oa_base_url": base_url,
            "oa_secret_key": settings.oa_secret_key,
            "oa_api_identifier": settings.oa_api_identifier,
            "oa_token_expire_minutes": settings.oa_token_expire_minutes,
            "oa_time_offset_seconds": settings.oa_time_offset_seconds,
        }
    if dimension == "limits":
        return {
            "max_companies_per_project": settings.max_companies_per_project,
            "max_documents_per_target": settings.max_documents_per_target,
        }
    if dimension == "llm":
        return {
            "llm_enabled": settings.llm_enabled,
            "llm_provider": settings.llm_provider,
            "llm_endpoint": settings.llm_endpoint,
            "llm_model": settings.llm_model,
            "llm_api_key": settings.llm_api_key,
            "llm_reasoning_effort": settings.llm_reasoning_effort,
            "llm_timeout_seconds": settings.llm_timeout_seconds,
            "llm_temperature": settings.llm_temperature,
            "llm_extract_prompt": DEFAULT_LLM_EXTRACT_PROMPT,
            "llm_review_prompt": DEFAULT_LLM_REVIEW_PROMPT,
        }
    return dict(PERSONNEL_PARAMS)


# 算法级参数：升级检测引擎时随全局配置一起切换
ENGINE_PARAM_KEYS = {
    "text_min_block_chars",
    "text_chunk_target_min",
    "text_chunk_target_max",
    "text_chunk_max_chars",
    "text_chunk_min_chars",
    "text_shingle_size",
    "max_candidate_pairs",
    "max_matches_per_pair",
    "merge_gap_chars",
}
# v5 不再使用近似召回；旧版本里的这两个键在升级时移除，避免规则页继续展示
LEGACY_TEXT_ENGINE_KEYS = {"text_minhash_num_perm", "text_lsh_threshold"}


def ensure_engine_version(db: Session, actor: User | None = None) -> DetectionRuleVersion | None:
    """把旧版文本规则升级到当前检测引擎配置。

    判定依据是旧版参数里没有 ``merge_gap_chars``（v5 新增）或仍带 MinHash/LSH
    键；升级时新建一个规则版本并生效，旧版本保留为历史版本。管理员之后调整
    参数不会再触发自动升级。
    """
    active = active_version(db, "text")
    if active is None:
        return None
    params = dict(active.params or {})
    if "merge_gap_chars" in params and not (LEGACY_TEXT_ENGINE_KEYS & params.keys()):
        return None
    for key in LEGACY_TEXT_ENGINE_KEYS:
        params.pop(key, None)
    factory = default_params("text")
    params.update({key: factory[key] for key in ENGINE_PARAM_KEYS if key in factory})
    params.setdefault("risk_text_high_similarity", factory["risk_text_high_similarity"])
    params.setdefault("risk_text_medium_similarity", factory["risk_text_medium_similarity"])
    record = create_version(
        db,
        "text",
        params,
        "文本相似度引擎升级：共享 3-gram 精确召回 + 局部对齐 + 相邻证据融合（v5）",
        actor,
        activate=True,
    )
    return record


def ensure_missing_text_params(db: Session, actor: User | None = None) -> DetectionRuleVersion | None:
    """给生效中的文本规则补齐新引入的参数键（幂等）。

    检测引擎新增参数（例如批次共同模板的三个阈值）后，旧的生效版本里没有这些键：
    阈值回落机制会让它们按默认值生效，但管理员在规则页看不到、也改不了。
    这里补一个版本把缺的键带上并生效，**已存在的键保持原值**——不覆盖管理员
    调过的参数。缺省值取自 ``default_params``，与回落默认值同源。
    """
    active = active_version(db, "text")
    if active is None:
        return None
    params = dict(active.params or {})
    factory = default_params("text")
    missing = {
        key: factory[key]
        for key in factory
        if key not in params
    }
    if not missing:
        return None
    merged = dict(params)
    merged.update(missing)
    return create_version(
        db,
        "text",
        merged,
        "补齐文本相似新增参数：" + "、".join(sorted(missing)),
        actor,
        activate=True,
    )


def _migrate_legacy_key_positions(
    db: Session, actor: User | None = None
) -> list[DetectionRuleVersion]:
    """把历史版本里「只展示不生效」的关键岗位范围迁成空列表（不筛选）。

    只在参数恰好等于旧出厂默认值时迁移；管理员自己填过的值保持不动。
    """
    legacy_default = [
        "项目负责人",
        "项目经理",
        "技术负责人",
        "授权代表",
        "造价人员",
        "施工人员",
        "设计负责人",
    ]
    active = active_version(db, "personnel")
    if active is None:
        return []
    params = dict(active.params or {})
    if params.get("key_positions") != legacy_default:
        return []
    merged = dict(params)
    merged["key_positions"] = []
    return [
        create_version(
            db,
            "personnel",
            merged,
            "关键岗位范围改为可配置筛选：历史默认值迁移为不筛选，"
            "如需只比对关键岗位请在规则页填写岗位关键词",
            actor,
            activate=True,
        )
    ]


def ensure_missing_params(
    db: Session, actor: User | None = None
) -> list[DetectionRuleVersion]:
    """给所有生效维度补齐新引入的参数键（幂等）。

    检测引擎新增参数（批次共同模板、逐项单价门槛等）后，旧的生效版本里没有
    这些键：阈值回落机制会让它们按默认值生效，但管理员在规则页看不到、也改不
    了。这里逐个维度补一个版本把缺的键带上并生效，**已存在的键保持原值**——
    不覆盖管理员调过的参数。

    敏感参数（OCR 密钥）不参与补齐：空值不是「缺键」，补进去反而会清掉真实凭据。
    """
    records: list[DetectionRuleVersion] = []
    # 关键岗位范围历史上只记录不生效，出厂值是 7 个岗位；它一旦真正接入引擎，
    # 旧版本里的这份列表会立刻开始过滤人员。这里先把它迁成「不筛选」，由管理员
    # 在规则页按需填写，而不是让升级本身悄悄改变人员比对的覆盖范围。
    records.extend(_migrate_legacy_key_positions(db, actor))
    for dimension in DIMENSION_PARAMS:
        active = active_version(db, dimension)
        if active is None:
            continue
        params = dict(active.params or {})
        factory = {
            key: value
            for key, value in default_params(dimension).items()
            if key not in SENSITIVE_PARAMS
        }
        missing = {key: value for key, value in factory.items() if key not in params}
        if not missing:
            continue
        merged = dict(params)
        merged.update(missing)
        records.append(
            create_version(
                db,
                dimension,
                merged,
                f"{DIMENSION_LABELS.get(dimension, dimension)}补齐新增参数："
                + "、".join(sorted(missing)),
                actor,
                activate=True,
            )
        )
    return records


def list_versions(db: Session, dimension: str | None = None) -> list[DetectionRuleVersion]:
    query = select(DetectionRuleVersion)
    if dimension:
        query = query.where(DetectionRuleVersion.dimension == dimension)
    return list(
        db.scalars(
            query.order_by(
                DetectionRuleVersion.dimension,
                DetectionRuleVersion.version_no.desc(),
            )
        )
    )


def active_version(db: Session, dimension: str) -> DetectionRuleVersion | None:
    return db.scalars(
        select(DetectionRuleVersion)
        .where(
            DetectionRuleVersion.dimension == dimension,
            DetectionRuleVersion.status == RuleStatus.ACTIVE.value,
        )
        .order_by(DetectionRuleVersion.version_no.desc())
        .limit(1)
    ).first()


def ensure_initial_version(db: Session, actor: User | None = None) -> list[DetectionRuleVersion]:
    """为每个维度创建出厂版本（幂等）。"""
    created: list[DetectionRuleVersion] = []
    for dimension in DIMENSION_PARAMS:
        if active_version(db, dimension) is not None:
            continue
        params = default_params(dimension)
        version_no = _next_version_no(db, dimension)
        record = DetectionRuleVersion(
            dimension=dimension,
            version_no=version_no,
            batch_no=_next_batch_no(db),
            status=RuleStatus.ACTIVE.value,
            params=params,
            previous_params={},
            change_reason="出厂初始版本",
            created_by=actor.id if actor else None,
            created_by_name=(actor.display_name or actor.employee_no or actor.username) if actor else "system",
            activated_at=utcnow(),
        )
        db.add(record)
        created.append(record)
    return created


def _next_version_no(db: Session, dimension: str) -> int:
    current = db.scalar(
        select(func.max(DetectionRuleVersion.version_no)).where(
            DetectionRuleVersion.dimension == dimension
        )
    )
    return int(current or 0) + 1


def _next_batch_no(db: Session) -> int:
    current = db.scalar(select(func.max(DetectionRuleVersion.batch_no)))
    return int(current or 0) + 1


def _validate_text_params(params: dict) -> None:
    """算法参数合法性校验，避免管理员误填导致分析任务运行中断。"""
    try:
        shingle = int(params.get("text_shingle_size", 3))
        target_min = int(params.get("text_chunk_target_min", 150))
        target_max = int(params.get("text_chunk_target_max", 400))
        max_chars = int(params.get("text_chunk_max_chars", 400))
        min_chars = int(params.get("text_chunk_min_chars", 150))
        merge_gap = int(params.get("merge_gap_chars", 60))
        max_candidates = int(params.get("max_candidate_pairs", 800))
        high = float(params.get("risk_text_high_similarity", 0.80))
        medium = float(params.get("risk_text_medium_similarity", 0.60))
    except (TypeError, ValueError) as exc:
        raise RuleError("文本算法参数必须是数值") from exc
    if not 1 <= shingle <= 8:
        raise RuleError("Shingle 长度必须在 1～8 之间")
    if not 0 < target_min <= target_max <= max_chars:
        raise RuleError("文本块长度需满足 0 < 目标下限 ≤ 目标上限 ≤ 最大长度")
    if min_chars > target_min:
        raise RuleError("最小有效长度不能大于文本块目标长度下限")
    if min_chars < 0 or merge_gap < 0 or max_candidates < 1:
        raise RuleError("融合间隔与候选上限必须为非负/正数")
    if not 0 <= medium <= high <= 1:
        raise RuleError("文本风险阈值需满足 0 ≤ 中阈值 ≤ 高阈值 ≤ 1")


def _normalize_ocr_params(params: dict) -> None:
    """把 OCR 参数收敛到接口允许的范围内。

    百度接口对 base64 + urlencode 后的请求体限制 8MB，换算成原始文件约 6MB；
    超出的一律按 6MB 处理，解析时才不会因为体积被拒。
    """
    try:
        max_mb = int(params.get("ocr_max_file_mb") or MAX_RAW_FILE_MB)
    except (TypeError, ValueError):
        max_mb = MAX_RAW_FILE_MB
    params["ocr_max_file_mb"] = max(1, min(max_mb, MAX_RAW_FILE_MB))


def _validate_ocr_params(params: dict) -> None:
    """OCR 参数校验，避免管理员误填导致解析阶段整批失败。"""
    provider = str(params.get("ocr_provider") or "").strip().lower()
    if provider not in {"baidu", "http"}:
        raise RuleError("OCR 调用方式必须是 baidu 或 http")
    language = str(params.get("baidu_language_type") or "CHN_ENG").strip().upper()
    if language not in BAIDU_LANGUAGE_TYPES:
        raise RuleError(
            "OCR 识别语言必须是 " + "、".join(BAIDU_LANGUAGE_TYPES) + " 之一"
        )
    try:
        timeout = int(params.get("ocr_timeout_seconds") or 60)
        max_mb = int(params.get("ocr_max_file_mb") or 8)
    except (TypeError, ValueError) as exc:
        raise RuleError("OCR 超时时间与文件体积上限必须是数值") from exc
    if not 5 <= timeout <= 600:
        raise RuleError("OCR 超时时间必须在 5～600 秒之间")
    if not 1 <= max_mb <= MAX_RAW_FILE_MB:
        raise RuleError(
            f"OCR 单次文件大小上限必须在 1～{MAX_RAW_FILE_MB}MB 之间"
        )
    if params.get("ocr_enabled") and provider == "baidu":
        if not str(params.get("baidu_api_key") or "").strip():
            raise RuleError("启用 OCR 前必须填写百度 API Key")
        if not str(params.get("baidu_secret_key") or "").strip():
            raise RuleError("启用 OCR 前必须填写百度 Secret Key")
    if params.get("ocr_enabled") and provider == "http":
        endpoint = str(params.get("ocr_endpoint") or "").strip()
        if not endpoint:
            raise RuleError("启用外部 OCR 前必须填写 OCR_ENDPOINT")
        if not endpoint.lower().startswith(("http://", "https://")):
            raise RuleError("OCR_ENDPOINT 必须是 http(s) 地址")


def _validate_price_params(params: dict) -> None:
    """价格维度参数校验：阈值配置错误在保存规则时就暴露。

    校验范围：
    - 相对容差 / 偏离比例 / 占比阈值均落在 0～1；
    - 最少共同分项数、最少命中条数为正整数；
    - 中位数偏离 1.0 的最小幅度 >= 0，单家总价偏差容差 >= 0。
    """
    ratio_keys = (
        "price_close_deviation",
        "price_sequence_tolerance",
        "price_line_item_min_ratio",
        "price_line_item_identical_tolerance",
        "price_matrix_outlier_ratio",
        "price_proportional_min_ratio_diff",
        "price_proportional_tolerance",
        "price_proportional_min_ratio",
        "price_total_sum_tolerance",
    )
    count_keys = (
        "price_line_item_min_shared",
        "price_line_item_min_identical",
        "price_proportional_min_shared",
        "price_proportional_min_count",
        "tail_concentration_min_count",
    )
    for key in ratio_keys:
        try:
            value = float(params.get(key, PRICE_PARAMS[key]))
        except (TypeError, ValueError) as exc:
            raise RuleError(f"价格参数 {key} 必须是数值") from exc
        if not 0 <= value <= 1:
            raise RuleError(f"价格参数 {key} 必须在 0～1 之间")
    try:
        cv = float(params.get("price_cv", PRICE_PARAMS["price_cv"]))
    except (TypeError, ValueError) as exc:
        raise RuleError("价格参数 price_cv 必须是数值") from exc
    if not 0 <= cv <= 1:
        raise RuleError("报价变异系数阈值必须在 0～1 之间")
    for key in count_keys:
        try:
            value = int(params.get(key, PRICE_PARAMS[key]))
        except (TypeError, ValueError) as exc:
            raise RuleError(f"价格参数 {key} 必须是整数") from exc
        if value < 1:
            raise RuleError(f"价格参数 {key} 必须为正整数")


def _validate_semantic_params(params: dict) -> None:
    """语义查重参数校验：配置错误应在保存规则时暴露，而不是分析任务里。"""
    provider = str(params.get("semantic_provider") or "none").strip().lower()
    if provider not in {"none", "http", "openai_compatible"}:
        raise RuleError("语义查重调用方式必须是 none、http 或 openai_compatible")
    try:
        min_score = float(params.get("semantic_min_score", 0.85))
        top_k = int(params.get("semantic_top_k", 20))
        timeout = int(params.get("semantic_timeout_seconds", 30))
    except (TypeError, ValueError) as exc:
        raise RuleError("语义查重阈值、召回数量与超时时间必须是数值") from exc
    if not 0 <= min_score <= 1:
        raise RuleError("语义查重最低相似度必须在 0～1 之间")
    if not 1 <= top_k <= 200:
        raise RuleError("语义查重召回数量必须在 1～200 之间")
    if not 1 <= timeout <= 600:
        raise RuleError("语义查重超时时间必须在 1～600 秒之间")
    params["semantic_min_score"] = min_score
    params["semantic_top_k"] = top_k
    params["semantic_timeout_seconds"] = timeout
    if params.get("semantic_enabled") and provider != "none":
        endpoint = str(params.get("semantic_endpoint") or "").strip()
        if not endpoint:
            raise RuleError("启用语义查重前必须填写 SEMANTIC_ENDPOINT")
        if not endpoint.lower().startswith(("http://", "https://")):
            raise RuleError("SEMANTIC_ENDPOINT 必须是 http(s) 地址")


def _validate_llm_params(params: dict) -> None:
    """大模型参数校验：范围错误在保存规则时就暴露。"""
    provider = str(params.get("llm_provider") or "none").strip().lower()
    if provider not in {"none", "http", "openai_compatible"}:
        raise RuleError("大模型调用方式必须是 none、http 或 openai_compatible")
    try:
        timeout = int(params.get("llm_timeout_seconds", 60))
        temperature = float(params.get("llm_temperature", 0.1))
    except (TypeError, ValueError) as exc:
        raise RuleError("大模型超时时间与生成温度必须是数值") from exc
    if not 5 <= timeout <= 300:
        raise RuleError("大模型超时时间必须在 5～300 秒之间")
    if not 0 <= temperature <= 1:
        raise RuleError("大模型生成温度必须在 0～1 之间")
    params["llm_timeout_seconds"] = timeout
    params["llm_temperature"] = temperature
    raw_effort = params.get("llm_reasoning_effort")
    if raw_effort is None:
        reasoning_effort = ""
    elif not isinstance(raw_effort, str):
        raise RuleError("大模型推理强度必须是文本")
    else:
        reasoning_effort = raw_effort.strip().lower()
    if reasoning_effort not in {"", "low", "medium", "high", "max"}:
        raise RuleError("大模型推理强度必须是空、low、medium、high 或 max")
    params["llm_reasoning_effort"] = reasoning_effort
    for key, default_prompt in (
        ("llm_extract_prompt", DEFAULT_LLM_EXTRACT_PROMPT),
        ("llm_review_prompt", DEFAULT_LLM_REVIEW_PROMPT),
    ):
        raw_prompt = params.get(key)
        if raw_prompt is None:
            prompt_text = default_prompt
        elif not isinstance(raw_prompt, str):
            raise RuleError("大模型提示词必须是文本")
        else:
            prompt_text = raw_prompt.strip()
        if not prompt_text:
            prompt_text = default_prompt
        if len(prompt_text) > LLM_PROMPT_MAX_CHARS:
            raise RuleError(
                f"大模型提示词长度不能超过 {LLM_PROMPT_MAX_CHARS} 个字符"
            )
        params[key] = prompt_text
    if params.get("llm_enabled") and provider != "none":
        endpoint = str(params.get("llm_endpoint") or "").strip()
        if not endpoint:
            raise RuleError("启用大模型前必须填写 LLM_ENDPOINT")
        if not endpoint.lower().startswith(("http://", "https://")):
            raise RuleError("LLM_ENDPOINT 必须是 http(s) 地址")


def _validate_oa_params(params: dict) -> None:
    """OA 登录参数校验：地址格式与超时/偏移范围在保存时暴露。"""
    base_url = str(params.get("oa_base_url") or "").strip()
    if base_url == "<your_oa_base_url>":
        base_url = ""
    if base_url and not base_url.lower().startswith(("http://", "https://")):
        raise RuleError("OA 地址必须以 http:// 或 https:// 开头")
    params["oa_base_url"] = base_url
    secret = params.get("oa_secret_key")
    if secret is None:
        secret = ""
    elif not isinstance(secret, str):
        raise RuleError("OA 密钥必须是文本")
    params["oa_secret_key"] = secret.strip()
    identifier = params.get("oa_api_identifier")
    if identifier is None:
        identifier = ""
    elif not isinstance(identifier, str):
        raise RuleError("OA 接口标识必须是文本")
    params["oa_api_identifier"] = identifier.strip()
    try:
        token_minutes = int(
            params.get("oa_token_expire_minutes", settings.oa_token_expire_minutes)
        )
        time_offset = int(
            params.get("oa_time_offset_seconds", settings.oa_time_offset_seconds)
        )
    except (TypeError, ValueError) as exc:
        raise RuleError("OA 令牌有效期与时间偏移必须是整数") from exc
    if not 1 <= token_minutes <= 1440:
        raise RuleError("OA 令牌有效期必须在 1～1440 分钟之间")
    if not -3600 <= time_offset <= 3600:
        raise RuleError("OA 时间偏移必须在 -3600～3600 秒之间")
    params["oa_token_expire_minutes"] = token_minutes
    params["oa_time_offset_seconds"] = time_offset


def _validate_limits_params(params: dict) -> None:
    """业务限额参数校验：企业数与文档份数必须是约定范围内的整数。"""
    try:
        max_companies = int(
            params.get("max_companies_per_project", settings.max_companies_per_project)
        )
        max_documents = int(
            params.get("max_documents_per_target", settings.max_documents_per_target)
        )
    except (TypeError, ValueError) as exc:
        raise RuleError("业务限额必须是整数") from exc
    if not 2 <= max_companies <= 200:
        raise RuleError("单项目投标企业数量上限必须在 2～200 之间")
    if not 1 <= max_documents <= 200:
        raise RuleError("单目标文档份数上限必须在 1～200 之间")
    params["max_companies_per_project"] = max_companies
    params["max_documents_per_target"] = max_documents


def create_version(
    db: Session,
    dimension: str,
    params: dict,
    change_reason: str,
    actor: User | None = None,
    activate: bool = False,
) -> DetectionRuleVersion:
    """新建一个规则版本。默认状态为 draft；activate=True 时立即取代当前生效版本。"""
    if dimension not in DIMENSION_PARAMS:
        raise RuleError(f"未知的检测维度：{dimension}")
    if not change_reason or not change_reason.strip():
        raise RuleError("必须填写修改原因")
    if not isinstance(params, dict):
        raise RuleError("规则参数格式不正确")

    current = active_version(db, dimension)
    merged = {**default_params(dimension), **params}
    # 前端回传的是脱敏占位符时，保留当前生效版本里的真实值
    for key in SENSITIVE_PARAMS:
        if str(merged.get(key) or "").strip() == SECRET_MASK:
            fallback = (current.params or {}).get(key) if current else None
            merged[key] = (
                fallback
                if fallback is not None
                else default_params(dimension).get(key, "")
            )
    if dimension == "text":
        _validate_text_params(merged)
    if dimension == "price":
        _validate_price_params(merged)
    if dimension == "ocr":
        _normalize_ocr_params(merged)
        _validate_ocr_params(merged)
    if dimension == "semantic":
        _validate_semantic_params(merged)
    if dimension == "llm":
        _validate_llm_params(merged)
    if dimension == "oa":
        _validate_oa_params(merged)
    if dimension == "limits":
        _validate_limits_params(merged)
    record = DetectionRuleVersion(
        dimension=dimension,
        version_no=_next_version_no(db, dimension),
        batch_no=_next_batch_no(db),
        status=RuleStatus.DRAFT.value,
        params=merged,
        previous_params=dict(current.params) if current else {},
        change_reason=change_reason.strip(),
        supersedes_id=current.id if current else None,
        created_by=actor.id if actor else None,
        created_by_name=(actor.display_name or actor.employee_no or actor.username) if actor else "system",
    )
    db.add(record)
    db.flush()
    if activate:
        _apply_activation(db, record)
    return record


def activate(db: Session, version_id: str, actor: User | None = None) -> DetectionRuleVersion:
    """生效确认：把指定版本置为 active，同维度旧版本转 archived。"""
    record = db.get(DetectionRuleVersion, version_id)
    if not record:
        raise RuleError("规则版本不存在")
    if record.status == RuleStatus.ACTIVE.value:
        return record
    _apply_activation(db, record)
    return record


def _apply_activation(db: Session, record: DetectionRuleVersion) -> None:
    for other in db.scalars(
        select(DetectionRuleVersion).where(
            DetectionRuleVersion.dimension == record.dimension,
            DetectionRuleVersion.id != record.id,
            DetectionRuleVersion.status == RuleStatus.ACTIVE.value,
        )
    ):
        other.status = RuleStatus.ARCHIVED.value
    record.status = RuleStatus.ACTIVE.value
    record.activated_at = utcnow()


def active_snapshot(db: Session) -> dict[str, dict]:
    """当前生效的各维度规则版本快照。"""
    snapshot: dict[str, dict] = {}
    for dimension in DIMENSION_PARAMS:
        if dimension in SNAPSHOT_EXCLUDED_DIMENSIONS:
            continue
        record = active_version(db, dimension)
        if not record:
            continue
        snapshot[dimension] = {
            "version_id": record.id,
            "version_no": record.version_no,
            "batch_no": record.batch_no,
            "status": record.status,
            "params": dict(record.params or {}),
        }
    return snapshot


def active_ocr_config(db: Session) -> dict:
    """当前生效的 OCR 配置（含真实凭据，仅供解析流程内部使用）。"""
    record = active_version(db, "ocr")
    config = default_params("ocr")
    if record:
        config.update(record.params or {})
    return config


def active_semantic_config(db: Session) -> dict:
    """当前生效的语义查重配置（含真实凭据，仅供分析流程内部使用）。

    规则参数优先；规则里留空的字符串（例如尚未填写 API Key）回落部署级
    环境变量默认值，避免系统配置页与 .env 两处都要维护。
    """
    config = default_params("semantic")
    record = active_version(db, "semantic")
    if record:
        for key, value in (record.params or {}).items():
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            config[key] = value
    return config


def active_llm_config(db: Session) -> dict:
    """当前生效的大模型配置（含真实凭据，仅供审查流程内部使用）。

    规则参数优先；仅密钥类字段留空时回落部署级环境变量默认值，其余字段
    （例如推理强度）显式留空表示关闭，不再回退 ``.env``。
    """
    config = default_params("llm")
    record = active_version(db, "llm")
    if record:
        for key, value in (record.params or {}).items():
            if value is None:
                continue
            if key in SECRET_PARAM_KEYS and isinstance(value, str) and not value.strip():
                continue
            config[key] = value
    return config


def active_oa_config(db: Session) -> dict:
    """当前生效的 OA 登录配置（含真实密钥，仅供认证流程内部使用）。

    规则参数优先；仅密钥类字段留空时回落部署级环境变量默认值，地址等字段
    显式留空表示关闭该能力，不再回退 ``.env``。
    """
    config = default_params("oa")
    record = active_version(db, "oa")
    if record:
        for key, value in (record.params or {}).items():
            if value is None:
                continue
            if key in SECRET_PARAM_KEYS and isinstance(value, str) and not value.strip():
                continue
            config[key] = value
    base_url = str(config.get("oa_base_url") or "").strip()
    if base_url == "<your_oa_base_url>":
        base_url = ""
    config["oa_base_url"] = base_url
    return config


def is_oa_auth_enabled(config: dict) -> bool:
    """OA 地址为合法 http(s) 地址且非占位符时启用 OA 登录。"""
    base_url = str((config or {}).get("oa_base_url") or "").strip()
    if not base_url or base_url == "<your_oa_base_url>":
        return False
    return base_url.lower().startswith(("http://", "https://"))


def active_limits_config(db: Session) -> dict:
    """当前生效的业务限额配置（DB 优先，.env 默认值兜底）。"""
    config = default_params("limits")
    record = active_version(db, "limits")
    if record:
        params = record.params or {}
        for key in ("max_companies_per_project", "max_documents_per_target"):
            value = params.get(key)
            if value is not None:
                config[key] = value
    return config


def resolve_thresholds(snapshot: dict[str, dict]) -> dict:
    """把各维度的规则快照压平成分析任务使用的扁平阈值字典。

    输出的键名与历史 analysis_config["thresholds"] 完全一致，因此既有消费方无需
    改动；缺失的键回落到部署配置的默认值，保证与旧任务兼容。
    """
    thresholds = {
        "text_similarity": settings.text_similarity_threshold,
        "text_min_match_chars": settings.text_min_match_chars,
        "text_min_block_chars": settings.text_min_block_chars,
        "text_chunk_target_min": settings.text_chunk_target_min,
        "text_chunk_target_max": settings.text_chunk_target_max,
        "text_chunk_max_chars": settings.text_chunk_max_chars,
        "text_chunk_min_chars": settings.text_chunk_min_chars,
        "text_shingle_size": settings.text_shingle_size,
        "max_candidate_pairs": settings.max_candidate_pairs,
        "max_matches_per_pair": settings.max_matches_per_pair,
        "merge_gap_chars": settings.merge_gap_chars,
        "tender_exclusion_ratio": 0.85,
        "template_min_companies": 3,
        "template_max_informativeness": 0.12,
        "template_max_chars_guard": 200,
        "price_cv": settings.price_cv_threshold,
        "price_close_deviation": settings.price_close_deviation,
        "price_sequence_tolerance": settings.price_sequence_tolerance,
        "price_line_item_min_shared": 5,
        "price_line_item_min_identical": 4,
        "price_line_item_min_ratio": 0.6,
        "price_line_item_identical_tolerance": 0.0001,
        "price_matrix_outlier_ratio": 0.3,
        "price_proportional_min_shared": 5,
        "price_proportional_min_ratio_diff": 0.005,
        "price_proportional_tolerance": 0.01,
        "price_proportional_min_count": 4,
        "price_proportional_min_ratio": 0.6,
        "price_total_sum_tolerance": 0.02,
        "special_tail": ["888", "999", "998"],
        "tail_concentration_min_count": 3,
        "common_tail_values": ["000", "500"],
        "price_amount_case_consistency": True,
        "structure_min_titles": 3,
        "structure_title_ratio": 0.5,
        "structure_table_min": 3,
        "risk_text_high_similarity": settings.text_weighted_high_threshold,
        "risk_text_medium_similarity": settings.text_weighted_medium_threshold,
        "risk_personnel_high_count": 3,
        "risk_personnel_medium_count": 1,
        "key_positions": [],
    }
    for entry in (snapshot or {}).values():
        for key, value in (entry.get("params") or {}).items():
            if key not in thresholds or value is None:
                continue
            default = thresholds[key]
            # 数值阈值按默认值的类型转换；列表（如 special_tail）与布尔值单独处理，
            # 否则会被「只覆盖数值键」的旧逻辑静默丢弃。
            if isinstance(default, bool):
                if isinstance(value, bool):
                    thresholds[key] = value
            elif isinstance(default, list):
                if isinstance(value, (list, tuple)):
                    thresholds[key] = [str(item) for item in value]
            elif isinstance(default, (int, float)):
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    thresholds[key] = value
    return thresholds


def _mask_params(params: dict) -> dict:
    """敏感参数脱敏：只提示「已配置」，不泄露真实值。"""
    masked = {}
    for key, value in (params or {}).items():
        if key in SENSITIVE_PARAMS and str(value or "").strip():
            masked[key] = SECRET_MASK
        else:
            masked[key] = value
    return masked


def mask_params(params: dict) -> dict:
    """对外返回前的敏感参数脱敏（供规则列表的 default_params 等复用）。"""
    return _mask_params(params)


def version_payload(record: DetectionRuleVersion, include_secrets: bool = False) -> dict:
    """规则版本的对外结构。

    ``include_secrets=False`` 时敏感参数会被脱敏，只有管理员编辑规则时才会
    拿到真实值（前端用占位符回传，服务端识别占位符后保留原值）。
    """
    dimension = record.dimension
    params = dict(record.params or {})
    previous = dict(record.previous_params or {})
    if not include_secrets:
        params = _mask_params(params)
        previous = _mask_params(previous)
    changed = []
    for key, value in params.items():
        if previous.get(key) != value:
            changed.append({"key": key, "before": previous.get(key), "after": value})
    return {
        "id": record.id,
        "dimension": dimension,
        "dimension_label": DIMENSION_LABELS.get(dimension, dimension),
        "version_no": record.version_no,
        "batch_no": record.batch_no,
        "status": record.status,
        "status_label": {
            RuleStatus.DRAFT.value: "待生效",
            RuleStatus.ACTIVE.value: "已生效",
            RuleStatus.ARCHIVED.value: "历史版本",
        }.get(record.status, record.status),
        "params": params,
        "previous_params": previous,
        "changed": changed,
        "change_reason": record.change_reason,
        "created_by_name": record.created_by_name,
        "created_at": record.created_at,
        "activated_at": record.activated_at,
        "not_enforced_params": sorted(NOT_ENFORCED_PARAMS.get(dimension, set())),
        "has_secrets": any(
            str((record.params or {}).get(key) or "").strip() for key in SENSITIVE_PARAMS
        ),
    }
