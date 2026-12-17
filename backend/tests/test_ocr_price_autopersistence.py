"""扫描件 OCR 总报价 + 制表符清单行自动持久化与等比例浮动回归。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.analysis.line_items import extract_line_items
from app.analysis.price import extract_quote
from app.analysis.sources import BlockRef
from app.models import (
    AnalysisTask,
    Company,
    ComparisonEvidence,
    ComparisonPair,
    DocumentBlock,
    DocumentPage,
    OriginalFile,
    PriceItem,
    PriceQuote,
    Project,
)
from app.services import analysis_service, ocr, quote_service


def _block(text: str, company_id: str = "c1", block_type: str = "paragraph") -> BlockRef:
    return BlockRef(
        company_id=company_id,
        company_name="甲公司",
        file_id="f1",
        file_name="扫描件.pdf",
        file_type="pdf",
        file_version=1,
        page_index=1,
        printed_page_number=None,
        block_id="b1",
        block_index=0,
        content=text,
        normalized=text,
        block_type=block_type,
        extraction_method="ocr",
    )


ROW_NAMES = [
    "高性能计算服务器集群",
    "分布式全闪存存储阵列",
    "数据平台迁移实施服务",
    "数据库软件授权许可",
    "网络交换设备",
    "系统集成调试服务",
]


def _ocr_table_text(scale: float = 1.0) -> tuple[str, list[list[str]]]:
    quantities = [10, 4, 1, 10, 6, 1]
    base_prices = [85000.0, 120000.0, 450000.0, 28000.0, 15000.0, 230000.0]
    rows = [["序号", "分项名称", "数量", "单价（元）", "合价（元）"]]
    for index, (name, quantity, base_price) in enumerate(
        zip(ROW_NAMES, quantities, base_prices), start=1
    ):
        price = base_price * scale
        total = price * quantity
        rows.append(
            [
                str(index),
                name,
                str(quantity),
                f"{price:.2f}",
                f"{total:.2f}",
            ]
        )

    geometry = []
    for row_index, row in enumerate(rows):
        top = row_index * 40
        for column_index, cell in enumerate(row):
            left = column_index * 200
            geometry.append(
                {
                    "text": cell,
                    "bbox": [left, top, left + 160, top + 24],
                }
            )
    table_text = ocr.reconstruct_ocr_tables(geometry)
    return table_text, rows


def _ocr_document(total_line: str, scale: float = 1.0) -> tuple[str, list[list[str]]]:
    table_text, rows = _ocr_table_text(scale)
    content = "\n".join(
        [
            "贵州星云科技有限公司一投标报价一览表及分项清单",
            "项目名称：贵州银行数据平台升级采购项目",
            table_text,
            total_line,
        ]
    )
    return content, rows


# --------------------------------------------------------------------------- 报价解析


def test_extract_quote_parses_tax_inclusive_ocr_total_and_ignores_table_header():
    content, _ = _ocr_document("投标总报价（含税）：人民币1,780,000.00元整")
    quote = extract_quote("c1", "甲公司", [_block(content)])
    assert quote is not None
    assert quote.amount == 1_780_000.0
    assert quote.raw.startswith("投标总报价")
    assert quote.raw.endswith("元")
    assert quote.needs_confirmation is False
    assert quote.source["file_name"] == "扫描件.pdf"


@pytest.mark.parametrize(
    "total_line,expected,needs_confirmation",
    [
        ("投标总报价(含税): 1,780,000.00元", 1_780_000.0, False),
        ("投标总报价（含税): 1,780,000.00 元", 1_780_000.0, False),
        ("投标总报价（含税，万元）：178", 1_780_000.0, False),
        ("投标总报价（人民币）: ￥1,780,000.00元", 1_780_000.0, False),
    ],
)
def test_extract_quote_supports_ocr_bracket_and_currency_variants(
    total_line, expected, needs_confirmation
):
    content, _ = _ocr_document(total_line)
    quote = extract_quote("c1", "甲公司", [_block(content)])
    assert quote is not None
    assert quote.amount == expected
    assert quote.needs_confirmation is needs_confirmation


def test_extract_quote_does_not_read_table_header_total_column_as_amount():
    content = "\n".join(
        [
            "序号\t分项名称\t数量\t单价（元）\t合价（元）",
            "1\t高性能计算服务器集群\t10\t85000.00\t850000.00",
            "2\t分布式全闪存存储阵列\t4\t120000.00\t480000.00",
        ]
    )
    assert extract_quote("c1", "甲公司", [_block(content)]) is None
    assert (
        extract_quote(
            "c1", "甲公司", [_block("合价（元）\n1\t85000.00\t850000.00")]
        )
        is None
    )


def test_ocr_tab_rows_extract_name_quantity_price_and_line_total():
    content, rows = _ocr_document("投标总报价（含税）：人民币1,780,000.00元整")
    items = extract_line_items([_block(content)])
    assert len(items) == len(rows) - 1
    first = items["高性能计算服务器集群"]
    assert first.quantity == 10
    assert first.unit_price == 85000.0
    assert first.line_total == 850000.0
    second = items["分布式全闪存存储阵列"]
    assert second.quantity == 4
    assert second.unit_price == 120000.0
    assert second.line_total == 480000.0


# --------------------------------------------------------------------------- 端到端


def _setup_ocr_project(db):
    project = Project(project_name="OCR 价格项目")
    db.add(project)
    db.commit()
    companies = [
        Company(project_id=project.id, company_name=name, sort_order=index, status="analyzable")
        for index, name in enumerate(["甲公司", "乙公司"])
    ]
    db.add_all(companies)
    db.commit()

    # 甲：申报总价 2,500,000，分项合计 2,380,000（偏差 5% > 2%）；
    # 乙：全部分项单价按 1.1 倍缩放，申报总价与分项合计一致。
    contents = [
        _ocr_document("投标总报价（含税）：人民币2,500,000.00元整", scale=1.0)[0],
        _ocr_document("投标总报价（含税）：人民币2,608,000.00元整", scale=1.1)[0],
    ]
    files = []
    for company, content in zip(companies, contents):
        file = OriginalFile(
            project_id=project.id,
            company_id=company.id,
            kind="bid",
            file_name=f"{company.company_name}-扫描件.pdf",
            file_type="pdf",
            storage_key="missing/ocr-scan.pdf",
            page_count=1,
            parse_status="success",
        )
        db.add(file)
        db.commit()
        page = DocumentPage(
            original_file_id=file.id,
            page_index=1,
            page_text=content,
            extraction_method="ocr",
            parse_status="success",
        )
        db.add(page)
        db.flush()
        db.add(
            DocumentBlock(
                document_page_id=page.id,
                block_index=0,
                block_type="paragraph",
                content=content,
                normalized_content=content,
                start_offset=0,
                end_offset=len(content),
            )
        )
        db.commit()
        files.append(file)

    task = AnalysisTask(
        project_id=project.id,
        task_no=1,
        status="queued",
        analysis_config={
            "dimensions": ["price"],
            "thresholds": {},
            "price_snapshot": {"entries": {}},
        },
        company_snapshot={
            "companies": [
                {
                    "company_id": company.id,
                    "company_name": company.company_name,
                    "file_ids": [file.id],
                    "files": [
                        {
                            "id": file.id,
                            "name": file.file_name,
                            "version": file.version,
                            "doc_metadata": {},
                        }
                    ],
                }
                for company, file in zip(companies, files)
            ]
        },
        algorithm_version="test",
        progress={},
    )
    db.add(task)
    db.flush()
    pair = ComparisonPair(
        analysis_task_id=task.id,
        company_a_id=companies[0].id,
        company_b_id=companies[1].id,
        status="pending",
    )
    db.add(pair)
    db.commit()
    return project, companies, task, pair


def test_ocr_quote_and_tab_rows_persist_auto_and_trigger_proportional(db):
    project, companies, task, _pair = _setup_ocr_project(db)

    analysis_service.run_task(db, task.id)
    db.refresh(task)

    assert task.status == "completed"
    quotes = list(
        db.scalars(
            select(PriceQuote).where(
                PriceQuote.project_id == project.id,
                PriceQuote.is_active.is_(True),
            )
        )
    )
    by_company = {row.company_id: row for row in quotes}
    assert len(quotes) == 2
    assert by_company[companies[0].id].source_kind == "auto"
    assert float(by_company[companies[0].id].amount) == 2_500_000.0
    assert float(by_company[companies[1].id].amount) == 2_608_000.0
    assert by_company[companies[0].id].source_ref.get("file_name") == "甲公司-扫描件.pdf"
    assert by_company[companies[0].id].raw_text.startswith("投标总报价")
    assert "人民币2,500,000.00元" in by_company[companies[0].id].raw_text

    active_items = list(
        db.scalars(
            select(PriceItem).where(
                PriceItem.project_id == project.id,
                PriceItem.is_active.is_(True),
            )
        )
    )
    assert len(active_items) == len(ROW_NAMES) * 2
    assert {row.source_kind for row in active_items} == {"auto"}
    first_item = next(
        row
        for row in active_items
        if row.company_id == companies[0].id and row.item_name == ROW_NAMES[0]
    )
    assert float(first_item.unit_price) == 85000.0
    assert float(first_item.quantity) == 10.0
    assert first_item.source_ref["line_total"] == 850000.0
    assert first_item.source_ref.get("file_name") == "甲公司-扫描件.pdf"

    proportional = db.scalars(
        select(ComparisonEvidence).where(
            ComparisonEvidence.analysis_task_id == task.id,
            ComparisonEvidence.evidence_subtype == "line_item_proportional",
        )
    ).all()
    assert len(proportional) == 1
    assert proportional[0].evidence_data["matched_count"] == len(ROW_NAMES)
    assert proportional[0].evidence_data["ratio_median"] == pytest.approx(1.1)

    mismatch = db.scalars(
        select(ComparisonEvidence).where(
            ComparisonEvidence.analysis_task_id == task.id,
            ComparisonEvidence.evidence_subtype == "total_sum_mismatch",
        )
    ).all()
    assert len(mismatch) == 1
    assert mismatch[0].evidence_data["quality_only"] is True
    assert mismatch[0].evidence_data["metrics"]["declared_total"] == 2_500_000.0
    assert mismatch[0].evidence_data["metrics"]["item_sum"] == 2_380_000.0

    # 自动结果在清单页只以「检测值」展示，不冒充人工确认报价
    listed = {row["company_id"]: row for row in quote_service.list_quotes(db, project)}
    assert listed[companies[0].id]["quote"] is None
    assert listed[companies[0].id]["effective_source"] == "auto"
    assert listed[companies[0].id]["detected"]["amount"] == 2_500_000.0


def test_auto_price_rows_precedence_idempotency_and_versioning(db):
    project = Project(project_name="自动价格优先级项目")
    db.add(project)
    db.commit()
    company = Company(project_id=project.id, company_name="甲公司")
    db.add(company)
    db.commit()

    first = quote_service.save_auto_quote(
        db,
        project,
        company,
        1_780_000.0,
        source_ref={"file_name": "标书.pdf"},
        raw_text="投标总报价（含税）：人民币1,780,000.00元整",
    )
    assert first is not None
    assert first.version_no == 1
    assert first.source_kind == "auto"
    again = quote_service.save_auto_quote(
        db,
        project,
        company,
        1_780_000.0,
        source_ref={"file_name": "标书.pdf"},
        raw_text="投标总报价（含税）：人民币1,780,000.00元整",
    )
    assert again is not None and again.id == first.id
    assert db.query(PriceQuote).filter(PriceQuote.company_id == company.id).count() == 1

    item_rows = [
        {
            "key": name,
            "name": name,
            "unit_price": 100.0 + index,
            "quantity": 1.0,
            "line_total": 100.0 + index,
            "source_ref": {"file_name": "标书.pdf", "block_id": "b1"},
        }
        for index, name in enumerate(ROW_NAMES)
    ]
    created = quote_service.save_auto_price_items(
        db, project, company, item_rows, commit=False
    )
    assert len(created) == len(ROW_NAMES)
    assert all(row.source_kind == "auto" and row.version_no == 1 for row in created)
    repeated = quote_service.save_auto_price_items(
        db, project, company, item_rows, commit=False
    )
    assert len(repeated) == len(ROW_NAMES)
    assert db.query(PriceItem).filter(PriceItem.company_id == company.id).count() == len(
        ROW_NAMES
    )

    # 人工补录/导入优先级高于自动识别，人工写入后自动流程不得覆盖
    manual = quote_service.set_quote(db, project, company, 1_900_000.0)
    assert manual.version_no == 2
    assert manual.source_kind == "manual"
    assert quote_service.save_auto_quote(db, project, company, 1_800_000.0) is None
    active_quote = db.query(PriceQuote).filter(
        PriceQuote.company_id == company.id, PriceQuote.is_active.is_(True)
    ).one()
    assert active_quote.id == manual.id

    imported = quote_service.set_price_items(
        db,
        project,
        company,
        [{"name": ROW_NAMES[0], "unit_price": 999.0, "quantity": 1.0}],
        source_kind="import",
    )
    assert imported[0].version_no == 2
    assert quote_service.save_auto_price_items(db, project, company, item_rows) == []
    active_items = db.query(PriceItem).filter(
        PriceItem.company_id == company.id, PriceItem.is_active.is_(True)
    ).all()
    assert len(active_items) == 1
    assert active_items[0].source_kind == "import"
    listed = quote_service.list_price_items(db, project)[company.id]
    assert [row["name"] for row in listed] == [ROW_NAMES[0]]
    assert listed[0]["unit_price"] == 999.0
