"""合规审查（标书符合性检测）服务.

确定性预审引擎 + 招标条款抽取 + 专家人工裁定 + Excel 导出。

设计要点：
- 默认内置 5 条硬规则，项目首次访问时自动初始化；
- 每条规则按 ``check_kind`` 执行确定性判定，返回一行可读摘要与原文定位；
- 重跑预审只刷新机器结论（``auto_status`` / ``summary`` / ``bid_source`` /
  ``evidence_json`` / ``evaluated_at``），绝不覆盖专家已保存的人工裁定。
"""

from __future__ import annotations

import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    Company,
    ComplianceResult,
    ComplianceRule,
    DocumentPage,
    OriginalFile,
    Project,
    User,
)
from app.models.base import utcnow
from app.services import audit, quote_service, rule_service
from app.services.excel_export import (
    _format_display_time,
    clean_excel_text,
    safe_excel_cell,
)
from app.services.llm import LLMError, build_llm_provider
from app.services.semantic import HttpEmbeddingProvider

logger = logging.getLogger(__name__)

# 默认 Prompt 与系统配置共用同一份常量，避免两处写死不一致。
DEFAULT_LLM_EXTRACT_PROMPT = rule_service.DEFAULT_LLM_EXTRACT_PROMPT
DEFAULT_LLM_REVIEW_PROMPT = rule_service.DEFAULT_LLM_REVIEW_PROMPT

# 防止异常输出失控的安全上限（不再限制“最多 15 条”）。
_MAX_EXTRACTED_RULES = 200

# 即使用户自定义 Prompt 遗漏格式说明，也在 system 消息末尾补上 JSON 约束，
# 保证结构化解析稳定。
_LLM_EXTRACT_JSON_CONSTRAINT = (
    "【输出格式约束】只输出一个合法 JSON 对象，不要输出 Markdown 代码块或额外说明，"
    '格式严格为：{"rules":[{"name":"审查项名称",'
    '"category":"qualification|commercial|technical|price_format",'
    '"is_critical":true,"tender_requirement":"招标原文要求","page_index":1,'
    '"keywords":["关键词"],"min_value":null,"unit":""}]}。'
    "category 必须是 qualification/commercial/technical/price_format 之一；"
    "没有明确数值要求时 min_value 为 null、unit 为空字符串。"
)
_LLM_REVIEW_JSON_CONSTRAINT = (
    "【输出格式约束】只输出一个合法 JSON 对象，不要输出 Markdown 代码块或额外说明，"
    '格式严格为：{"status":"pass|warn|fail","summary":"不超过28字的简短结论",'
    '"reason":"简短判定依据","page_index":1,"quote":"原文关键句"}。'
    "status 必须是 pass/warn/fail 之一；quote 必须来自提供的原文片段。"
)


def _resolve_llm_prompt(value, default_prompt: str) -> str:
    """自定义 Prompt 优先；空白字符串自动回退系统默认。"""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default_prompt


CATEGORY_LABELS = {
    "price_format": "报价与形式红线",
    "qualification": "资格性审查",
    "commercial": "商务符合性",
    "technical": "技术实质性",
}
VALID_CATEGORIES = tuple(CATEGORY_LABELS)
SOURCE_LABELS = {"builtin": "内置", "tender": "招标提取", "custom": "自定义"}
STATUS_LABELS = {"pass": "符合", "warn": "待核实", "fail": "疑似废标"}
VALID_STATUSES = ("pass", "warn", "fail")
VALID_CHECK_KINDS = (
    "control_price",
    "boq_sum",
    "keyword_group",
    "numeric_min",
    "blind_bid",
    "keyword_presence",
    "llm_semantic",
)

DEFAULT_GROUPS = [
    {"label": "营业执照", "keywords": ["营业执照"]},
    {"label": "纳税证明", "keywords": ["纳税", "完税", "税收"]},
    {"label": "社保证明", "keywords": ["社保", "社会保障", "社会保险"]},
    {"label": "授权委托书", "keywords": ["授权委托书", "法定代表人授权", "授权书"]},
]

DEFAULT_WARRANTY_KEYWORDS = ["质保期", "维保期", "保修期"]

DEFAULT_RULES = [
    {
        "rule_code": "control_price_limit",
        "category": "price_format",
        "name": "报价不得超过最高限价",
        "is_critical": True,
        "enabled": True,
        "check_kind": "control_price",
        "config_json": None,
        "tender_requirement": "投标报价不得超过最高限价（招标控制价）。",
        "sort_order": 10,
    },
    {
        "rule_code": "boq_sum_check",
        "category": "price_format",
        "name": "分项清单合价算术校验",
        "is_critical": False,
        "enabled": True,
        "check_kind": "boq_sum",
        "config_json": None,
        "tender_requirement": "分项清单单价×数量累计应与投标总报价一致。",
        "sort_order": 20,
    },
    {
        "rule_code": "qualification_docs",
        "category": "qualification",
        "name": "必备资格要件（营业执照/纳税/社保/授权书）",
        "is_critical": True,
        "enabled": True,
        "check_kind": "keyword_group",
        "config_json": {"groups": DEFAULT_GROUPS},
        "tender_requirement": "投标人须提供营业执照、纳税证明、社保证明及授权委托书。",
        "sort_order": 30,
    },
    {
        "rule_code": "warranty_period",
        "category": "commercial",
        "name": "免费质保期要求",
        "is_critical": True,
        "enabled": True,
        "check_kind": "numeric_min",
        "config_json": {"min_value": 1, "unit": "年", "keywords": DEFAULT_WARRANTY_KEYWORDS},
        "tender_requirement": "免费质保期不少于 1 年。",
        "sort_order": 40,
    },
    {
        "rule_code": "blind_bid_leak",
        "category": "price_format",
        "name": "暗标身份信息泄露检测",
        "is_critical": True,
        "enabled": False,
        "check_kind": "blind_bid",
        "config_json": None,
        "tender_requirement": "暗标投标文件不得出现投标人名称、电话、邮箱等身份信息。",
        "sort_order": 50,
    },
]

_TENDER_MARKERS = ("★", "▲", "否决", "无效投标", "实质性要求", "废标")
_REGION_PREFIXES = (
    "北京市", "北京", "上海市", "上海", "天津市", "天津", "重庆市", "重庆",
    "广东省", "广东", "深圳市", "深圳", "广州市", "广州", "浙江省", "浙江",
    "杭州市", "杭州", "江苏省", "江苏", "南京市", "南京", "山东省", "山东",
    "济南市", "济南", "青岛市", "青岛", "四川省", "四川", "成都市", "成都",
    "湖北省", "湖北", "武汉市", "武汉", "湖南省", "湖南", "长沙市", "长沙",
    "河南省", "河南", "郑州市", "郑州", "河北省", "河北", "石家庄市", "石家庄",
    "福建省", "福建", "福州市", "福州", "厦门市", "厦门", "安徽省", "安徽",
    "合肥市", "合肥", "江西省", "江西", "南昌市", "南昌", "辽宁省", "辽宁",
    "沈阳市", "沈阳", "大连市", "大连", "吉林省", "吉林", "长春市", "长春",
    "黑龙江省", "黑龙江", "哈尔滨市", "哈尔滨", "陕西省", "陕西", "西安市", "西安",
    "山西省", "山西", "太原市", "太原", "内蒙古", "广西", "云南省", "云南",
    "昆明市", "昆明", "贵州省", "贵州", "贵阳市", "贵阳", "海南省", "海南",
    "海口市", "海口", "甘肃省", "甘肃", "兰州市", "兰州", "青海省", "青海",
    "宁夏", "新疆", "西藏", "中国",
)
_LEGAL_SUFFIXES = (
    "有限责任公司", "股份有限公司", "有限公司", "集团公司", "集团", "公司",
    "合伙企业（有限合伙）", "合伙企业(有限合伙)", "企业", "商行", "事务所", "中心",
)
_GENERIC_COMPANY_WORDS = (
    "科技", "建设", "工程", "信息", "电子", "贸易", "实业", "发展", "投资",
    "咨询", "服务", "网络", "智能", "系统", "数据", "建筑", "机电", "软件",
    "通信", "物流", "环保", "能源", "装饰", "设计", "管理", "医疗", "金融",
    "技术", "开发", "销售", "制造", "设备", "材料", "照明", "园林", "市政",
)
_NUMBER_UNIT_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?|半|[零〇一二两三四五六七八九十百千]+)"
    r"\s*"
    r"(?P<unit>个半月|个月|年|月|天|日)"
    r"(?P<half>半)?"
)
_DATE_RANGE_RE = re.compile(
    r"(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?"
)
_MONTH_DAY_RE = re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d(?:[ -]?\d{4}){2}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_UNIT_CANON = {"年": "year", "个月": "month", "月": "month", "天": "day", "日": "day"}


class ComplianceError(Exception):
    """合规审查相关的业务校验错误（接口层转 400）。"""


# --------------------------------------------------------------------------- 通用工具


def _compact(value: str | None, limit: int = 300) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _clip_summary(value: str) -> str:
    return _compact(value, 255)


