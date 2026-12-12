"""A4：人员重复的强身份锚点分层与冲突降噪。"""

from __future__ import annotations

import json

from app.analysis.personnel import (
    build_personnel_evidences,
    extract_identity_anchors,
    extract_people,
)
from app.analysis.risk import personnel_risk
from app.analysis.sources import BlockRef


def _block(text: str, *, company_id="c1", company_name="甲公司") -> BlockRef:
    return BlockRef(
        company_id=company_id,
        company_name=company_name,
        file_id=f"f-{company_id}",
        file_name=f"{company_name}-标书.docx",
        file_type="docx",
        file_version=1,
        page_index=1,
        printed_page_number=None,
        block_id=f"b-{company_id}",
        block_index=0,
        content=text,
        normalized=text,
        block_type="paragraph",
    )


def _people(text: str, *, company_id="c1", company_name="甲公司"):
    return extract_people([_block(text, company_id=company_id, company_name=company_name)])


def _drafts(text_a: str, text_b: str):
    return build_personnel_evidences(
        _people(text_a, company_id="c1", company_name="甲公司"),
        _people(text_b, company_id="c2", company_name="乙公司"),
    )


def test_identity_anchor_extraction_covers_id_certificate_and_phone():
    text = (
        "项目经理：张伟 身份证号：110101199001011234 "
        "注册号：京1112018201900123 手机：13800138000"
    )
    anchors = extract_identity_anchors(text, text.index("张伟"), text.index("张伟") + 2)
    assert anchors["id_card"] == {"110101199001011234"}
    assert anchors["certificate"] == {"京1112018201900123"}
    assert anchors["phone"] == {"13800138000"}


def test_same_name_with_shared_id_card_is_high_risk_and_masked():
    drafts = _drafts(
        "项目经理：张伟 身份证号：110101199001011234",
        "项目经理：张伟 身份证号：110101199001011234",
    )
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft.subtype == "exact_with_anchor"
    assert draft.severity == "high"
    assert draft.evidence_data["match_confidence"] == "strong_anchor"
    matched = draft.evidence_data["matched_anchors"][0]
    assert matched["type"] == "id_card"
    assert matched["value"] == "110101********1234"
    payload = json.dumps(draft.evidence_data, ensure_ascii=False)
    assert "110101199001011234" not in payload
    assert "110101********1234" in payload
    assert "身份证号" in draft.summary


def test_same_name_with_shared_phone_or_certificate_is_anchored():
    phone_drafts = _drafts(
        "项目经理：张伟 手机：13900139000",
        "项目经理：张伟 手机：13900139000",
    )
    assert phone_drafts[0].severity == "high"
    assert phone_drafts[0].evidence_data["matched_anchors"][0]["type"] == "phone"

    cert_drafts = _drafts(
        "项目经理：张伟 注册号：京1112018201900123",
        "项目经理：张伟 注册号：京1112018201900123",
    )
    assert cert_drafts[0].severity == "high"
    matched = cert_drafts[0].evidence_data["matched_anchors"][0]
    assert matched["type"] == "certificate"
    assert matched["value"].startswith("京1")
    assert "****" in matched["value"]


def test_same_name_with_conflicting_id_cards_is_excluded():
    drafts = _drafts(
        "项目经理：张伟 身份证号：110101199001011234",
        "项目经理：张伟 身份证号：110101199001019999",
    )
    assert drafts == []


def test_same_name_without_anchors_is_marked_name_only():
    drafts = _drafts("项目经理：张伟", "项目经理：张伟")
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft.subtype == "exact_name"
    assert draft.evidence_data["match_confidence"] == "name_only"
    assert "人工核验" in draft.evidence_data["note"]


def test_different_names_with_same_id_card_is_high_risk():
    drafts = _drafts(
        "项目经理：张伟 身份证号：110101199001011234",
        "项目经理：李强 身份证号：110101199001011234",
    )
    identity = [draft for draft in drafts if draft.subtype == "strong_anchor"]
    assert len(identity) == 1
    draft = identity[0]
    assert draft.severity == "high"
    assert draft.evidence_data["match_confidence"] == "strong_anchor"
    assert draft.evidence_data["name_a"] == "张伟"
    assert draft.evidence_data["name_b"] == "李强"
    assert "高度疑似同一人" in draft.summary


def test_masked_shared_id_is_treated_as_anchor():
    drafts = _drafts(
        "项目经理：张伟 身份证号：110101********1234",
        "项目经理：张伟 身份证号：110101********1234",
    )
    assert drafts[0].subtype == "exact_with_anchor"
    assert drafts[0].evidence_data["matched_anchors"][0]["value"] == "110101********1234"


def test_strong_anchor_raises_personnel_risk_directly():
    level, reasons = personnel_risk(1, 0, strong_anchor_count=1)
    assert level == "high"
    assert any("强锚点" in reason for reason in reasons)
    # 没有强锚点时保持原有阈值逻辑
    assert personnel_risk(1, 0)[0] == "medium"
