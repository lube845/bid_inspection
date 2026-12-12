"""A3：Excel 工程量清单原生解析 + PDF 表格行坐标重建。"""

from __future__ import annotations

import io
import types
import zipfile

import pytest
from openpyxl import Workbook

from app.analysis.line_items import extract_line_items
from app.analysis.sources import BlockRef
from app.core.config import settings
from app.services.archive import expand_archive
from app.services.file_service import _validate_upload
from app.services.parser import parse_document
from app.services.pdfgeom import (
    TextFragment,
    _reconstruct_table_rows,
    extract_page_text_and_geometry,
)


def _xlsx(path, sheets: dict[str, list[list]]) -> None:
    workbook = Workbook()
    default = workbook.active
    workbook.remove(default)
    for title, rows in sheets.items():
        worksheet = workbook.create_sheet(title=title)
        for row in rows:
            worksheet.append(row)
    workbook.save(path)


def _block(content: str, *, company_name="甲公司") -> BlockRef:
    return BlockRef(
        company_id="c1",
        company_name=company_name,
        file_id="f1",
        file_name="清单.xlsx",
        file_type="xlsx",
        file_version=1,
        page_index=1,
        printed_page_number=None,
        block_id="b1",
        block_index=0,
        content=content,
        normalized=content,
        block_type="paragraph",
    )


# --- Excel -----------------------------------------------------------------


def test_upload_config_lists_xlsx():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        response = client.get("/api/v1/upload-config")
    assert response.status_code == 200
    assert "xlsx" in response.json()["allowed_extensions"]


def test_xlsx_is_allowed_for_upload_and_archive(tmp_path):
    assert "xlsx" in settings.allowed_extensions
    assert _validate_upload("工程量清单.xlsx", 1024) == "xlsx"

    archive_path = tmp_path / "bundle.zip"
    # 压缩包内的文件同样要过文件头魔数校验，这里用带 xl/ 结构的最小合法 XLSX。
    xlsx_buffer = io.BytesIO()
    with zipfile.ZipFile(xlsx_buffer, "w") as xlsx_archive:
        xlsx_archive.writestr("xl/workbook.xml", b"<workbook/>")
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("甲公司/报价明细.xlsx", xlsx_buffer.getvalue())
    result = expand_archive(
        archive_path,
        "zip",
        allowed=settings.allowed_extensions,
        max_file_bytes=1024 * 1024,
        max_total_bytes=10 * 1024 * 1024,
        max_entries=10,
    )
    assert [item.file_name for item in result.documents] == ["甲公司/报价明细.xlsx"]
    for item in result.documents:
        item.temp_path.unlink(missing_ok=True)


def test_xlsx_each_sheet_becomes_page_with_tabbed_rows(tmp_path):
    path = tmp_path / "清单.xlsx"
    _xlsx(
        path,
        {
            "报价明细": [
                ["项目名称", "单位", "数量", "单价", "合价"],
                ["土方开挖", "m3", 100, 12.5, 1250],
                [None, None, None, None, None],
                ["混凝土浇筑", "m3", 200, 380.5, 76100],
            ],
            "汇总": [["投标总报价（元）"], [203250]],
        },
    )

    parsed = parse_document(path, "xlsx")

    assert [page.page_index for page in parsed.pages] == [1, 2]
    assert parsed.pages[0].sheet_name == "报价明细"
    assert parsed.pages[1].sheet_name == "汇总"
    detail = parsed.pages[0].page_text
    assert "项目名称\t单位\t数量\t单价\t合价" in detail
    assert "土方开挖\tm3\t100\t12.5\t1250" in detail
    assert "混凝土浇筑\tm3\t200\t380.5\t76100" in detail
    # 全空行被跳过，不会产出连续的制表符空行
    assert "\t\t" not in detail
    assert "投标总报价（元）" in parsed.pages[1].page_text
    assert parsed.pages[0].blocks


def test_xlsx_rows_feed_line_item_price_comparison(tmp_path):
    path = tmp_path / "清单.xlsx"
    _xlsx(
        path,
        {
            "报价明细": [
                ["项目名称", "单位", "数量", "单价", "合价"],
                ["土方开挖", "m3", 100, 12.5, 1250],
                ["混凝土浇筑", "m3", 200, 380.5, 76100],
                ["钢筋制安", "t", 30, 4200.5, 126015],
            ]
        },
    )
    parsed = parse_document(path, "xlsx")
    items = extract_line_items([_block(parsed.pages[0].page_text)])
    assert set(items) == {"土方开挖", "混凝土浇筑", "钢筋制安"}
    assert items["土方开挖"].unit_price == 12.5
    assert items["混凝土浇筑"].unit_price == 380.5


# --- PDF 表格行 -------------------------------------------------------------


def test_reconstruct_table_rows_sorts_columns_by_x():
    fragments = [
        TextFragment("项目名称", x=50, y=700, font_size=10),
        TextFragment("单位", x=200, y=700, font_size=10),
        TextFragment("单价", x=300, y=700, font_size=10),
        TextFragment("土方开挖", x=50, y=680, font_size=10),
        TextFragment("m3", x=200, y=680, font_size=10),
        TextFragment("12.50", x=300, y=680, font_size=10),
    ]
    rebuilt = _reconstruct_table_rows(fragments)
    assert rebuilt is not None
    assert rebuilt.splitlines() == [
        "项目名称\t单位\t单价",
        "土方开挖\tm3\t12.50",
    ]


def test_reconstruct_table_rows_keeps_plain_text_unchanged():
    # 单列普通正文：即使同一行有多个文字片，也不应插入制表符
    fragments = [
        TextFragment("这是", x=50, y=700, font_size=10),
        TextFragment("一段正文", x=75, y=700, font_size=10),
        TextFragment("第二行", x=50, y=680, font_size=10),
    ]
    assert _reconstruct_table_rows(fragments) is None


class _FakePdfPage:
    """模拟 pypdf：按给定坐标回放文字片，供几何重建集成测试使用。"""

    def __init__(self, rows):
        self.rows = rows
        self.mediabox = types.SimpleNamespace(width=595, height=842)

    def get(self, key, default=None):
        return 0

    def extract_text(self, visitor_text=None):
        if visitor_text:
            for row_index, row in enumerate(self.rows):
                y = 700 - row_index * 20
                for text, x in row:
                    visitor_text(
                        text,
                        (1, 0, 0, 1, 0, 0),
                        (1, 0, 0, 1, x, y),
                        None,
                        10,
                    )
                visitor_text(
                    "\n", (1, 0, 0, 1, 0, 0), (1, 0, 0, 1, 0, y), None, 10
                )
        return "\n".join("".join(text for text, _ in row) for row in self.rows)


def test_pdf_page_text_rebuilds_multi_column_rows():
    page = _FakePdfPage(
        [
            [("项目名称", 50), ("单位", 200), ("单价", 300)],
            [("土方开挖", 50), ("m3", 200), ("12.50", 300)],
        ]
    )
    text, geometry = extract_page_text_and_geometry(page)
    assert text.splitlines() == [
        "项目名称\t单位\t单价",
        "土方开挖\tm3\t12.50",
    ]
    # 行数不变，页眉页脚几何判定仍可继续使用
    assert geometry is not None


def test_pdf_page_without_table_keeps_original_text():
    page = _FakePdfPage([[("普通正文内容", 50)]])
    text, geometry = extract_page_text_and_geometry(page)
    assert text == "普通正文内容"
    assert geometry is not None
