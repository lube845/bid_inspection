"""解析预处理：空白规整、PDF 页眉页脚/页码识别与剥离。"""

from __future__ import annotations

import pytest

from app.services.furniture import strip_page_furniture, strip_page_numbers
from app.services.parser import parse_document
from app.services.pdfgeom import LineGeometry, PageGeometry
from app.utils.text import tidy_whitespace


def test_tidy_whitespace_normalizes_layout():
    raw = "  第一段　\r\n\r\n\r\n第二段\t\r\n　"
    assert tidy_whitespace(raw) == "第一段\n\n第二段"


def test_repeated_header_footer_and_page_numbers_are_removed():
    body = "本项目实施方案包含质量管理、安全管理和进度管理三部分内容，具体措施如下。"
    pages = [
        f"某某公司投标文件\n第一章 总体方案\n{body}\n第 {index} 页 / 共 3 页"
        for index in (1, 2, 3)
    ]
    cleaned = strip_page_furniture(pages)
    assert all("某某公司投标文件" not in page for page in cleaned)
    assert all("第 1 页" not in page and "共 3 页" not in page for page in cleaned)
    # 章节标题放行，正文保留
    assert all("第一章 总体方案" in page for page in cleaned)
    assert all(body in page for page in cleaned)


def test_geometric_small_bottom_page_number_is_removed():
    pages = [
        "正文第一行内容足够长\n正文第二行内容足够长\n正文第三行内容足够长\n1",
        "另一页正文第一行\n另一页正文第二行\n另一页正文第三行\n2",
    ]
    geometry = [
        PageGeometry(
            height=1000,
            lines=[
                LineGeometry(y=820, font_size=10),
                LineGeometry(y=760, font_size=10),
                LineGeometry(y=700, font_size=10),
                LineGeometry(y=30, font_size=6),
            ],
        ),
        PageGeometry(
            height=1000,
            lines=[
                LineGeometry(y=820, font_size=10),
                LineGeometry(y=760, font_size=10),
                LineGeometry(y=700, font_size=10),
                LineGeometry(y=30, font_size=6),
            ],
        ),
    ]
    cleaned = strip_page_furniture(pages, geometry=geometry)
    assert "1" not in cleaned[0]
    assert "正文第一行内容足够长" in cleaned[0]


def test_strip_page_numbers_only_removes_explicit_page_lines():
    text = "正文最后一行是金额 1000000\n第 3 页 共 8 页"
    cleaned = strip_page_numbers([text])[0]
    assert "1000000" in cleaned
    assert "第 3 页" not in cleaned


def test_txt_parser_tidies_whitespace_and_removes_page_lines(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_bytes("  第一段内容   \r\n\r\n\r\n第二段内容\r\n第 2 页 共 2 页\r\n".encode())
    parsed = parse_document(path, "txt")
    assert parsed.pages
    text = parsed.pages[0].page_text
    assert "第一段内容" in text
    assert "第 2 页" not in text
    assert "\r" not in text
