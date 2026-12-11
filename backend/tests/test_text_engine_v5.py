"""文本相似度引擎 v5：分块、精确召回、局部对齐、融合、扣减与加权定级。"""

from __future__ import annotations

from app.analysis.base import EvidenceDraft
from app.analysis.baseline import TenderBaseline
from app.analysis.chunking import build_chunks
from app.analysis.sources import BlockRef
from app.analysis.text_similarity import (
    TextIndex,
    build_text_evidences,
    content_profile,
    find_text_matches,
    summarize_drafts,
)
from app.analysis.thresholds import text_thresholds
from app.utils.text import normalize, stable_hash, tidy_whitespace


def make_block(
    text: str,
    company_id: str = "c1",
    company_name: str = "甲公司",
    block_id: str | None = None,
    page: int = 1,
    file_id: str = "f1",
) -> BlockRef:
    return BlockRef(
        company_id=company_id,
        company_name=company_name,
        file_id=file_id,
        file_name=f"{company_name}.pdf",
        file_type="pdf",
        file_version=1,
        page_index=page,
        printed_page_number=None,
        block_id=block_id or f"b{stable_hash(company_id + text[:20])}",
        block_index=0,
        content=text,
        normalized=normalize(text),
        block_type="paragraph",
    )


def unique_paragraph(tag: str, length: int = 900) -> str:
    """生成高信息量、不重复的中文文本。"""
    pieces = []
    index = 0
    while sum(len(piece) for piece in pieces) < length:
        pieces.append(f"{tag}第{index}条措施要求配置专人负责设备材料验收并记录隐患整改情况。")
        index += 1
    return "".join(pieces)[:length]


def test_tidy_whitespace_unifies_newlines_and_blank_lines():
    raw = "  第一段　\r\n\r\n\r\n第二段\t\r\n"
    assert tidy_whitespace(raw) == "第一段\n\n第二段"


def test_chunk_size_is_150_to_400_and_independent_of_blank_lines():
    rules = text_thresholds(None)
    paragraph = unique_paragraph("项目", 1200)
    with_blank = make_block(
        "\n\n".join(paragraph[i : i + 60] for i in range(0, len(paragraph), 60))
    )
    without_blank = make_block(
        "\n".join(paragraph[i : i + 60] for i in range(0, len(paragraph), 60))
    )
    chunks_a = build_chunks([with_blank], rules)
    chunks_b = build_chunks([without_blank], rules)
    assert [len(c.normalized) for c in chunks_a] == [len(c.normalized) for c in chunks_b]
    assert len(chunks_a) > 1
    assert all(len(c.normalized) <= 400 for c in chunks_a)
    assert all(len(c.normalized) >= 150 for c in chunks_a[:-1])


def test_exact_shingle_recall_returns_only_shared_blocks():
    rules = text_thresholds(None)
    shared = unique_paragraph("共同", 700)
    blocks_a = build_chunks([make_block(shared, company_id="c1")], rules)
    blocks_b = build_chunks([make_block(shared, company_id="c2")], rules)
    # 真正无关的内容：与共享段落没有任何共同的 3-gram（用另一套字表构造，
    # 避免 unique_paragraph 只改前缀时「无关」文本仍与共享文本高度重合）。
    unrelated = build_chunks(
        [
            make_block(
                "壹贰叁肆伍陆柒捌玖拾佰仟万亿元角分厘毫" * 40,
                company_id="c3",
            )
        ],
        rules,
    )
    index = TextIndex(rules)
    index.add_chunks(blocks_a + blocks_b + unrelated)
    candidates = index.candidates_between(blocks_a, blocks_b)
    assert candidates
    assert all(pair[0].company_id == "c1" and pair[1].company_id == "c2" for pair in candidates)
    assert not index.candidates_between(blocks_a, unrelated)


def test_adjacent_evidence_is_merged_into_one_continuous_match():
    text = unique_paragraph("连续", 1400)
    blocks_a = [make_block(text, company_id="c1", company_name="甲公司")]
    blocks_b = [make_block(text, company_id="c2", company_name="乙公司", file_id="f2")]
    matches = find_text_matches(blocks_a, blocks_b)
    assert matches
    drafts = build_text_evidences(matches, None)
    assert any(
        int(draft.evidence_data.get("merged_member_count") or 0) > 1 for draft in drafts
    )


def test_tender_deduction_is_continuous_and_order_independent():
    tender_text = unique_paragraph("招标公共要求", 320)
    unique_a = unique_paragraph("甲公司自主方案", 360)
    unique_b = unique_paragraph("乙公司自主方案", 360)
    blocks_a = [make_block(tender_text + unique_a, company_id="c1", company_name="甲公司")]
    blocks_b = [make_block(tender_text + unique_b, company_id="c2", company_name="乙公司", file_id="f2")]
    rules = text_thresholds(None)
    tender = TenderBaseline.from_chunks(
        build_chunks([make_block(tender_text, company_id="tender")], rules),
        rules["text_shingle_size"],
    )

    draft_ab = build_text_evidences(find_text_matches(blocks_a, blocks_b, tender), tender)
    draft_ba = build_text_evidences(find_text_matches(blocks_b, blocks_a, tender), tender)
    summary_ab = summarize_drafts(draft_ab)
    summary_ba = summarize_drafts(draft_ba)
    # 加权相似度、最高相似度、相似字符数均与 A/B 顺序无关
    assert summary_ab == summary_ba
    assert any(d.evidence_data["public_ratio"] > 0 for d in draft_ab)
    # 公共占比扣减后，有效字数小于原始相似字符数
    assert any(d.evidence_data["effective_chars"] < d.evidence_data["matched_chars"] for d in draft_ab)


def test_public_content_at_threshold_is_excluded():
    text = unique_paragraph("招标要求", 200)
    tender = TenderBaseline.from_chunks(
        build_chunks([make_block(text, company_id="tender")], text_thresholds(None)),
        3,
    )
    baseline_ratio = tender.coverage_ratio(normalize(text))
    assert baseline_ratio >= 0.99


def test_template_repetition_is_low_information():
    repeated = "本项目严格按照要求执行。" * 30
    effective, repetition, low_info = content_profile(repeated, repeated)
    assert low_info is True
    assert repetition < 0.5
    # 有效字数取去重 3-gram 数，远小于原文长度
    assert effective < len(normalize(repeated))


def test_weighted_summary_and_level_use_local_similarity():
    drafts = [
        EvidenceDraft(
            evidence_type="text",
            subtype="text_similarity",
            severity="none",
            summary="",
            evidence_data={
                "similarity": 0.9,
                "effective_chars": 100,
                "matched_chars": 90,
                "excluded_by_tender": False,
                "excluded_by_template": False,
                "low_information": False,
                "cover_only": False,
            },
        ),
        EvidenceDraft(
            evidence_type="text",
            subtype="text_similarity",
            severity="none",
            summary="",
            evidence_data={
                "similarity": 0.5,
                "effective_chars": 100,
                "matched_chars": 50,
                "excluded_by_tender": False,
                "excluded_by_template": False,
                "low_information": False,
                "cover_only": False,
            },
        ),
    ]
    weighted, maximum, matched, count = summarize_drafts(drafts)
    assert weighted == 0.7
    assert maximum == 0.9
    assert matched == 140
    assert count == 2