def _fmt_amount(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if abs(number - round(number)) < 0.005:
        return f"{number:,.0f}"
    return f"{number:,.2f}"


def _fmt_number(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if abs(number - round(number)) < 0.0001:
        return str(int(round(number)))
    return f"{number:.2f}".rstrip("0").rstrip(".")


def _parse_number_token(token: str) -> float | None:
    token = token.strip()
    if not token:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", token):
        try:
            return float(token)
        except ValueError:
            return None
    # 连续中文数字（如「二〇二五」）没有进位单位，不能按个位数字相加/覆盖成 5
    if len(token) > 1 and all(char in _CN_DIGITS for char in token):
        return None
    total = 0.0
    current = 0
    seen = False
    for char in token:
        if char in _CN_DIGITS:
            current = _CN_DIGITS[char]
            seen = True
        elif char in _CN_UNITS:
            total += (current or 1) * _CN_UNITS[char]
            current = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return float(total + current)


def _parse_number_unit(match: re.Match) -> tuple[float, str] | None:
    """解析「数字 + 时间单位（含半）」表达式，返回 (数值, 规范化前单位)。"""
    token = match.group("num")
    unit = match.group("unit")
    half = bool(match.groupdict().get("half"))
    if token == "半":
        if half:
            return None
        value = 0.0
        half = True
    else:
        parsed = _parse_number_token(token)
        if parsed is None:
            return None
        value = parsed
    if unit == "个半月":
        return value + 0.5, "个月"
    if half:
        return value + 0.5, unit
    return value, unit


def _date_spans(text: str) -> list[tuple[int, int]]:
    spans = [match.span() for match in _DATE_RANGE_RE.finditer(text)]
    spans.extend(match.span() for match in _MONTH_DAY_RE.finditer(text))
    return spans


def _is_calendar_match(
    match_start: int,
    match_end: int,
    spans: list[tuple[int, int]],
    num_token: str,
    raw_unit: str,
    raw_value: float,
) -> bool:
    if any(start < match_end and end > match_start for start, end in spans):
        return True
    # 单独的 4 位公历年份（如 2026年）绝不能当成质保年限
    if (
        raw_unit == "年"
        and re.fullmatch(r"\d+(?:\.\d+)?", num_token)
        and len(num_token.split(".")[0]) >= 4
        and raw_value >= 1900
    ):
        return True
    return False


def _convert_unit(value: float, from_unit: str, to_unit: str) -> float | None:
    src = _UNIT_CANON.get(from_unit)
    dst = _UNIT_CANON.get(to_unit)
    if src is None or dst is None:
        return None
    if src == dst:
        return value
    month = {"year": 12.0, "month": 1.0, "day": 1.0 / 30.0}
    return value * month[src] / month[dst]


def _normalize_keywords(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = re.split(r"[,，;；\n]+", value)
    else:
        raw = list(value)
    result: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _strip_modal_prefix(text: str) -> str:
    return re.sub(
        r"^(投标人|供应商|响应人|我方|须|应|应当|必须|不得|需|提供|具备|具有)+",
        "",
        text.strip(),
    ).strip()


def _auto_keywords(name: str, requirement: str) -> list[str]:
    source = (requirement or "").strip() or (name or "").strip()
    source = re.sub(r"[★▲•·●○■□◆◇※]", "", source)
    chunks = re.split(r"[，。；、：:,.!?！？\s]+", source)
    keywords: list[str] = []
    for chunk in chunks:
        candidate = _strip_modal_prefix(chunk)
        candidate = re.sub(r"^(一|二|三|四|五|六|七|八|九|十|\d+)[、.．)）]", "", candidate).strip()
        if 2 <= len(candidate) <= 24 and candidate not in keywords:
            keywords.append(candidate)
        if len(keywords) >= 6:
            break
    if not keywords:
        fallback = _compact(name, 30)
        if fallback:
            keywords.append(fallback)
    return keywords


def _pages_for(
    db: Session,
    project_id: str,
    *,
    company_id: str | None = None,
    file_kind: str | None = None,
) -> list[dict]:
    query = (
        select(DocumentPage, OriginalFile)
        .join(OriginalFile, DocumentPage.original_file_id == OriginalFile.id)
        .where(
            OriginalFile.project_id == project_id,
            OriginalFile.is_active.is_(True),
            DocumentPage.page_text.isnot(None),
        )
    )
    if company_id is not None:
        query = query.where(OriginalFile.company_id == company_id)
    if file_kind is not None:
        query = query.where(OriginalFile.kind == file_kind)
    query = query.order_by(
        OriginalFile.sort_order, OriginalFile.uploaded_at, DocumentPage.page_index
    )
    pages: list[dict] = []
    for page, original_file in db.execute(query).all():
        text = (page.page_text or "").strip()
        if not text:
            continue
        pages.append(
            {
                "file_id": original_file.id,
                "file_name": original_file.file_name,
                "page_index": page.page_index,
                "text": text,
            }
        )
    return pages


def _snippet_around(text: str, start: int, end: int, pad: int = 50) -> str:
    left = max(0, start - pad)
    right = min(len(text), end + pad)
    snippet = re.sub(r"\s+", " ", text[left:right]).strip()
    if left > 0:
        snippet = "…" + snippet
    if right < len(text):
        snippet = snippet + "…"
    return _compact(snippet, 260)


def _page_source(page: dict, snippet: str, page_index: int | None = None) -> dict:
    return {
        "file_id": page.get("file_id"),
        "file_name": page.get("file_name"),
        "page_index": page_index if page_index is not None else page.get("page_index"),
        "snippet": _compact(snippet, 300),
    }


def _source_from_ref(ref: dict | None, snippet: str = "") -> dict | None:
    ref = ref or {}
    file_id = ref.get("file_id")
    file_name = ref.get("file_name") or ref.get("file")
    page_index = ref.get("page_index")
    if not any([file_id, file_name, page_index, snippet]):
        return None
    return {
        "file_id": file_id,
        "file_name": file_name,
        "page_index": page_index,
        "snippet": _compact(ref.get("snippet") or snippet, 300),
    }


def _find_warranty_match(
    window: str,
    offset: int,
    spans: list[tuple[int, int]],
    target_unit: str,
    *,
    last: bool = False,
):
    chosen = None
    for match in _NUMBER_UNIT_RE.finditer(window):
        parsed = _parse_number_unit(match)
        if parsed is None:
            continue
        raw_value, raw_unit = parsed
        match_start = offset + match.start()
        match_end = offset + match.end()
        if _is_calendar_match(
            match_start,
            match_end,
            spans,
            match.group("num"),
            raw_unit,
            raw_value,
        ):
            continue
        converted = _convert_unit(raw_value, raw_unit, target_unit)
        if converted is None:
            continue
        chosen = (match, match_start, match_end, raw_value, raw_unit, converted)
        if not last:
            break
    return chosen


def _warranty_candidates(
    pages: list[dict], keywords: list[str], target_unit: str
) -> list[dict]:
    """在文本中定位关键词附近的「数字 + 时间单位」承诺。"""
    candidates: list[dict] = []
    for page in pages:
        text = page["text"]
        spans = _date_spans(text)
        for keyword in keywords:
            needle = keyword
            start = 0
            while True:
                pos = text.find(needle, start)
                if pos < 0:
                    break
                start = pos + max(1, len(needle))
                after_start = pos + len(needle)
                window = text[after_start : after_start + 50]
                resolved = _find_warranty_match(
                    window, after_start, spans, target_unit
                )
                if resolved is not None:
                    match, match_start, match_end, raw_value, unit, converted = resolved
                    between = window[: match.start()]
                else:
                    before_start = max(0, pos - 20)
                    before = text[before_start:pos]
                    resolved = _find_warranty_match(
                        before, before_start, spans, target_unit, last=True
                    )
                    if resolved is None:
                        continue
                    match, match_start, match_end, raw_value, unit, converted = resolved
                    between = ""
                if match_start - pos > 40:
                    continue
                cue = bool(
                    re.search(
                        r"不少于|不低于|至少|不得低于|不得少于|须达到|≥|>=|以上",
                        between,
                    )
                )
                candidates.append(
                    {
                        "value": round(converted, 4),
                        "raw_value": raw_value,
                        "raw_unit": unit,
                        "cue": cue,
                        "keyword": keyword,
                        "page": page,
                        "snippet": _snippet_around(text, pos, match_end),
                        "pos": pos,
                    }
                )
    return candidates


def _core_company_name(name: str) -> str:
    core = re.sub(r"\s+", "", name or "")
    for prefix in sorted(_REGION_PREFIXES, key=len, reverse=True):
        if core.startswith(prefix) and len(core) > len(prefix):
            core = core[len(prefix) :]
            break
    stripped = True
    while stripped:
        stripped = False
        for suffix in sorted(_LEGAL_SUFFIXES, key=len, reverse=True):
            if core.endswith(suffix) and len(core) > len(suffix):
                core = core[: -len(suffix)]
                stripped = True
                break
    return core.strip()


def _strip_generic_company_words(name: str) -> str:
    result = name or ""
    for word in sorted(_GENERIC_COMPANY_WORDS, key=len, reverse=True):
        result = result.replace(word, "")
    return result.strip()


def _normalize_clause_key(text: str) -> str:
    return re.sub(r"[\s★▲•·●○■□◆◇※]+", "", text or "")


def _clause_name(clause: str) -> str:
    clean = re.sub(r"^[\s★▲•·●○■□◆◇※\-—\d.、．()（）【】\[\]]+", "", clause.strip())
    if not clean:
        clean = clause.strip()
    clean = re.sub(r"\s+", " ", clean)
    return clean if len(clean) <= 48 else clean[:47] + "…"


def _classify_clause(text: str) -> str:
    if any(
        key in text
        for key in (
            "资格", "资质", "营业执照", "许可证", "社保", "社会保险", "纳税",
            "完税", "授权委托书", "法定代表人", "信用", "审计", "财务",
        )
    ):
        return "qualification"
    if any(
        key in text
        for key in (
            "报价", "限价", "控制价", "投标价", "价格", "合价", "清单",
            "工程量", "计价", "费率", "金额",
        )
    ):
        return "price_format"
    if any(
        key in text
        for key in (
            "技术", "参数", "规格", "性能", "方案", "工期", "质量标准",
            "设备", "验收", "技术指标", "工艺", "检测",
        )
    ):
        return "technical"
    return "commercial"


# --------------------------------------------------------------------------- 规则初始化


def _sync_warranty_from_tender(db: Session, project: Project, rule: ComplianceRule) -> bool:
    """若招标文件明确写了质保期年限，同步更新内置质保规则的阈值与原文。"""
    pages = _pages_for(db, project.id, file_kind="tender")
    if not pages:
        return False
    config = dict(rule.config_json or {})
    keywords = _normalize_keywords(config.get("keywords")) or DEFAULT_WARRANTY_KEYWORDS
    target_unit = str(config.get("unit") or "年")
    candidates = _warranty_candidates(pages, keywords, target_unit)
    if not candidates:
        return False
    cued = [item for item in candidates if item.get("cue")]
    chosen = max(cued or candidates, key=lambda item: item["value"])
    min_value = chosen["value"]
    if abs(min_value - round(min_value)) < 0.0001:
        min_value = int(round(min_value))
    config["min_value"] = min_value
    config["unit"] = target_unit
    rule.config_json = config
    rule.tender_requirement = _compact(chosen["snippet"], 300)
    rule.tender_source = {
        "file_id": chosen["page"].get("file_id"),
        "file_name": chosen["page"].get("file_name"),
        "page_index": chosen["page"].get("page_index"),
    }
    return True


def ensure_default_rules(db: Session, project: Project) -> list[ComplianceRule]:
    """项目首次访问合规审查时初始化 5 条内置规则（缺失的才补齐）。"""
    existing = list(
        db.scalars(
            select(ComplianceRule)
            .where(ComplianceRule.project_id == project.id)
            .order_by(ComplianceRule.sort_order, ComplianceRule.created_at)
        )
    )
    existing_builtin_codes = {
        rule.rule_code
        for rule in existing
        if rule.source == "builtin" and rule.rule_code
    }
    missing = [item for item in DEFAULT_RULES if item["rule_code"] not in existing_builtin_codes]
    if not missing:
        return existing
    created: list[ComplianceRule] = []
    for item in missing:
        rule = ComplianceRule(
            project_id=project.id,
            source="builtin",
            rule_code=item["rule_code"],
            category=item["category"],
            name=item["name"],
            is_critical=item["is_critical"],
            enabled=item["enabled"],
            check_kind=item["check_kind"],
            config_json=(
                dict(item["config_json"]) if item["config_json"] is not None else None
            ),
            tender_requirement=item["tender_requirement"],
            sort_order=item["sort_order"],
        )
        db.add(rule)
        created.append(rule)
    try:
        db.flush()
        warranty = next(
            (r for r in created + existing if r.rule_code == "warranty_period"), None
        )
        if warranty is not None and any(
            item["rule_code"] == "warranty_period" for item in missing
        ):
            _sync_warranty_from_tender(db, project, warranty)
        db.commit()
    except IntegrityError:
        # 并发首次访问时另一个事务已插入内置规则：回滚后重新读取即可
        db.rollback()
    else:
        for rule in created:
            db.refresh(rule)
    return list(
        db.scalars(
            select(ComplianceRule)
            .where(ComplianceRule.project_id == project.id)
            .order_by(ComplianceRule.sort_order, ComplianceRule.created_at)
        )
    )


# --------------------------------------------------------------------------- 预审引擎


def _check_control_price(
    db: Session, project: Project, company: Company
) -> tuple[str, str, dict | None, dict | None]:
    control = project.control_price
    quote = quote_service._active_quote(db, project.id, company.id)
    amount = float(quote.amount) if quote is not None else None
    source = None
    if quote is not None:
        source = _source_from_ref(
            quote.source_ref,
            quote.raw_text or f"投标总报价 {_fmt_amount(amount)} 元",
        )
    evidence = {
        "amount": amount,
        "control_price": float(control) if control is not None else None,
        "source_kind": quote.source_kind if quote is not None else None,
    }
    if control is None:
        return "warn", "未设置控制价", source, evidence
    control_value = float(control)
    if amount is None:
        return "warn", "未识别总报价", source, evidence
    diff = amount - control_value
    evidence["diff"] = round(diff, 2)
    if amount > control_value:
        return "fail", f"超限价 +{_fmt_amount(diff)} 元", source, evidence
    return "pass", f"{_fmt_amount(amount)} 元 ≤ 限价", source, evidence


def _check_boq_sum(
    db: Session, project: Project, company: Company
) -> tuple[str, str, dict | None, dict | None]:
    items = quote_service.list_price_items(db, project).get(company.id, [])
    quote = quote_service._active_quote(db, project.id, company.id)
    total = float(quote.amount) if quote is not None else None
    evidence: dict = {
        "item_count": len(items),
        "total_price": total,
        "sum": None,
        "diff": None,
        "line_mismatches": [],
        "incomplete_count": 0,
    }
    if not items:
        return "warn", "未识别清单分项", None, evidence
    line_sum = 0.0
    computed = 0
    source_ref = None
    line_mismatches: list[dict] = []
    for item in items:
        unit_price = item.get("unit_price")
        quantity = item.get("quantity")
        line_total = item.get("line_total")
        if (
            unit_price is not None
            and quantity is not None
            and line_total is not None
        ):
            expected = float(unit_price) * float(quantity)
            line_diff = abs(expected - float(line_total))
            line_tolerance = max(1.0, abs(float(line_total)) * 0.001)
            if line_diff > line_tolerance:
                line_mismatches.append(
                    {
                        "key": item.get("key"),
                        "name": item.get("name"),
                        "unit_price": float(unit_price),
                        "quantity": float(quantity),
                        "line_total": float(line_total),
                        "expected_total": round(expected, 2),
                        "diff": round(line_diff, 2),
                    }
                )
        if line_total is not None:
            line_sum += float(line_total)
            computed += 1
        elif unit_price is not None and quantity is not None:
            line_sum += float(unit_price) * float(quantity)
            computed += 1
        if source_ref is None and (item.get("source_ref") or {}).get("file_id"):
            source_ref = item.get("source_ref")
    evidence["line_mismatches"] = line_mismatches
    if computed == 0:
        return "warn", "未识别清单分项", None, evidence
    evidence["sum"] = round(line_sum, 2)
    evidence["computed_count"] = computed
    evidence["incomplete_count"] = len(items) - computed
    if computed < len(items):
        source = _source_from_ref(source_ref, "部分分项缺少数量或合价")
        return "warn", "部分分项缺少数量/合价", source, evidence
    if line_mismatches:
        source = _source_from_ref(
            source_ref,
            f"检出 {len(line_mismatches)} 项分项单价×数量与合价不符",
        )
        return (
            "warn",
            _clip_summary(f"分项行内算术不符 {len(line_mismatches)} 项"),
            source,
            evidence,
        )
    if total is None:
        return "warn", "未识别总报价", _source_from_ref(source_ref), evidence
    diff = abs(line_sum - total)
    tolerance = max(1.0, total * 0.001)
    evidence["diff"] = round(diff, 2)
    evidence["tolerance"] = round(tolerance, 2)
    source = _source_from_ref(
        source_ref, f"清单合价 {_fmt_amount(line_sum)} 元 / 总报价 {_fmt_amount(total)} 元"
    )
    if diff > tolerance:
        return "warn", f"合价偏差 {_fmt_amount(diff)} 元", source, evidence
    return "pass", "合价一致", source, evidence


def _check_keyword_group(
    pages: list[dict], rule: ComplianceRule
) -> tuple[str, str, dict | None, dict | None]:
    config = rule.config_json or {}
    groups = config.get("groups") or DEFAULT_GROUPS
    if not pages:
        return (
            "warn",
            "文件未解析",
            None,
            {"groups": [{"label": g.get("label", ""), "matched": False, "hits": []} for g in groups]},
        )
    combined = "\n".join(page["text"] for page in pages).casefold()
    group_results: list[dict] = []
    missing: list[str] = []
    first_source: dict | None = None
    for group in groups:
        label = str(group.get("label") or "")
        keywords = _normalize_keywords(group.get("keywords"))
        matched = False
        hits: list[dict] = []
        for keyword in keywords:
            needle = keyword.casefold()
            if needle and needle in combined:
                matched = True
            for page in pages:
                text = page["text"]
                folded = text.casefold()
                pos = folded.find(needle) if needle else -1
                if pos < 0:
                    continue
                snippet = _snippet_around(text, pos, pos + len(keyword))
                hit = _page_source(page, snippet)
                hit["keyword"] = keyword
                hits.append(hit)
                if first_source is None:
                    first_source = hit
                break
        if not matched:
            missing.append(label or "未知要件")
        group_results.append(
            {
                "label": label,
                "matched": matched,
                "hits": hits[:3],
            }
        )
    total = len(groups)
    hit_count = total - len(missing)
    evidence = {"groups": group_results, "hit_count": hit_count, "total": total}
    if missing:
        return "warn", _clip_summary("缺：" + "、".join(missing)), first_source, evidence
    return "pass", _clip_summary(f"{hit_count}/{total} 项齐全"), first_source, evidence


def _check_numeric_min(
    pages: list[dict], rule: ComplianceRule
) -> tuple[str, str, dict | None, dict | None]:
    config = rule.config_json or {}
    try:
        min_value = float(config.get("min_value", 0))
    except (TypeError, ValueError):
        min_value = 0.0
    unit = str(config.get("unit") or "年")
    keywords = _normalize_keywords(config.get("keywords")) or DEFAULT_WARRANTY_KEYWORDS
    evidence: dict = {
        "min_value": min_value,
        "unit": unit,
        "keywords": keywords,
        "found_value": None,
        "found_unit": unit,
        "matches": [],
    }
    if not pages:
        return "warn", "文件未解析", None, evidence
    candidates = _warranty_candidates(pages, keywords, unit)
    if not candidates:
        keyword_source = None
        for page in pages:
            for keyword in keywords:
                pos = page["text"].find(keyword)
                if pos >= 0:
                    keyword_source = _page_source(
                        page, _snippet_around(page["text"], pos, pos + len(keyword))
                    )
                    break
            if keyword_source:
                break
        return "warn", "未检出明确承诺", keyword_source, evidence
    chosen = max(candidates, key=lambda item: item["value"])
    evidence["found_value"] = chosen["value"]
    evidence["matches"] = [
        {
            "value": item["value"],
            "raw_value": item["raw_value"],
            "raw_unit": item["raw_unit"],
            "page_index": item["page"].get("page_index"),
            "file_name": item["page"].get("file_name"),
            "snippet": item["snippet"],
        }
        for item in candidates[:5]
    ]
    source = _page_source(chosen["page"], chosen["snippet"])
    formatted = _fmt_number(chosen["value"])
    if chosen["value"] + 1e-6 < min_value:
        return "fail", _clip_summary(f"仅 {formatted} {unit}（低于要求）"), source, evidence
    return "pass", _clip_summary(f"承诺 {formatted} {unit}"), source, evidence


def _check_blind_bid(
    pages: list[dict], company: Company
) -> tuple[str, str, dict | None, dict | None]:
    if not pages:
        return "warn", "文件未解析", None, {"hits": []}
    full_name = (company.company_name or "").strip()
    core_name = _core_company_name(full_name)
    name_needles: list[str] = []
    if len(full_name) >= 2:
        name_needles.append(full_name)
    if (
        core_name
        and len(core_name) >= 2
        and core_name != full_name
        and _strip_generic_company_words(core_name)
    ):
        name_needles.append(core_name)
    hits: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for page in pages:
        text = page["text"]
        folded = text.casefold()
        for needle in name_needles:
            pos = folded.find(needle.casefold())
            if pos < 0:
                continue
            key = ("company_name", needle)
            if key in seen:
                continue
            seen.add(key)
            snippet = _snippet_around(text, pos, pos + len(needle))
            hit = _page_source(page, snippet)
            hit.update({"type": "company_name", "value": needle})
            hits.append(hit)
        for match in _PHONE_RE.finditer(text):
            key = ("phone", match.group(0))
            if key in seen:
                continue
            seen.add(key)
            hit = _page_source(
                page, _snippet_around(text, match.start(), match.end())
            )
            hit.update({"type": "phone", "value": match.group(0)})
            hits.append(hit)
        for match in _EMAIL_RE.finditer(text):
            key = ("email", match.group(0))
            if key in seen:
                continue
            seen.add(key)
            hit = _page_source(
                page, _snippet_around(text, match.start(), match.end())
            )
            hit.update({"type": "email", "value": match.group(0)})
            hits.append(hit)
        if len(hits) >= 20:
            break
    evidence = {
        "hits": hits[:20],
        "company_name": full_name,
        "core_name": core_name,
    }
    if hits:
        first = hits[0]
        return "fail", "检出疑似身份信息", first, evidence
    return "pass", "未检出身份泄露", None, evidence


def _paragraphs_for(pages: list[dict]) -> list[dict]:
    paragraphs: list[dict] = []
    for page in pages:
        lines = [line.strip() for line in re.split(r"[\r\n]+", page["text"]) if line.strip()]
        expanded: list[str] = []
        for line in lines:
            if len(line) <= 200:
                expanded.append(line)
            else:
                expanded.extend(
                    part.strip()
                    for part in re.split(r"(?<=[。；;！？!?])", line)
                    if part.strip()
                )
        for para in expanded:
            paragraphs.append({"page": page, "text": para})
    return paragraphs


def _check_keyword_presence(
    pages: list[dict], rule: ComplianceRule
) -> tuple[str, str, dict | None, dict | None]:
    config = rule.config_json or {}
    keywords = _normalize_keywords(config.get("keywords"))
    if not keywords:
        keywords = _auto_keywords(rule.name, rule.tender_requirement)
    if not pages:
        return "warn", "文件未解析", None, {"keywords": keywords, "hits": []}
    paragraphs = _paragraphs_for(pages)
    hits: list[dict] = []
    matched_keywords: list[str] = []
    for keyword in keywords:
        needle = keyword.casefold()
        found = False
        for page in pages:
            folded = page["text"].casefold()
            pos = folded.find(needle)
            if pos < 0:
                continue
            found = True
            snippet = _snippet_around(page["text"], pos, pos + len(keyword))
            hit = _page_source(page, snippet)
            hit["keyword"] = keyword
            hits.append(hit)
            break
        if found:
            matched_keywords.append(keyword)
    best: dict | None = None
    best_score = 0
    for para in paragraphs:
        folded = para["text"].casefold()
        score = sum(1 for keyword in keywords if keyword.casefold() in folded)
        if score > best_score:
            best_score = score
            page = para["page"]
            best = _page_source(page, para["text"])
    evidence = {
        "keywords": keywords,
        "matched_keywords": matched_keywords,
        "hits": hits,
        "best": best,
    }
    total = len(keywords)
    hit_count = len(matched_keywords)
    source = best or (hits[0] if hits else None)
    if hit_count == 0:
        return "warn", "未检出对应响应", source, evidence
    ratio = hit_count / total if total else 0.0
    summary = _clip_summary(f"命中 {hit_count}/{total} 项")
    if hit_count == total or ratio >= 0.6:
        return "pass", summary, source, evidence
    return "warn", summary, source, evidence


# --------------------------------------------------------------------------- RAG + LLM 语义判定


def _with_rule_engine(
    result: tuple[str, str, dict | None, dict | None],
) -> tuple[str, str, dict | None, dict | None]:
    """确定性规则结果统一标记 engine=rule。"""
    status, summary, source, evidence = result
    evidence = dict(evidence or {})
    evidence["engine"] = "rule"
    return status, summary, source, evidence


def _build_embedding_provider(db: Session) -> HttpEmbeddingProvider | None:
    """按当前生效的语义查重配置构造 Embedding 客户端；不可用时返回 None。"""
    try:
        config = rule_service.active_semantic_config(db)
    except Exception:  # noqa: BLE001 - 配置读取失败不应影响预审
        return None
    enabled = config.get("semantic_enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return None
    provider = str(config.get("semantic_provider") or "http").strip().lower()
    provider = provider.replace("-", "_")
    if provider in {"none", "null"}:
        return None
    endpoint = str(config.get("semantic_endpoint") or "").strip()
    if not endpoint:
        return None
    model = str(config.get("semantic_model") or "").strip()
    api_key = str(config.get("semantic_api_key") or "").strip()
    try:
        timeout = int(config.get("semantic_timeout_seconds") or 30)
    except (TypeError, ValueError):
        timeout = 30
    try:
        return HttpEmbeddingProvider(
            endpoint,
            model=model,
            api_key=api_key,
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001 - 构造失败时自动回退关键词召回
        return None


def _rag_fragments(pages: list[dict]) -> list[dict]:
    """把企业投标页面拆成可用于召回的原文片段（每页 / 句子 / 长句切块）。"""
    fragments: list[dict] = []
    for para in _paragraphs_for(pages):
        text = str(para.get("text") or "").strip()
        if len(text) < 2:
            continue
        page = para["page"]
        if len(text) <= 800:
            fragments.append({"page": page, "text": text})
            continue
        for start in range(0, len(text), 600):
            chunk = text[start : start + 600].strip()
            if len(chunk) >= 2:
                fragments.append({"page": page, "text": chunk})
    return fragments


def _rule_query(rule: ComplianceRule) -> tuple[str, list[str]]:
    config = rule.config_json or {}
    keywords = _normalize_keywords(config.get("keywords"))
    if not keywords:
        keywords = _auto_keywords(rule.name, rule.tender_requirement or "")
    query = "\n".join(
        part
        for part in (
            rule.name or "",
            rule.tender_requirement or "",
            "、".join(keywords),
        )
        if part
    )
    return query, keywords


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        raise ValueError("向量维度不一致")
    dot = sum(float(a) * float(b) for a, b in zip(left, right))
    norm_left = math.sqrt(sum(float(a) * float(a) for a in left))
    norm_right = math.sqrt(sum(float(b) * float(b) for b in right))
    if norm_left == 0 or norm_right == 0:
        return 0.0
    return dot / (norm_left * norm_right)


def _keyword_recall_candidates(
    fragments: list[dict], keywords: list[str], limit: int = 3
) -> list[dict]:
    scored: list[tuple[float, int, dict, int]] = []
    for index, fragment in enumerate(fragments):
        text = fragment["text"]
        folded = text.casefold()
        score = 0.0
        first_pos = -1
        for keyword in keywords:
            needle = keyword.casefold()
            if not needle:
                continue
            pos = folded.find(needle)
            if pos >= 0:
                score += 1.0
                if first_pos < 0:
                    first_pos = pos
        if score <= 0:
            continue
        if first_pos >= 0 and keywords:
            # 用命中关键词附近片段作为可展示原文
            matched_kw = next(
                (kw for kw in keywords if kw.casefold() in folded),
                keywords[0],
            )
            pos = folded.find(matched_kw.casefold())
            snippet = _snippet_around(text, pos, pos + len(matched_kw))
        else:
            snippet = _compact(text, 300)
        scored.append((score, index, {**fragment, "snippet": snippet}, first_pos))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [
        {
            **item[2],
            "score": round(item[0], 4),
        }
        for item in scored[: max(1, limit)]
    ]


def _company_fragments_and_vectors(
    pages: list[dict],
    embedding_provider: HttpEmbeddingProvider | None,
    embedding_cache: dict[str, tuple[list[dict], list[list[float]] | None]] | None,
    cache_key: str | None,
) -> tuple[list[dict], list[list[float]] | None]:
    """按企业缓存 RAG 片段及其向量，单次预审内同一企业正文最多向量化一次。"""
    if (
        embedding_cache is not None
        and cache_key is not None
        and cache_key in embedding_cache
    ):
        return embedding_cache[cache_key]
    fragments = _rag_fragments(pages)
    fragment_vectors: list[list[float]] | None = None
    if embedding_provider is not None and fragments:
        try:
            vectors = embedding_provider.embed(
                [item["text"] for item in fragments]
            )
            if len(vectors) != len(fragments):
                raise ValueError("Embedding 返回向量数量不一致")
            fragment_vectors = vectors
        except Exception as exc:  # noqa: BLE001 - Embedding 失败自动回退
            logger.warning("Embedding 向量化失败，回退关键词召回：%s", exc)
    cached = (fragments, fragment_vectors)
    if embedding_cache is not None and cache_key is not None:
        embedding_cache[cache_key] = cached
    return cached


def _recall_candidates(
    rule: ComplianceRule,
    pages: list[dict],
    embedding_provider: HttpEmbeddingProvider | None,
    *,
    embedding_cache: dict[str, tuple[list[dict], list[list[float]] | None]] | None = None,
    cache_key: str | None = None,
) -> tuple[list[dict], list[str], str]:
    """召回与审查项最相关的 Top-3 原文片段。

    优先用已启用的 Embedding 计算余弦相似度；未启用或异常时回退关键词打分。
    企业正文片段向量按 ``cache_key`` 复用，避免每条规则重复向量化。
    """
    fragments, fragment_vectors = _company_fragments_and_vectors(
        pages, embedding_provider, embedding_cache, cache_key
    )
    query, keywords = _rule_query(rule)
    if not fragments:
        return [], keywords, "keyword"
    if embedding_provider is not None and fragment_vectors is not None:
        try:
            query_vectors = embedding_provider.embed([query])
            if len(query_vectors) != 1:
                raise ValueError("Embedding 返回向量数量不一致")
            query_vector = query_vectors[0]
            scored: list[tuple[float, int, dict]] = []
            for index, (fragment, vector) in enumerate(
                zip(fragments, fragment_vectors)
            ):
                score = _cosine_similarity(query_vector, vector)
                scored.append(
                    (
                        score,
                        index,
                        {
                            **fragment,
                            "snippet": _compact(fragment["text"], 300),
                            "score": round(score, 4),
                        },
                    )
                )
            scored.sort(key=lambda item: (-item[0], item[1]))
            return [item[2] for item in scored[:3]], keywords, "embedding"
        except Exception as exc:  # noqa: BLE001 - Embedding 失败自动回退
            logger.warning("Embedding 召回失败，回退关键词召回：%s", exc)
    return _keyword_recall_candidates(fragments, keywords), keywords, "keyword"


def _evaluate_llm_rag(
    rule: ComplianceRule,
    pages: list[dict],
    llm_provider,
    embedding_provider: HttpEmbeddingProvider | None,
    prompt: str | None = None,
    *,
    embedding_cache: dict[str, tuple[list[dict], list[list[float]] | None]] | None = None,
    cache_key: str | None = None,
) -> tuple[str, str, dict | None, dict | None] | None:
    candidates, keywords, recall_mode = _recall_candidates(
        rule,
        pages,
        embedding_provider,
        embedding_cache=embedding_cache,
        cache_key=cache_key,
    )
    if not candidates:
        return None
    prompt_lines = [
        f"审查项：{rule.name}",
        f"招标要求：{rule.tender_requirement or ''}",
        f"关键词：{'、'.join(keywords)}",
        "请依据以下投标文件召回片段判断响应是否符合要求，只输出 JSON：",
        '{"status":"pass|warn|fail","summary":"不超过28字的简短结论",'
        '"reason":"简短判定依据","page_index":页码,"quote":"原文关键句"}',
        "",
    ]
    for index, candidate in enumerate(candidates, start=1):
        page = candidate["page"]
        prompt_lines.append(
            f"[片段{index}] {page.get('file_name') or ''} 第{page.get('page_index')}页："
            f"{_compact(candidate['text'], 1200)}"
        )
    review_prompt = _resolve_llm_prompt(prompt, DEFAULT_LLM_REVIEW_PROMPT)
    messages = [
        {
            "role": "system",
            "content": f"{review_prompt}\n\n{_LLM_REVIEW_JSON_CONSTRAINT}",
        },
        {"role": "user", "content": "\n".join(prompt_lines)},
    ]
    # 开启 reasoning_effort 时思考阶段会占用大量 token，固定小上限会截断 JSON。
    review_max_tokens = (
        None
        if str(getattr(llm_provider, "reasoning_effort", "") or "").strip()
        else 512
    )
    data = llm_provider.chat_json(messages, max_tokens=review_max_tokens)
    if not isinstance(data, dict):
        raise LLMError("大模型判定结果不是 JSON 对象")
    status = str(data.get("status") or "").strip().lower()
    if status not in VALID_STATUSES:
        raise LLMError(f"大模型返回了非法状态：{status or '空'}")
    reason = _compact(data.get("reason") or data.get("summary") or "", 240)
    summary = _compact(
        data.get("summary") or reason or STATUS_LABELS.get(status, status), 28
    )
    quote = _compact(data.get("quote") or "", 200)

    chosen = candidates[0]
    raw_page_index = data.get("page_index")
    try:
        wanted_page = int(raw_page_index) if raw_page_index is not None else None
    except (TypeError, ValueError):
        wanted_page = None
    if wanted_page is not None:
        for candidate in candidates:
            try:
                if int(candidate["page"].get("page_index")) == wanted_page:
                    chosen = candidate
                    break
            except (TypeError, ValueError):
                continue
    page = chosen["page"]
    bid_source = _page_source(page, chosen.get("snippet") or chosen["text"])
    evidence = {
        "engine": "llm_rag",
        "recall": recall_mode,
        "keywords": keywords,
        "reason": reason or summary,
        "quote": quote,
        "model": getattr(llm_provider, "model", "") or "",
        "candidates": [
            {
                "file_id": item["page"].get("file_id"),
                "file_name": item["page"].get("file_name"),
                "page_index": item["page"].get("page_index"),
                "snippet": item.get("snippet") or _compact(item["text"], 300),
                "score": item.get("score"),
            }
            for item in candidates
        ],
    }
    return status, summary, bid_source, evidence


class _RuleSnapshot:
    """只读规则快照：传给并发核验线程，避免子线程触碰 SQLAlchemy 实例与会话。"""

    __slots__ = ("id", "name", "tender_requirement", "config_json")

    def __init__(self, rule: ComplianceRule):
        self.id = rule.id
        self.name = rule.name
        self.tender_requirement = rule.tender_requirement
        self.config_json = dict(rule.config_json or {})


def _evaluate_llm_rule(
    rule: ComplianceRule | _RuleSnapshot,
    pages: list[dict],
    *,
    llm_provider=None,
    embedding_provider: HttpEmbeddingProvider | None = None,
    review_prompt: str | None = None,
    embedding_cache: dict[str, tuple[list[dict], list[list[float]] | None]] | None = None,
    cache_key: str | None = None,
) -> tuple[str, str, dict | None, dict | None]:
    """纯计算 / HTTP 核验：只读取规则快照、页面数据与缓存向量，不访问数据库。"""
    if llm_provider is not None and pages:
        try:
            judged = _evaluate_llm_rag(
                rule,
                pages,
                llm_provider,
                embedding_provider,
                prompt=review_prompt,
                embedding_cache=embedding_cache,
                cache_key=cache_key,
            )
            if judged is not None:
                return judged
        except Exception as exc:  # noqa: BLE001 - 单条失败降级，不影响整次预审
            logger.warning(
                "规则 %s 的 LLM 判定失败，降级为关键词规则：%s",
                rule.id,
                exc,
            )
    return _with_rule_engine(_check_keyword_presence(pages, rule))


def _evaluate(
    db: Session,
    project: Project,
    company: Company,
    rule: ComplianceRule,
    pages: list[dict],
    *,
    llm_provider=None,
    embedding_provider: HttpEmbeddingProvider | None = None,
    review_prompt: str | None = None,
    embedding_cache: dict[str, tuple[list[dict], list[list[float]] | None]] | None = None,
    cache_key: str | None = None,
) -> tuple[str, str, dict | None, dict | None]:
    kind = rule.check_kind
    if kind == "control_price":
        return _with_rule_engine(_check_control_price(db, project, company))
    if kind == "boq_sum":
        return _with_rule_engine(_check_boq_sum(db, project, company))
    if kind == "keyword_group":
        return _with_rule_engine(_check_keyword_group(pages, rule))
    if kind == "numeric_min":
        return _with_rule_engine(_check_numeric_min(pages, rule))
    if kind == "blind_bid":
        return _with_rule_engine(_check_blind_bid(pages, company))
    if kind in {"llm_semantic", "keyword_presence"}:
        return _evaluate_llm_rule(
            rule,
            pages,
            llm_provider=llm_provider,
            embedding_provider=embedding_provider,
            review_prompt=review_prompt,
            embedding_cache=embedding_cache,
            cache_key=cache_key,
        )
    return _with_rule_engine(_check_keyword_presence(pages, rule))


def run_compliance_check(db: Session, project: Project, user: User | None) -> dict:
    """执行一键预审；保留所有已有专家裁定字段。"""
    ensure_default_rules(db, project)
    project_id = project.id
    project_name = project.project_name
    rules = list(
        db.scalars(
            select(ComplianceRule)
            .where(
                ComplianceRule.project_id == project_id,
                ComplianceRule.enabled.is_(True),
            )
            .order_by(ComplianceRule.sort_order, ComplianceRule.created_at)
        )
    )
    companies = list(
        db.scalars(
            select(Company)
            .where(Company.project_id == project_id, Company.deleted_at.is_(None))
            .order_by(Company.sort_order, Company.created_at)
        )
    )
    now = utcnow()
    llm_config = rule_service.active_llm_config(db)
    llm_provider = build_llm_provider(llm_config)
    review_prompt = llm_config.get("llm_review_prompt")
    embedding_provider = _build_embedding_provider(db)
    computed: list[dict] = []
    pages_by_company: dict[str, list[dict]] = {}
    embedding_cache: dict[str, tuple[list[dict], list[list[float]] | None]] = {}
    llm_like_kinds = {"llm_semantic", "keyword_presence"}
    needs_embedding = (
        llm_provider is not None
        and embedding_provider is not None
        and any(rule.check_kind in llm_like_kinds for rule in rules)
    )
    for company in companies:
        pages_by_company[company.id] = _pages_for(
            db, project_id, company_id=company.id, file_kind="bid"
        )
        if needs_embedding:
            # 同一企业正文只向量化一次，供后续所有规则复用
            _company_fragments_and_vectors(
                pages_by_company[company.id],
                embedding_provider,
                embedding_cache,
                company.id,
            )

    llm_tasks: list[tuple[object, str, str]] = []
    with ThreadPoolExecutor(max_workers=4) as executor:
        for rule in rules:
            snapshot = _RuleSnapshot(rule) if rule.check_kind in llm_like_kinds else None
            for company in companies:
                pages = pages_by_company[company.id]
                if snapshot is not None:
                    future = executor.submit(
                        _evaluate_llm_rule,
                        snapshot,
                        pages,
                        llm_provider=llm_provider,
                        embedding_provider=embedding_provider,
                        review_prompt=review_prompt,
                        embedding_cache=embedding_cache,
                        cache_key=company.id,
                    )
                    llm_tasks.append((future, rule.id, company.id))
                    continue
                status, summary, bid_source, evidence = _evaluate(
                    db,
                    project,
                    company,
                    rule,
                    pages,
                    llm_provider=llm_provider,
                    embedding_provider=embedding_provider,
                    review_prompt=review_prompt,
                    embedding_cache=embedding_cache,
                    cache_key=company.id,
                )
                computed.append(
                    {
                        "rule_id": rule.id,
                        "company_id": company.id,
                        "status": status,
                        "summary": _clip_summary(summary),
                        "bid_source": bid_source,
                        "evidence_json": evidence,
                    }
                )
        for future, rule_id, company_id in llm_tasks:
            status, summary, bid_source, evidence = future.result()
            computed.append(
                {
                    "rule_id": rule_id,
                    "company_id": company_id,
                    "status": status,
                    "summary": _clip_summary(summary),
                    "bid_source": bid_source,
                    "evidence_json": evidence,
                }
            )
    evaluated = len(computed)
    payload = {
        "rules": len(rules),
        "companies": len(companies),
        "evaluated": evaluated,
    }
    for attempt in range(2):
        try:
            existing_results = {
                (result.rule_id, result.company_id): result
                for result in db.scalars(
                    select(ComplianceResult).where(
                        ComplianceResult.project_id == project_id
                    )
                )
            }
            for item in computed:
                key = (item["rule_id"], item["company_id"])
                result = existing_results.get(key)
                if result is None:
                    result = ComplianceResult(
                        project_id=project_id,
                        rule_id=item["rule_id"],
                        company_id=item["company_id"],
                    )
                    db.add(result)
                    existing_results[key] = result
                # 只刷新机器结论，绝不触碰 manual_* / reviewed_* 字段
                result.auto_status = item["status"]
                result.summary = item["summary"]
                result.bid_source = item["bid_source"]
                result.evidence_json = item["evidence_json"]
                result.evaluated_at = now
            audit.log_audit(
                db,
                "compliance.run",
                "project",
                project_id,
                user,
                payload,
                entity_name=project_name,
            )
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            if attempt == 0:
                continue
            raise
    return payload


# --------------------------------------------------------------------------- 招标条款抽取


def _tender_clauses(pages: list[dict]) -> list[dict]:
    clauses: list[dict] = []
    for page in pages:
        text = page["text"]
        lines = [line.strip() for line in re.split(r"[\r\n]+", text) if line.strip()]
        for line in lines:
            if not any(marker in line for marker in _TENDER_MARKERS):
                continue
            if len(line) > 320:
                parts = re.split(r"(?<=[。；;])", line)
                for part in parts:
                    part = part.strip()
                    if (
                        len(part) >= 4
                        and any(marker in part for marker in _TENDER_MARKERS)
                    ):
                        clauses.append({"text": part, "page": page})
            elif len(line) >= 4:
                clauses.append({"text": line, "page": page})
    return clauses


_TENDER_LLM_KEYWORDS = (
    "资格",
    "资质",
    "商务",
    "技术",
    "废标",
    "否决",
    "无效投标",
    "实质性",
    "评分",
    "报价",
    "限价",
    "保证金",
    "质保",
    "工期",
    "业绩",
    "人员",
    "证书",
    "社保",
    "纳税",
)


def _tender_llm_context(pages: list[dict], limit: int = 16000) -> str:
    """挑选含资格/商务/技术/废标/实质性/评分等关键词的招标页面，控制总长度。"""
    scored: list[tuple[int, int]] = []
    for index, page in enumerate(pages):
        text = page.get("text") or ""
        score = sum(text.count(keyword) for keyword in _TENDER_LLM_KEYWORDS)
        score += sum(text.count(marker) * 2 for marker in _TENDER_MARKERS)
        scored.append((score, index))
    # 关键词命中的页面优先，同等优先级保持原文顺序
    ordered = sorted(scored, key=lambda item: (-item[0], item[1]))
    selected: list[int] = []
    used = 0
    for score, index in ordered:
        if score <= 0 and selected:
            continue
        block = f"[第{pages[index].get('page_index')}页]\n{pages[index].get('text') or ''}"
        remaining = limit - used
        if remaining <= 40:
            break
        if len(block) > remaining:
            block = block[:remaining]
        if not block.strip():
            continue
        selected.append(index)
        used += len(block) + 2
    # 按原始页序拼接，帮助模型理解上下文
    chunks: list[str] = []
    remaining = limit
    for index in sorted(selected):
        page = pages[index]
        block = f"[第{page.get('page_index')}页]\n{page.get('text') or ''}"
        if len(block) > remaining:
            block = block[:remaining]
        if block.strip():
            chunks.append(block)
            remaining -= len(block) + 2
        if remaining <= 0:
            break
    return "\n\n".join(chunks)


def _parse_llm_extract_payload(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("rules", "items", "clauses"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if value is not None:
                raise LLMError("大模型抽取结果的 rules 字段不是数组")
        raise LLMError("大模型抽取结果缺少 rules 列表")
    raise LLMError("大模型抽取结果格式不正确")


def _normalize_time_unit(value) -> str | None:
    text = str(value or "").strip().lower()
    return {
        "年": "年",
        "year": "年",
        "years": "年",
        "月": "个月",
        "个月": "个月",
        "month": "个月",
        "months": "个月",
        "日": "天",
        "天": "天",
        "day": "天",
        "days": "天",
    }.get(text)


def _clean_llm_rule_item(raw, pages: list[dict]) -> dict | None:
    if not isinstance(raw, dict):
        return None
    name = _compact(raw.get("name"), 100)
    if not name:
        return None
    requirement = _compact(
        raw.get("tender_requirement") or raw.get("requirement") or name, 1000
    )
    category = str(raw.get("category") or "").strip()
    if category not in CATEGORY_LABELS:
        category = _classify_clause(f"{name}\n{requirement}")
    is_critical_raw = raw.get("is_critical", True)
    if isinstance(is_critical_raw, bool):
        is_critical = is_critical_raw
    else:
        is_critical = str(is_critical_raw or "").strip().lower() not in {
            "false",
            "0",
            "no",
            "否",
            "非",
        }
    parsed_page_index: int | None = None
    raw_page = raw.get("page_index")
    if isinstance(raw_page, (int, float)) and not isinstance(raw_page, bool):
        parsed_page_index = int(raw_page)
    elif raw_page is not None:
        match = re.search(r"\d+", str(raw_page))
        if match:
            parsed_page_index = int(match.group(0))
    page = None
    if pages:
        if parsed_page_index is not None:
            page = next(
                (
                    item
                    for item in pages
                    if item.get("page_index") == parsed_page_index
                ),
                None,
            )
        if page is None:
            page = pages[0]
    keywords = _normalize_keywords(raw.get("keywords"))
    if not keywords:
        keywords = _auto_keywords(name, requirement)
    config_json: dict = {"keywords": keywords}
    min_value = None
    raw_min = raw.get("min_value")
    if raw_min not in (None, "") and not isinstance(raw_min, bool):
        try:
            numeric = float(raw_min)
        except (TypeError, ValueError):
            numeric = None
        if numeric is not None:
            min_value = (
                int(round(numeric))
                if abs(numeric - round(numeric)) < 0.0001
                else round(numeric, 4)
            )
            config_json["min_value"] = min_value
    unit = _compact(raw.get("unit"), 20)
    if unit:
        config_json["unit"] = unit
    return {
        "name": name,
        "category": category,
        "is_critical": is_critical,
        "tender_requirement": requirement,
        "page_index": (
            page.get("page_index") if page is not None else parsed_page_index
        ),
        "keywords": keywords,
        "min_value": min_value,
        "unit": unit,
        "config_json": config_json,
        "page": page,
    }


def _extract_llm_rules(
    provider, pages: list[dict], prompt: str | None = None
) -> list:
    context = _tender_llm_context(pages)
    if not context.strip():
        raise LLMError("招标文件没有可用文本")
    extract_prompt = _resolve_llm_prompt(prompt, DEFAULT_LLM_EXTRACT_PROMPT)
    messages = [
        {
            "role": "system",
            "content": f"{extract_prompt}\n\n{_LLM_EXTRACT_JSON_CONSTRAINT}",
        },
        {"role": "user", "content": f"招标文件节选：\n{context}"},
    ]
    extract_max_tokens = (
        None
        if str(getattr(provider, "reasoning_effort", "") or "").strip()
        else 4096
    )
    payload = provider.chat_json(messages, max_tokens=extract_max_tokens)
    return _parse_llm_extract_payload(payload)


def _llm_warranty_update(rule: ComplianceRule, item: dict) -> bool:
    """LLM 抽取项明确属于质保年限要求时，同步内置质保规则。"""
    text = f"{item.get('name') or ''} {item.get('tender_requirement') or ''}"
    if not any(term in text for term in ("质保", "保修", "维保")):
        return False
    config = dict(rule.config_json or {})
    target_unit = str(config.get("unit") or "年")
    converted_value: float | None = None
    unit = _normalize_time_unit(item.get("unit"))
    if item.get("min_value") is not None and unit:
        try:
            numeric = float(item["min_value"])
        except (TypeError, ValueError):
            numeric = 0.0
        if numeric > 0:
            converted_value = _convert_unit(numeric, unit, target_unit)
    if converted_value is None:
        for match in _NUMBER_UNIT_RE.finditer(text):
            parsed = _parse_number_unit(match)
            if parsed is None:
                continue
            raw_value, raw_unit = parsed
            converted = _convert_unit(raw_value, raw_unit, target_unit)
            if converted is not None:
                converted_value = converted
                break
    if converted_value is None:
        return False
    min_value = (
        int(round(converted_value))
        if abs(converted_value - round(converted_value)) < 0.0001
        else round(converted_value, 2)
    )
    config["min_value"] = min_value
    config["unit"] = target_unit
    rule.config_json = config
    rule.tender_requirement = _compact(
        item.get("tender_requirement") or item.get("name"), 300
    )
    page = item.get("page")
    if page:
        rule.tender_source = {
            "file_id": page.get("file_id"),
            "file_name": page.get("file_name"),
            "page_index": page.get("page_index"),
        }
    return True


def extract_rules_from_tender(
    db: Session, project: Project, user: User | None
) -> dict:
    """从已解析招标文件中抽取审查项。

    LLM 可用时优先由大模型结构化抽取（check_kind=llm_semantic）；未启用、超时
    或返回格式异常时静默降级为原有 ★/▲/否决 等标记的正则条款抽取。
    """
    ensure_default_rules(db, project)
    rules = list(
        db.scalars(
            select(ComplianceRule)
            .where(ComplianceRule.project_id == project.id)
            .order_by(ComplianceRule.sort_order, ComplianceRule.created_at)
        )
    )
    warranty_updated = False
    warranty_rule = next(
        (rule for rule in rules if rule.rule_code == "warranty_period"), None
    )
    if warranty_rule is not None:
        warranty_updated = _sync_warranty_from_tender(db, project, warranty_rule)

    pages = _pages_for(db, project.id, file_kind="tender")
    llm_config = rule_service.active_llm_config(db)
    llm_provider = build_llm_provider(llm_config)
    extract_prompt = llm_config.get("llm_extract_prompt")
    llm_items: list | None = None
    if llm_provider is not None and pages:
        try:
            llm_items = _extract_llm_rules(
                llm_provider, pages, prompt=extract_prompt
            )
        except Exception as exc:  # noqa: BLE001 - 静默降级，绝不报 500
            logger.warning("LLM 招标条款抽取失败，降级为正则抽取：%s", exc)
            llm_items = None
    extract_mode = "llm" if llm_items is not None else "rule"

    existing_tender = [rule for rule in rules if rule.source == "tender"]
    next_sort = max((rule.sort_order for rule in rules), default=0) + 10
    added = 0
    if llm_items is not None:
        seen_names = {
            _normalize_clause_key(rule.name) for rule in rules if rule.name
        }
        seen_requirements = {
            _normalize_clause_key(rule.tender_requirement)
            for rule in rules
            if rule.tender_requirement
        }
        for raw in llm_items:
            if len(existing_tender) + added >= _MAX_EXTRACTED_RULES:
                break
            item = _clean_llm_rule_item(raw, pages)
            if item is None:
                continue
            if warranty_rule is not None and _llm_warranty_update(
                warranty_rule, item
            ):
                warranty_updated = True
            name_key = _normalize_clause_key(item["name"])
            requirement_key = _normalize_clause_key(item["tender_requirement"])
            if not name_key or name_key in seen_names:
                continue
            if requirement_key and requirement_key in seen_requirements:
                continue
            seen_names.add(name_key)
            if requirement_key:
                seen_requirements.add(requirement_key)
            page = item.get("page") or {}
            rule = ComplianceRule(
                project_id=project.id,
                source="tender",
                rule_code=None,
                category=item["category"],
                name=item["name"],
                is_critical=item["is_critical"],
                enabled=True,
                check_kind="llm_semantic",
                config_json=item["config_json"],
                tender_requirement=item["tender_requirement"],
                tender_source={
                    "file_id": page.get("file_id"),
                    "file_name": page.get("file_name"),
                    "page_index": item.get("page_index"),
                },
                sort_order=next_sort,
            )
            next_sort += 10
            db.add(rule)
            added += 1
    else:
        seen = {
            _normalize_clause_key(rule.tender_requirement)
            for rule in rules
            if rule.tender_requirement
        }
        for item in _tender_clauses(pages):
            if len(existing_tender) + added >= _MAX_EXTRACTED_RULES:
                break
            clause = item["text"]
            key = _normalize_clause_key(clause)
            if not key or key in seen:
                continue
            seen.add(key)
            page = item["page"]
            category = _classify_clause(clause)
            name = _clause_name(clause)
            keywords = _auto_keywords(name, clause)
            rule = ComplianceRule(
                project_id=project.id,
                source="tender",
                rule_code=None,
                category=category,
                name=name,
                is_critical=True,
                enabled=True,
                check_kind="keyword_presence",
                config_json={"keywords": keywords},
                tender_requirement=clause,
                tender_source={
                    "file_id": page.get("file_id"),
                    "file_name": page.get("file_name"),
                    "page_index": page.get("page_index"),
                },
                sort_order=next_sort,
            )
            next_sort += 10
            db.add(rule)
            added += 1
    audit.log_audit(
        db,
        "compliance.rule_update",
        "project",
        project.id,
        user,
        {
            "event": "extract_tender",
            "added": added,
            "warranty_updated": warranty_updated,
            "extract_mode": extract_mode,
        },
        entity_name=project.project_name,
    )
    db.commit()
    return {
        "added": added,
        "warranty_updated": warranty_updated,
        "total_tender_rules": len(existing_tender) + added,
        "extract_mode": extract_mode,
    }


# --------------------------------------------------------------------------- 规则 CRUD


def rule_payload(rule: ComplianceRule) -> dict:
    return {
        "id": rule.id,
        "project_id": rule.project_id,
        "category": rule.category,
        "category_label": CATEGORY_LABELS.get(rule.category, rule.category),
        "rule_code": rule.rule_code,
        "name": rule.name,
        "is_critical": bool(rule.is_critical),
        "enabled": bool(rule.enabled),
        "source": rule.source,
        "source_label": SOURCE_LABELS.get(rule.source, rule.source),
        "check_kind": rule.check_kind,
        "config_json": rule.config_json,
        "tender_requirement": rule.tender_requirement or "",
        "tender_source": rule.tender_source,
        "sort_order": rule.sort_order,
        "created_at": rule.created_at,
        "updated_at": rule.updated_at,
    }


def _apply_rule_payload(rule: ComplianceRule, payload: dict) -> None:
    if "name" in payload and payload["name"] is not None:
        name = str(payload["name"]).strip()
        if not name:
            raise ComplianceError("审查项名称不能为空")
        if len(name) > 200:
            raise ComplianceError("审查项名称不能超过 200 个字符")
        rule.name = name
    if "category" in payload and payload["category"] is not None:
        category = str(payload["category"])
        if category not in CATEGORY_LABELS:
            raise ComplianceError("审查分类不正确")
        rule.category = category
    if "check_kind" in payload and payload["check_kind"] is not None:
        check_kind = str(payload["check_kind"])
        if check_kind not in VALID_CHECK_KINDS:
            raise ComplianceError("审查规则类型不正确")
        rule.check_kind = check_kind
    if "rule_code" in payload:
        new_code = payload["rule_code"]
        if rule.source == "builtin":
            if new_code is not None and new_code != rule.rule_code:
                raise ComplianceError("内置规则的规则编码不可修改")
        else:
            rule.rule_code = new_code
    for flag in ("is_critical", "enabled"):
        if flag in payload and payload[flag] is not None:
            setattr(rule, flag, bool(payload[flag]))
    if "tender_requirement" in payload and payload["tender_requirement"] is not None:
        rule.tender_requirement = str(payload["tender_requirement"]).strip()
    if "sort_order" in payload and payload["sort_order"] is not None:
        try:
            rule.sort_order = int(payload["sort_order"])
        except (TypeError, ValueError) as exc:
            raise ComplianceError("排序值必须为整数") from exc
    if "config_json" in payload and payload["config_json"] is not None:
        if not isinstance(payload["config_json"], dict):
            raise ComplianceError("规则配置必须为 JSON 对象")
        rule.config_json = dict(payload["config_json"])
    if "keywords" in payload and payload["keywords"] is not None:
        config = dict(rule.config_json or {})
        config["keywords"] = _normalize_keywords(payload["keywords"])
        rule.config_json = config


def create_rule(
    db: Session, project: Project, payload: dict, user: User | None = None
) -> ComplianceRule:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ComplianceError("审查项名称不能为空")
    if len(name) > 200:
        raise ComplianceError("审查项名称不能超过 200 个字符")
    category = str(payload.get("category") or "commercial")
    if category not in CATEGORY_LABELS:
        raise ComplianceError("审查分类不正确")
    check_kind = str(payload.get("check_kind") or "keyword_presence")
    if check_kind not in VALID_CHECK_KINDS:
        raise ComplianceError("审查规则类型不正确")
    max_sort = db.scalar(
        select(func.max(ComplianceRule.sort_order)).where(
            ComplianceRule.project_id == project.id
        )
    )
    sort_order = payload.get("sort_order")
    if sort_order is None:
        sort_order = int(max_sort or 0) + 10
    config_json = payload.get("config_json")
    if config_json is not None and not isinstance(config_json, dict):
        raise ComplianceError("规则配置必须为 JSON 对象")
    config = dict(config_json) if config_json else None
    keywords = payload.get("keywords")
    if keywords is not None:
        config = dict(config or {})
        config["keywords"] = _normalize_keywords(keywords)
    rule = ComplianceRule(
        project_id=project.id,
        source="custom",
        rule_code=payload.get("rule_code"),
        category=category,
        name=name,
        is_critical=bool(payload.get("is_critical", True)),
        enabled=bool(payload.get("enabled", True)),
        check_kind=check_kind,
        config_json=config,
        tender_requirement=str(payload.get("tender_requirement") or "").strip(),
        sort_order=int(sort_order),
    )
    db.add(rule)
    db.flush()
    audit.log_audit(
        db,
        "compliance.rule_update",
        "compliance_rule",
        rule.id,
        user,
        {"event": "created", "name": rule.name, "category": rule.category},
        entity_name=rule.name,
    )
    db.commit()
    db.refresh(rule)
    return rule


def update_rule(
    db: Session,
    project: Project,
    rule: ComplianceRule,
    payload: dict,
    user: User | None = None,
) -> ComplianceRule:
    if rule.project_id != project.id:
        raise ComplianceError("审查项不存在")
    before = {
        "name": rule.name,
        "enabled": bool(rule.enabled),
        "is_critical": bool(rule.is_critical),
    }
    _apply_rule_payload(rule, payload)
    db.flush()
    audit.log_audit(
        db,
        "compliance.rule_update",
        "compliance_rule",
        rule.id,
        user,
        {
            "event": "updated",
            "name": rule.name,
            "before": before,
            "after": {
                "name": rule.name,
                "enabled": bool(rule.enabled),
                "is_critical": bool(rule.is_critical),
            },
        },
        entity_name=rule.name,
    )
    db.commit()
    db.refresh(rule)
    return rule


def delete_rule(
    db: Session, project: Project, rule: ComplianceRule, user: User | None = None
) -> None:
    if rule.project_id != project.id:
        raise ComplianceError("审查项不存在")
    if rule.source == "builtin":
        raise ComplianceError("内置规则不可删除，可停用")
    db.execute(delete(ComplianceResult).where(ComplianceResult.rule_id == rule.id))
    audit.log_audit(
        db,
        "compliance.rule_update",
        "compliance_rule",
        rule.id,
        user,
        {"event": "deleted", "name": rule.name, "source": rule.source},
        entity_name=rule.name,
    )
    db.delete(rule)
    db.commit()


# --------------------------------------------------------------------------- 专家裁定


def review_result(
    db: Session,
    project: Project,
    result: ComplianceResult,
    manual_status: str | None,
    manual_note: str | None,
    user: User | None,
) -> ComplianceResult:
    if result.project_id != project.id:
        raise ComplianceError("审查结果不存在")
    if manual_status is not None and manual_status not in VALID_STATUSES:
        raise ComplianceError("裁定结果不正确")
    note = (manual_note or "").strip()
    if manual_status is None and not note:
        result.manual_status = None
        result.manual_note = ""
        result.reviewed_by = None
        result.reviewed_at = None
    else:
        result.manual_status = manual_status
        result.manual_note = note
        result.reviewed_by = user.id if user is not None else None
        result.reviewed_at = utcnow()
    db.flush()
    audit.log_audit(
        db,
        "compliance.review",
        "compliance_result",
        result.id,
        user,
        {
            "rule_id": result.rule_id,
            "company_id": result.company_id,
            "manual_status": result.manual_status,
            "manual_note": _compact(note, 200),
        },
    )
    db.commit()
    db.refresh(result)
    return result


# --------------------------------------------------------------------------- 视图与导出


def _reviewer_names(db: Session, results: list[ComplianceResult]) -> dict[str, str]:
    user_ids = {result.reviewed_by for result in results if result.reviewed_by}
    if not user_ids:
        return {}
    users = db.scalars(select(User).where(User.id.in_(user_ids)))
    return {
        user.id: user.display_name or user.employee_no or user.username
        for user in users
    }


def result_payload(result: ComplianceResult, reviewer_name: str | None = None) -> dict:
    effective = result.manual_status or result.auto_status
    return {
        "id": result.id,
        "project_id": result.project_id,
        "rule_id": result.rule_id,
        "company_id": result.company_id,
        "auto_status": result.auto_status,
        "summary": result.summary,
        "bid_source": result.bid_source,
        "evidence_json": result.evidence_json,
        "manual_status": result.manual_status,
        "manual_note": result.manual_note or "",
        "reviewed_by": result.reviewed_by,
        "reviewed_by_name": reviewer_name,
        "reviewed_at": result.reviewed_at,
        "evaluated_at": result.evaluated_at,
        "effective_status": effective,
        "is_manual": result.manual_status is not None,
    }


def _effective_status(result: ComplianceResult | None) -> str | None:
    if result is None:
        return None
    return result.manual_status or result.auto_status


def build_compliance_view(db: Session, project: Project) -> dict:
    rules = list(
        db.scalars(
            select(ComplianceRule)
            .where(ComplianceRule.project_id == project.id)
            .order_by(ComplianceRule.sort_order, ComplianceRule.created_at)
        )
    )
    companies = list(
        db.scalars(
            select(Company)
            .where(Company.project_id == project.id, Company.deleted_at.is_(None))
            .order_by(Company.sort_order, Company.created_at)
        )
    )
    results = list(
        db.scalars(
            select(ComplianceResult)
            .where(ComplianceResult.project_id == project.id)
            .order_by(ComplianceResult.created_at)
        )
    )
    reviewers = _reviewer_names(db, results)
    result_map = {(result.rule_id, result.company_id): result for result in results}

    company_items: list[dict] = []
    for company in companies:
        quote = quote_service._active_quote(db, project.id, company.id)
        company_items.append(
            {
                "id": company.id,
                "company_name": company.company_name,
                "credit_code": company.credit_code,
                "total_price": float(quote.amount) if quote is not None else None,
                "total_source": quote.source_kind if quote is not None else None,
                "has_quote": quote is not None,
            }
        )

    enabled_rules = [rule for rule in rules if rule.enabled]
    all_pass = 0
    suspected_fail = 0
    pending = 0
    for company in companies:
        statuses = [
            _effective_status(result_map.get((rule.id, company.id)))
            for rule in enabled_rules
        ]
        if any(status == "fail" for status in statuses):
            suspected_fail += 1
        elif enabled_rules and all(status == "pass" for status in statuses):
            all_pass += 1
        else:
            pending += 1

    tender_file_count = (
        db.scalar(
            select(func.count())
            .select_from(OriginalFile)
            .where(
                OriginalFile.project_id == project.id,
                OriginalFile.kind == "tender",
                OriginalFile.is_active.is_(True),
            )
        )
        or 0
    )
    return {
        "llm_enabled": bool(
            build_llm_provider(rule_service.active_llm_config(db))
        ),
        "kpis": {
            "companies": len(companies),
            "all_pass": all_pass,
            "suspected_fail": suspected_fail,
            "pending": pending,
        },
        "control_price": (
            float(project.control_price) if project.control_price is not None else None
        ),
        "tender_file_count": int(tender_file_count),
        "categories": [
            {"key": key, "label": label} for key, label in CATEGORY_LABELS.items()
        ],
        "companies": company_items,
        "rules": [rule_payload(rule) for rule in rules],
        "results": [
            result_payload(result, reviewers.get(result.reviewed_by))
            for result in results
        ],
    }


def _status_mark(status: str | None) -> str:
    return {
        "pass": "✔ 符合",
        "warn": "⚠ 待核实",
        "fail": "✖ 疑似废标",
    }.get(status or "", "未预审")


def _format_time(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=utcnow().tzinfo)
    return _format_display_time(value)


def export_compliance_excel(db: Session, project: Project) -> tuple[bytes, str]:
    """导出双 Sheet 工作簿：符合性审查矩阵 + 异常与复核明细。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    view = build_compliance_view(db, project)
    rules = [rule for rule in view["rules"] if rule["enabled"]]
    companies = view["companies"]
    result_map = {
        (item["rule_id"], item["company_id"]): item for item in view["results"]
    }

    wb = Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="2F5597")
    wrap = Alignment(wrap_text=True, vertical="top")

    def clip(value):
        return clean_excel_text(value)

    def cell_value(value):
        return safe_excel_cell(clip(value))

    def write_header(ws, headers, widths):
        ws.append([cell_value(header) for header in headers])
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for index, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(index)].width = width
        ws.freeze_panes = "A2"

    def style_body(ws):
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = wrap

    # Sheet 1：符合性审查矩阵
    matrix_ws = wb.active
    matrix_ws.title = "符合性审查矩阵"
    matrix_headers = ["序号", "审查项", "分类", "废标项"]
    for company in companies:
        price = (
            f"{_fmt_amount(company['total_price'])} 元"
            if company.get("has_quote")
            else "未识别报价"
        )
        matrix_headers.append(f"{company['company_name']}\n{price}")
    matrix_ws.append([cell_value(header) for header in matrix_headers])
    for cell in matrix_ws[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for index, rule in enumerate(rules, start=1):
        row: list = [
            index,
            rule["name"],
            rule["category_label"],
            "★" if rule["is_critical"] else "",
        ]
        for company in companies:
            result = result_map.get((rule["id"], company["id"]))
            if result is None:
                row.append("未预审")
                continue
            status = result["effective_status"]
            parts = [_status_mark(status), result["summary"]]
            if result["is_manual"]:
                parts.append("已裁定")
            if result["manual_note"]:
                parts.append(f"复核意见：{result['manual_note']}")
            row.append("\n".join(part for part in parts if part))
        matrix_ws.append([cell_value(value) for value in row])
    first_widths = [6, 34, 16, 10] + [30 for _ in companies]
    for index, width in enumerate(first_widths, start=1):
        matrix_ws.column_dimensions[get_column_letter(index)].width = width
    matrix_ws.freeze_panes = "A2"
    matrix_ws.auto_filter.ref = matrix_ws.dimensions
    style_body(matrix_ws)

    # Sheet 2：异常与复核明细
    detail_ws = wb.create_sheet("异常与复核明细")
    detail_headers = [
        "序号",
        "审查项",
        "分类",
        "企业",
        "自动判定",
        "自动摘要",
        "人工裁定",
        "复核意见",
        "复核人",
        "复核时间",
        "招标要求",
        "招标来源",
        "投标来源",
    ]
    rule_by_id = {rule["id"]: rule for rule in view["rules"]}
    company_by_id = {company["id"]: company for company in companies}
    detail_rows: list[list] = []
    index = 0
    for result in view["results"]:
        rule = rule_by_id.get(result["rule_id"])
        company = company_by_id.get(result["company_id"])
        if rule is None or company is None or not rule.get("enabled"):
            continue
        effective = result["effective_status"]
        if effective == "pass" and not result["is_manual"] and not result["manual_note"]:
            continue
        index += 1
        tender_source = rule.get("tender_source") or {}
        tender_location = ""
        if tender_source.get("file_name"):
            tender_location = f"{tender_source['file_name']} 第{tender_source.get('page_index') or 1}页"
        bid_source = result.get("bid_source") or {}
        bid_location = ""
        if bid_source.get("file_name"):
            bid_location = f"{bid_source['file_name']} 第{bid_source.get('page_index') or 1}页"
            if bid_source.get("snippet"):
                bid_location += f"：{bid_source['snippet']}"
        detail_rows.append(
            [
                index,
                rule["name"],
                rule["category_label"],
                company["company_name"],
                _status_mark(result["auto_status"]),
                result["summary"],
                _status_mark(result["manual_status"]) if result["manual_status"] else "",
                result["manual_note"],
                result.get("reviewed_by_name") or "",
                _format_time(result.get("reviewed_at")),
                rule.get("tender_requirement") or "",
                tender_location,
                bid_location,
            ]
        )
    write_header(
        detail_ws,
        detail_headers,
        [6, 30, 14, 22, 12, 30, 12, 30, 12, 18, 36, 24, 36],
    )
    for row in detail_rows:
        detail_ws.append([cell_value(value) for value in row])
    detail_ws.auto_filter.ref = detail_ws.dimensions
    style_body(detail_ws)

    buffer = BytesIO()
    wb.save(buffer)
    filename = f"{project.project_name}-符合性审查表.xlsx"
    return buffer.getvalue(), filename
