"""人员重复分析（V1 规则版）.

通过岗位关键词 + 姓名模式抽取人员，跨企业同名/近名结果作为核查线索。
注意：同名不等于同一人，系统只输出线索，需结合证件号等人工确认。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from app.analysis.base import EvidenceDraft
from app.analysis.sources import BlockRef
from app.analysis.thresholds import personnel_thresholds
from app.models.enums import EvidenceType, RiskLevel
from app.utils.text import compact_snippet, fold_for_match

ROLES = (
    "项目负责人",
    "项目经理",
    "技术负责人",
    "法定代表人",
    "授权代表",
    "造价人员",
    "预算员",
    "施工人员",
    "设计负责人",
    "设计师",
    "项目总监",
    "安全员",
    "质检员",
    "联系人",
    "项目组成员",
    # 实施/交付类岗位在信息化、设备类标书里很常见，此前不在词表里，
    # 导致「实施工程师：王强」这类人员整条漏报（QA 报告首轮第 1 条）。
    "实施工程师",
    "实施负责人",
    "实施人员",
    "运维负责人",
    "售后负责人",
    "资料员",
    "材料员",
    "施工员",
)

# 岗位（角色）在文本里可能以更短的称谓出现，例如「项目经理」写成「项目负责人」，
# 或「技术负责人」写作「技术总工」。岗位关键词本身不参与筛选（见 roles 参数），
# 这里保留一份更宽的词表把人物抽取出来，再由调用方按关键岗位范围过滤。
_ROLE_ALIASES = ("总工", "技术总监", "安全负责人", "质量负责人", "副总", "负责人")
_ROLE_ALT = "|".join(sorted({*ROLES, *_ROLE_ALIASES}, key=len, reverse=True))
_AFTER_ROLE = re.compile(
    rf"({_ROLE_ALT})(?:（[^）]{{0,12}}）)?[ \t]*(?:姓名)?[ \t]*[:：为是]?[ \t]*"
    r"([一-龥]{2,4})(?=\s|$|[,，。；;、）)（(]|\d)"
)
# 姓名必须在自然边界之后，避免把“过程中建立项目经理负责制”里的“程中建立”当成姓名
_BEFORE_ROLE = re.compile(
    r"(?<![一-龥])([一-龥]{2,4})[ \t]*[（(]?[ \t]*" rf"({_ROLE_ALT})"
)
_NAME_LABEL = re.compile(r"姓名[ \t]*[:：][ \t]*([一-龥]{2,4})(?=\s|$|[,，。；;、）)（(]|\d)")

_SURNAMES = set(
    "王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董袁潘于蒋蔡余杜叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛闫段雷侯龙史陶黎贺顾毛郝龚邵万钱严覃武戴莫孔向汤"
)
_COMPOUND_SURNAMES = {"欧阳", "司马", "上官", "诸葛", "东方", "皇甫", "尉迟", "公孙", "慕容", "司徒"}

_STOP_WORDS = {
    "负责",
    "代表",
    "人员",
    "经理",
    "总监",
    "项目",
    "技术",
    "管理",
    "公司",
    "有限",
    "姓名",
    "联系",
    "电话",
    "地址",
    "标书",
    "文件",
    "工作",
    "以上",
    "如下",
    "详见",
    "本项",
    "投标",
    "招标",
}


@dataclass
class PersonOccurrence:
    name: str
    role: str
    block: BlockRef
    start: int
    end: int
    #: 姓名邻近窗口内抽取到的身份锚点：id_card / certificate / phone
    anchors: dict[str, set[str]] = field(default_factory=dict)


# --- 身份锚点抽取 -----------------------------------------------------------
# 18 位标准身份证号（末位可为 X）与常见脱敏写法：
#   110101199001011234 / 110101********1234 / 1101011990****1234
_ID_CARD_FULL = re.compile(r"(?<!\d)(\d{17}[\dXx])(?!\d)")
_ID_CARD_MASKED = re.compile(r"(?<!\d)(\d{6}(?:\d{4})?[\*＊xX]{4,8}\d{3,4}[Xx]?)(?!\d)")
# 11 位大陆手机号
_MOBILE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
# 建造师 / 监理工程师 / 造价工程师等注册证书的常见地区前缀写法：
#   京1112018201900123、粤1442019202001234
_CERT_REGIONAL = re.compile(
    r"(?<![A-Za-z0-9])([京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
    r"[A-Za-z]?\d{8,20})(?![A-Za-z0-9])"
)
# 建[造]xxxx 等带方括号的注册编号
_CERT_BRACKET = re.compile(r"(建\s*[\[【（(]?\s*造\s*[\]】）)]?\s*[A-Za-z0-9\-]{4,40})")
# 「证书编号 / 注册号 / 执业证号 / 资格证号」后的编号
_CERT_KEYWORD = re.compile(
    r"(?:证书编号|注册编号|注册号|执业证号|资格证号|证书号|注册证书号)"
    r"\s*[:：]?\s*([A-Za-z0-9一-龥\-\[\]（）()【】]{4,40})"
)
_MASK_CHARS = "*＊"


def _normalize_anchor(value: str) -> str:
    return re.sub(r"\s+", "", value or "").upper()


def _is_masked(value: str) -> bool:
    return any(char in value for char in _MASK_CHARS)


def _mask_anchor(kind: str, value: str) -> str:
    """展示用脱敏：身份证保留前 6 后 4，证书保留前 2 后 4，手机保留前 3 后 4。"""
    if not value:
        return value
    if kind == "id_card" and _is_masked(value):
        return value
    if kind == "phone" and len(value) >= 7:
        return f"{value[:3]}****{value[-4:]}"
    if kind == "id_card" and len(value) >= 10:
        return f"{value[:6]}********{value[-4:]}"
    if len(value) > 8:
        return f"{value[:2]}****{value[-4:]}"
    return value


def _collect_anchors(text: str) -> dict[str, set[str]]:
    anchors: dict[str, set[str]] = {"id_card": set(), "certificate": set(), "phone": set()}
    for pattern in (_ID_CARD_FULL, _ID_CARD_MASKED):
        for match in pattern.finditer(text):
            anchors["id_card"].add(_normalize_anchor(match.group(1)))
    for match in _MOBILE.finditer(text):
        anchors["phone"].add(_normalize_anchor(match.group(1)))
    for pattern in (_CERT_REGIONAL, _CERT_BRACKET):
        for match in pattern.finditer(text):
            anchors["certificate"].add(_normalize_anchor(match.group(1)))
    for match in _CERT_KEYWORD.finditer(text):
        value = _normalize_anchor(match.group(1)).strip("[]【】（）()")
        # 证书编号至少包含 4 位数字，避免把「详见附件」之类的说明当成编号
        if len(re.findall(r"\d", value)) >= 4:
            anchors["certificate"].add(value)
    return anchors


def _merge_anchor_sets(items: list[PersonOccurrence]) -> dict[str, set[str]]:
    merged: dict[str, set[str]] = {"id_card": set(), "certificate": set(), "phone": set()}
    for item in items:
        for kind, values in (item.anchors or {}).items():
            merged.setdefault(kind, set()).update(values)
    return merged


def _window_around(content: str, start: int, end: int) -> str:
    """姓名所在行 + 下一行（必要时再加前一行）作为锚点抽取窗口。"""
    line_start = content.rfind("\n", 0, max(0, start)) + 1
    line_end = content.find("\n", min(len(content), end))
    if line_end < 0:
        line_end = len(content)
    next_end = content.find("\n", line_end + 1) if line_end < len(content) else -1
    if next_end < 0:
        next_end = len(content)
    window = content[line_start:next_end]
    found = _collect_anchors(window)
    if any(found.values()):
        return window
    previous_start = content.rfind("\n", 0, max(0, line_start - 1)) + 1
    return content[previous_start:next_end]


def extract_identity_anchors(content: str, start: int, end: int) -> dict[str, set[str]]:
    """在姓名邻近窗口内抽取身份证号、执业/注册证书编号与手机号。"""
    return _collect_anchors(_window_around(content, start, end))


def _mask_sensitive_text(text: str) -> str:
    """证据摘要中的身份证号/手机号/证书编号统一脱敏，避免明文入库展示。"""
    if not text:
        return text
    text = _ID_CARD_FULL.sub(
        lambda match: _mask_anchor("id_card", match.group(1)), text
    )
    text = _MOBILE.sub(lambda match: _mask_anchor("phone", match.group(1)), text)
    text = _CERT_REGIONAL.sub(
        lambda match: _mask_anchor("certificate", match.group(1)), text
    )
    text = _CERT_BRACKET.sub(
        lambda match: _mask_anchor("certificate", match.group(1)), text
    )
    return text


def _valid_name(name: str) -> bool:
    if not (2 <= len(name) <= 4):
        return False
    if name in _STOP_WORDS or any(bad in name for bad in _STOP_WORDS):
        return False
    if name[:2] in _COMPOUND_SURNAMES:
        return len(name) >= 3
    return name[0] in _SURNAMES


def extract_people(
    blocks: list[BlockRef], key_positions: list[str] | None = None
) -> list[PersonOccurrence]:
    """抽取人员出现位置。

    ``key_positions`` 非空时只保留岗位命中这些关键词的人员（子串匹配，例如
    「项目负责人」命中「负责人」）。它对应规则页的「关键岗位范围」参数——
    此前该参数只记录不生效，这里把它接到检测引擎。
    """
    positions = [p for p in (key_positions or []) if p]

    def role_allowed(role: str) -> bool:
        if not positions:
            return True
        if role == "未标注岗位":
            # 没标注岗位的姓名无法判断是否属于关键岗位，保守保留
            return True
        return any(position in role or role in position for position in positions)

    occurrences: list[PersonOccurrence] = []
    seen: set[tuple[str, str, str]] = set()
    for block in blocks:
        # 在「折叠兼容字符」后的文本上匹配：PDF 常把「目/人/工」等字映射成
        # 康熙部首，渲染一样但码位不同，直接对原文跑正则会整份文件漏报。
        # 折叠是逐字符 1:1 的，匹配偏移可以直接映射回原文。
        text, offsets = fold_for_match(block.content)

        def span(start: int, end: int) -> tuple[int, int]:
            """折叠文本上的偏移 → 原文偏移（end 取最后一个字符的下一位）。"""
            if not offsets:
                return 0, 0
            start = max(0, min(start, len(offsets) - 1))
            end = max(start + 1, min(end, len(offsets)))
            return offsets[start], offsets[end - 1] + 1

        for match in _AFTER_ROLE.finditer(text):
            role, name = match.group(1), match.group(2)
            if not _valid_name(name) or not role_allowed(role):
                continue
            key = (name, role, block.block_id)
            if key in seen:
                continue
            seen.add(key)
            start, end = span(match.start(2), match.end(2))
            occurrences.append(
                PersonOccurrence(
                    name,
                    role,
                    block,
                    start,
                    end,
                    extract_identity_anchors(block.content, start, end),
                )
            )
        for match in _BEFORE_ROLE.finditer(text):
            name, role = match.group(1), match.group(2)
            if not _valid_name(name) or not role_allowed(role):
                continue
            key = (name, role, block.block_id)
            if key in seen:
                continue
            seen.add(key)
            start, end = span(match.start(1), match.end(1))
            occurrences.append(
                PersonOccurrence(
                    name,
                    role,
                    block,
                    start,
                    end,
                    extract_identity_anchors(block.content, start, end),
                )
            )
        for match in _NAME_LABEL.finditer(text):
            name = match.group(1)
            if not _valid_name(name):
                continue
            key = (name, "未标注岗位", block.block_id)
            if key in seen:
                continue
            seen.add(key)
            start, end = span(match.start(1), match.end(1))
            occurrences.append(
                PersonOccurrence(
                    name,
                    "未标注岗位",
                    block,
                    start,
                    end,
                    extract_identity_anchors(block.content, start, end),
                )
            )
    return occurrences


def _source(occ: PersonOccurrence) -> dict:
    source = occ.block.source(occ.start, occ.end)
    source["snippet"] = _mask_sensitive_text(source.get("snippet") or "")
    return source


def _occurrence_payload(occ: PersonOccurrence) -> dict:
    return {
        "name": occ.name,
        "role": occ.role,
        "company_name": occ.block.company_name,
        "file_id": occ.block.file_id,
        "file_name": occ.block.file_name,
        "page_index": occ.block.page_index,
        "printed_page_number": occ.block.printed_page_number,
        "block_id": occ.block.block_id,
        "section_path": occ.block.section_path,
        "sheet_name": occ.block.sheet_name,
        "snippet": _mask_sensitive_text(compact_snippet(occ.block.content, 200)),
        "identity_anchors": {
            kind: [_mask_anchor(kind, value) for value in sorted(values)]
            for kind, values in (occ.anchors or {}).items()
            if values
        },
    }


_ANCHOR_LABELS = {
    "id_card": "身份证号",
    "certificate": "执业/注册证书编号",
    "phone": "手机号",
}


def _shared_anchors(
    anchors_a: dict[str, set[str]],
    anchors_b: dict[str, set[str]],
    kinds: tuple[str, ...],
) -> list[dict]:
    matched: list[dict] = []
    for kind in kinds:
        for value in sorted(anchors_a.get(kind, set()) & anchors_b.get(kind, set())):
            matched.append(
                {
                    "type": kind,
                    "label": _ANCHOR_LABELS.get(kind, kind),
                    "value": _mask_anchor(kind, value),
                }
            )
    return matched


def _has_clear_conflict(
    anchors_a: dict[str, set[str]], anchors_b: dict[str, set[str]]
) -> bool:
    """同名但同类型强锚点明确不一致 → 视为误报。

    只用**未脱敏**的身份证号 / 证书编号判断：脱敏值缺少中间位，无法据此断定
    是不同的人；任一侧缺失该类型也不构成冲突。
    """
    for kind in ("id_card", "certificate"):
        values_a = {value for value in anchors_a.get(kind, set()) if not _is_masked(value)}
        values_b = {value for value in anchors_b.get(kind, set()) if not _is_masked(value)}
        if values_a and values_b and not (values_a & values_b):
            return True
    return False


def _masked_anchor_payload(anchors: dict[str, set[str]]) -> dict[str, list[str]]:
    return {
        kind: [_mask_anchor(kind, value) for value in sorted(values)]
        for kind, values in anchors.items()
        if values
    }


def _identity_info(
    anchors_a: dict[str, set[str]], anchors_b: dict[str, set[str]]
) -> str:
    parts: list[str] = []
    for kind in ("id_card", "certificate", "phone"):
        values = sorted(anchors_a.get(kind, set()) | anchors_b.get(kind, set()))
        masked = [_mask_anchor(kind, value) for value in values]
        if masked:
            parts.append(f"{_ANCHOR_LABELS.get(kind, kind)} {'、'.join(masked)}")
    return "；".join(parts)


def _anchored_note(matched: list[dict]) -> str:
    labels = "、".join(dict.fromkeys(item["label"] for item in matched))
    values = "、".join(dict.fromkeys(item["value"] for item in matched))
    return (
        f"两家企业的同一姓名命中相同{labels}（{values}），属于强身份锚点，"
        "人员重复风险高；仍建议结合证件原件复核。"
    )


def build_personnel_evidences(
    occurrences_a: list[PersonOccurrence],
    occurrences_b: list[PersonOccurrence],
    *,
    thresholds: dict | None = None,
) -> list[EvidenceDraft]:
    rules = personnel_thresholds(thresholds)
    by_name_a: dict[str, list[PersonOccurrence]] = {}
    by_name_b: dict[str, list[PersonOccurrence]] = {}
    for occ in occurrences_a:
        by_name_a.setdefault(occ.name, []).append(occ)
    for occ in occurrences_b:
        by_name_b.setdefault(occ.name, []).append(occ)

    drafts: list[EvidenceDraft] = []
    identity_pairs: set[frozenset[str]] = set()
    exact_names = set(by_name_a) & set(by_name_b)
    for name in sorted(exact_names):
        a_list, b_list = by_name_a[name], by_name_b[name]
        company_a = a_list[0].block.company_name
        company_b = b_list[0].block.company_name
        roles = sorted({o.role for o in a_list + b_list})
        anchors_a = _merge_anchor_sets(a_list)
        anchors_b = _merge_anchor_sets(b_list)
        matched = _shared_anchors(
            anchors_a, anchors_b, ("id_card", "certificate", "phone")
        )
        if matched:
            drafts.append(
                EvidenceDraft(
                    evidence_type=EvidenceType.PERSONNEL.value,
                    subtype="exact_with_anchor",
                    severity=RiskLevel.HIGH.value,
                    summary=(
                        f"人员“{name}”同时出现在 {company_a} 与 {company_b}，"
                        f"且命中相同{_ANCHOR_LABELS[matched[0]['type']]}"
                        f"（{matched[0]['value']}），涉岗：{'、'.join(roles)}"
                    ),
                    evidence_data={
                        "name": name,
                        "match_type": "exact",
                        "match_confidence": "strong_anchor",
                        "roles": roles,
                        "matched_anchors": matched,
                        "anchors_a": _masked_anchor_payload(anchors_a),
                        "anchors_b": _masked_anchor_payload(anchors_b),
                        "identity_info": _identity_info(anchors_a, anchors_b),
                        "occurrences_a": [_occurrence_payload(o) for o in a_list],
                        "occurrences_b": [_occurrence_payload(o) for o in b_list],
                        "note": _anchored_note(matched),
                    },
                    source_a=_source(a_list[0]),
                    source_b=_source(b_list[0]),
                )
            )
            continue
        # 同名但身份证号/证书编号明确不一致：自动排除误报，不生成重复人员证据
        if _has_clear_conflict(anchors_a, anchors_b):
            continue
        severity = (
            RiskLevel.HIGH.value
            if len(a_list) + len(b_list) >= 4
            else RiskLevel.MEDIUM.value
        )
        drafts.append(
            EvidenceDraft(
                evidence_type=EvidenceType.PERSONNEL.value,
                subtype="exact_name",
                severity=severity,
                summary=(
                    f"人员姓名“{name}”同时出现在 {company_a} 与 {company_b}，"
                    f"涉及岗位：{'、'.join(roles)}"
                ),
                evidence_data={
                    "name": name,
                    "match_type": "exact",
                    # 仅姓名相同：保留为核查线索，不能与强锚点命中混淆
                    "match_confidence": "name_only",
                    "roles": roles,
                    "matched_anchors": [],
                    "anchors_a": _masked_anchor_payload(anchors_a),
                    "anchors_b": _masked_anchor_payload(anchors_b),
                    "identity_info": _identity_info(anchors_a, anchors_b),
                    "occurrences_a": [_occurrence_payload(o) for o in a_list],
                    "occurrences_b": [_occurrence_payload(o) for o in b_list],
                    "note": (
                        "仅姓名相同，未命中相同身份证号/执业证书/手机号；"
                        "同名不代表同一人，需结合证件号码人工核验"
                    ),
                },
                source_a=_source(a_list[0]),
                source_b=_source(b_list[0]),
            )
        )

    # 不同姓名但身份证号 / 执业证书编号完全相同：身份本身相同，直接高风险
    for name_a, a_list in by_name_a.items():
        for name_b, b_list in by_name_b.items():
            if name_a == name_b:
                continue
            pair_key = frozenset((name_a, name_b))
            if pair_key in identity_pairs:
                continue
            anchors_a = _merge_anchor_sets(a_list)
            anchors_b = _merge_anchor_sets(b_list)
            matched = _shared_anchors(
                anchors_a, anchors_b, ("id_card", "certificate")
            )
            if not matched:
                continue
            identity_pairs.add(pair_key)
            drafts.append(
                EvidenceDraft(
                    evidence_type=EvidenceType.PERSONNEL.value,
                    subtype="strong_anchor",
                    severity=RiskLevel.HIGH.value,
                    summary=(
                        f"人员“{name_a}”（{a_list[0].block.company_name}）与"
                        f"“{name_b}”（{b_list[0].block.company_name}）姓名不同，"
                        f"但命中相同{_ANCHOR_LABELS[matched[0]['type']]}"
                        f"（{matched[0]['value']}），高度疑似同一人"
                    ),
                    evidence_data={
                        "name_a": name_a,
                        "name_b": name_b,
                        "match_type": "identity",
                        "match_confidence": "strong_anchor",
                        "matched_anchors": matched,
                        "anchors_a": _masked_anchor_payload(anchors_a),
                        "anchors_b": _masked_anchor_payload(anchors_b),
                        "identity_info": _identity_info(anchors_a, anchors_b),
                        "occurrences_a": [_occurrence_payload(o) for o in a_list],
                        "occurrences_b": [_occurrence_payload(o) for o in b_list],
                        "note": _anchored_note(matched),
                    },
                    source_a=_source(a_list[0]),
                    source_b=_source(b_list[0]),
                )
            )

    # 疑似相似姓名（例如“李娜”/“李那”），作为低风险线索保留。
    # 已有强身份锚点命中的姓名对不再重复生成低风险线索。
    seen_pairs: set[frozenset[str]] = set()
    for name_a, a_list in by_name_a.items():
        for name_b, b_list in by_name_b.items():
            if name_a == name_b:
                continue
            pair_key = frozenset((name_a, name_b))
            if pair_key in seen_pairs or pair_key in identity_pairs:
                continue
            if len(name_a) < 3 or len(name_b) < 3:
                continue
            ratio = SequenceMatcher(None, name_a, name_b).ratio()
            if ratio < rules["similar_name_ratio"]:
                continue
            seen_pairs.add(pair_key)
            drafts.append(
                EvidenceDraft(
                    evidence_type=EvidenceType.PERSONNEL.value,
                    subtype="similar_name",
                    severity=RiskLevel.LOW.value,
                    summary=(
                        f"疑似相似姓名“{name_a}”与“{name_b}”分别出现在 "
                        f"{a_list[0].block.company_name} 与 {b_list[0].block.company_name}"
                    ),
                    evidence_data={
                        "name_a": name_a,
                        "name_b": name_b,
                        "match_type": "similar",
                        "match_confidence": "name_only",
                        "similarity": round(ratio, 3),
                        "occurrences_a": [_occurrence_payload(o) for o in a_list],
                        "occurrences_b": [_occurrence_payload(o) for o in b_list],
                    },
                    source_a=_source(a_list[0]),
                    source_b=_source(b_list[0]),
                )
            )
    return drafts
