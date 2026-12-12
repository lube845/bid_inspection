"""A5：DOCX 章节路径与真实/估算页码定位。"""

from __future__ import annotations

from docx import Document
from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement

from app.analysis.sources import BlockRef
from app.services.parser import parse_document
from app.services.results_service import _source_summary


def _save(document, path):
    document.save(path)
    return path


def test_explicit_page_break_advances_page_and_tracks_heading_path(tmp_path):
    document = Document()
    document.add_heading("第三章 技术方案", level=1)
    document.add_paragraph("第一页正文内容")
    paragraph = document.add_paragraph()
    paragraph.add_run("第一页末尾").add_break(WD_BREAK.PAGE)
    document.add_heading("3.1 施工组织", level=2)
    document.add_paragraph("第二页正文内容")
    path = _save(document, tmp_path / "方案.docx")

    parsed = parse_document(path, "docx")

    assert [page.page_index for page in parsed.pages] == [1, 2]
    assert "第三章 技术方案" in parsed.pages[0].page_text
    assert "第一页末尾" in parsed.pages[0].page_text
    assert "3.1 施工组织" in parsed.pages[1].page_text
    assert all("第一页正文" not in page.page_text for page in parsed.pages[1:])

    page1_paths = {block.section_path for block in parsed.pages[0].blocks}
    page2_paths = {block.section_path for block in parsed.pages[1].blocks}
    assert "第三章 技术方案" in page1_paths
    assert "第三章 技术方案 > 3.1 施工组织" in page2_paths


def test_page_break_before_and_last_rendered_break_are_recognized(tmp_path):
    document = Document()
    document.add_paragraph("第一页正文内容")
    before = document.add_paragraph("第二页正文内容")
    before.paragraph_format.page_break_before = True
    rendered = document.add_paragraph()
    run = rendered.add_run("第二页末尾")
    run._r.append(OxmlElement("w:lastRenderedPageBreak"))
    document.add_paragraph("第三页正文内容")
    path = _save(document, tmp_path / "分页.docx")

    parsed = parse_document(path, "docx")
    assert len(parsed.pages) == 3
    assert "第一页正文内容" in parsed.pages[0].page_text
    assert "第二页正文内容" in parsed.pages[1].page_text
    assert "第三页正文内容" in parsed.pages[2].page_text


def test_chinese_heading_patterns_build_section_path_without_word_styles(tmp_path):
    document = Document()
    document.add_paragraph("第一章 总体方案")
    document.add_paragraph("1.1 项目概况")
    document.add_paragraph("我方将按招标文件要求组织实施本项目。")
    path = _save(document, tmp_path / "章节.docx")

    parsed = parse_document(path, "docx")
    blocks = parsed.pages[0].blocks
    assert any(block.section_path == "第一章 总体方案" for block in blocks)
    assert any(
        block.section_path == "第一章 总体方案 > 1.1 项目概况" for block in blocks
    )
    # 正文块继承当前章节路径
    body = next(block for block in blocks if "组织实施" in block.content)
    assert body.section_path == "第一章 总体方案 > 1.1 项目概况"
    assert body.block_type == "paragraph"


def test_large_docx_without_markers_estimates_pages(tmp_path):
    document = Document()
    document.add_paragraph("施工组织设计内容" * 1000)  # 约 8000 字，无任何分页标记
    path = _save(document, tmp_path / "长文档.docx")

    parsed = parse_document(path, "docx")
    assert len(parsed.pages) >= 2
    assert [page.page_index for page in parsed.pages] == list(
        range(1, len(parsed.pages) + 1)
    )
    assert all(page.page_text.strip() for page in parsed.pages)
    assert "估算页码" in (parsed.pages[0].note or "")


def test_docx_section_path_reaches_evidence_source_and_export_summary(tmp_path):
    document = Document()
    document.add_heading("第一章 总体方案", level=1)
    document.add_paragraph("正文内容")
    path = _save(document, tmp_path / "来源.docx")

    parsed = parse_document(path, "docx")
    block = parsed.pages[0].blocks[-1]
    ref = BlockRef(
        company_id="c1",
        company_name="甲公司",
        file_id="f1",
        file_name="标书.docx",
        file_type="docx",
        file_version=1,
        page_index=parsed.pages[0].page_index,
        printed_page_number=None,
        block_id="b1",
        block_index=0,
        content=block.content,
        normalized=block.content,
        block_type=block.block_type,
        section_path=block.section_path,
    )
    source = ref.source()
    assert source["section_path"] == "第一章 总体方案"

    summary = _source_summary(source)
    assert summary["section_path"] == "第一章 总体方案"
    assert summary["sheet_name"] is None


def test_excel_sheet_name_reaches_source_summary():
    summary = _source_summary(
        {
            "file_name": "报价明细.xlsx",
            "file_type": "xlsx",
            "page_index": 2,
            "sheet_name": "报价明细",
        }
    )
    assert summary["sheet_name"] == "报价明细"
    assert summary["page_index"] == 2
