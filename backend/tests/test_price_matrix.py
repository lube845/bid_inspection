"""价格比对矩阵（`?tab=price-matrix`）的回归测试。"""

from __future__ import annotations

import pytest

from app.analysis.line_items import _parse_row, extract_line_items
from app.analysis.sources import BlockRef
from app.models import (
    AnalysisTask,
    Company,
    DocumentBlock,
    DocumentPage,
    OriginalFile,
    Project,
)
from app.services.price_matrix_service import build_price_matrix
from app.utils.text import normalize_item_name


TABLE_A = (
    "序号\t项目名称\t单位\t数量\t单价\t合价\n"
    "1\t土方开挖\tm3\t100\t12.50\t1250\n"
    "2\t混凝土浇筑\tm3\t200\t380.00\t76000\n"
    "3\t钢筋制安\tt\t30\t4200\t126000"
)
TABLE_B = (
    "序号\t项目名称\t单位\t数量\t单价\t合价\n"
    "1\t土方开挖\tm3\t120\t12.50\t1500\n"
    "2\t混凝土浇筑\tm3\t200\t380.00\t76000\n"
    "3\t钢筋制安\tt\t30\t4200\t126000"
)
TABLE_C = (
    "序号\t项目名称\t单位\t数量\t单价\t合价\n"
    "1\t土方开挖\tm3\t90\t13.20\t1188\n"
    "2\t混凝土浇筑\tm3\t180\t385.00\t69300\n"
    "3\t钢筋制安\tt\t28\t5100\t142800"
)


def _block(text: str) -> BlockRef:
    return BlockRef(
        company_id="c1",
        company_name="甲公司",
        file_id="f1",
        file_name="标书.pdf",
        file_type="pdf",
        file_version=1,
        page_index=1,
        printed_page_number=None,
        block_id="b1",
        block_index=0,
        content=text,
        normalized=text,
        block_type="paragraph",
    )


# ---------------------------------------------------------------- 行解析


@pytest.mark.parametrize(
    "line,expected",
    [
        ("1\t土方开挖\tm3\t100\t12.50\t1250", 12.5),
        # 整数单价（工程量清单常见）：没有小数时回退到整数
        ("3\t钢筋制安\tt\t30\t4200\t126000", 4200.0),
        # 有小数时，序号/数量等整数不被当单价
        ("1\t土方开挖\tm3\t100\t12.50", 12.5),
        ("2\t混凝土浇筑\tm3\t200\t380.00", 380.0),
    ],
)
def test_price_column_picks_unit_price(line, expected):
    item = _parse_row(line, "c1", "甲", _block(""))
    assert item is not None
    assert item.unit_price == expected


def test_extract_line_items_keeps_integer_prices():
    items = extract_line_items([_block(TABLE_A)])
    assert items["钢筋制安"].unit_price == 4200.0
    assert set(items) == {"土方开挖", "混凝土浇筑", "钢筋制安"}


# ---------------------------------------------------------------- 矩阵


def _project_with_tables(db, tables: list[str]) -> Project:
    project = Project(project_name="价格矩阵项目")
    db.add(project)
    db.commit()
    companies = [
        Company(project_id=project.id, company_name=name, sort_order=index)
        for index, name in enumerate(["甲公司", "乙公司", "丙公司"])
    ]
    db.add_all(companies)
    db.commit()

    files = []
    for company, text in zip(companies, tables):
        file = OriginalFile(
            project_id=project.id,
            company_id=company.id,
            kind="bid",
            file_name=f"{company.company_name}.txt",
            file_type="txt",
            storage_key="k",
            page_count=1,
            parse_status="success",
        )
        db.add(file)
        db.commit()
        page = DocumentPage(original_file_id=file.id, page_index=1, page_text=text)
        db.add(page)
        db.flush()
        db.add(
            DocumentBlock(
                document_page_id=page.id,
                block_index=0,
                block_type="paragraph",
                content=text,
                normalized_content=text,
            )
        )
        db.commit()
        files.append(file)

    task = AnalysisTask(
        project_id=project.id,
        task_no=1,
        status="completed",
        analysis_config={"dimensions": ["price"], "thresholds": {}, "price_snapshot": {"entries": {}}},
        company_snapshot={
            "companies": [
                {
                    "company_id": company.id,
                    "company_name": company.company_name,
                    "file_ids": [file.id],
                }
                for company, file in zip(companies, files)
            ]
        },
        algorithm_version="test",
        progress={},
    )
    db.add(task)
    db.commit()
    return project


def test_price_matrix_marks_identical_prices(db):
    project = _project_with_tables(db, [TABLE_A, TABLE_B, TABLE_C])
    data = build_price_matrix(db, project)

    assert data["summary"]["row_count"] == 3
    assert data["summary"]["cell_count"] == 9
    rows = {row["name"]: row for row in data["rows"]}

    # 甲、乙单价一致，丙不同：一致的单元格标 identical，丙标为同行价
    soil = rows["土方开挖"]
    statuses = {cell["company_id"]: cell["status"] for cell in soil["cells"]}
    assert sorted(statuses.values()) == ["identical", "identical", "peer"]

    # 悬浮提示所需的同行价与来源都在
    identical_cell = next(cell for cell in soil["cells"] if cell["status"] == "identical")
    assert 12.5 in identical_cell["peers"]
    assert identical_cell["source"]["file_name"] == "甲公司.txt"


def test_price_matrix_flags_outlier_when_peers_agree(db):
    """两家一致、第三家明显偏离：偏离的那家标 outlier。"""
    outlier_table = TABLE_C.replace("13.20", "99.90")
    project = _project_with_tables(db, [TABLE_A, TABLE_B, outlier_table])
    data = build_price_matrix(db, project)
    soil = next(row for row in data["rows"] if row["name"] == "土方开挖")
    by_company = {cell["company_id"]: cell["status"] for cell in soil["cells"]}
    assert "outlier" in by_company.values()
    assert list(by_company.values()).count("identical") == 2


def test_price_matrix_handles_two_companies_without_false_outliers(db):
    """两家企业价格不同只是常态，不能都标成偏离。"""
    project = _project_with_tables(db, [TABLE_A, TABLE_C])
    data = build_price_matrix(db, project)
    statuses = {
        cell["status"]
        for row in data["rows"]
        for cell in row["cells"]
        if cell["amount"] is not None
    }
    assert "outlier" not in statuses


def test_price_matrix_without_task_returns_hint(db):
    project = Project(project_name="空项目")
    db.add(project)
    db.commit()
    data = build_price_matrix(db, project)
    assert data["rows"] == []
    assert data["task"] is None
    assert "价格 Excel" in data["reason"]


# ---------------------------------------------------------------- 模糊归一


@pytest.mark.parametrize(
    "raw",
    [
        "1. 土方开挖",
        "1、土方开挖",
        "（一）土方开挖",
        "(1) 土方开挖",
        "A1. 土方开挖",
        "１．土方开挖",
        "土方　开挖",
    ],
)
def test_normalize_item_name_ignores_layout_noise(raw):
    """序号前缀、空白、全半角都只是排版差异，不能拆散同一个清单项。"""
    assert normalize_item_name(raw) == "土方开挖"


def test_normalize_item_name_does_not_treat_decimal_as_sequence():
    """``1.5匹空调`` 的点是小数，序号剥离不能连数字一起吃掉。

    通用规范化本来就会忽略标点，因此小数点最终仍会被去掉；这里要保证的是
    序号规则没有把 ``1`` 当成 ``1.`` 前缀剥掉（正确结果是 ``15匹空调``，
    而不是 ``5匹空调``）。
    """
    assert normalize_item_name("1.5匹空调") == "15匹空调"


TABLE_PREFIXED_B = (
    "序号\t项目名称\t单位\t数量\t单价\t合价\n"
    "１．\t（一）土方开挖\tm3\t120\t12.50\t1500\n"
    "2、\t(二) 混凝土浇筑\tm3\t200\t380.00\t76000\n"
    "A3.\t钢筋 制安\tt\t30\t4200\t126000"
)


def test_price_matrix_aligns_names_across_layout_variants(db):
    """不同企业的序号写法、全半角与空白差异不应产生三条互不相干的行。"""
    project = _project_with_tables(db, [TABLE_A, TABLE_PREFIXED_B, TABLE_C])
    data = build_price_matrix(db, project)

    assert data["summary"]["row_count"] == 3
    assert data["summary"]["cell_count"] == 9
    rows = {row["key"]: row for row in data["rows"]}
    assert set(rows) == {"土方开挖", "混凝土浇筑", "钢筋制安"}
    # 甲、乙的单价一致，归一后能正确对齐并标为 identical
    soil = rows["土方开挖"]
    assert sum(1 for cell in soil["cells"] if cell["status"] == "identical") == 2


def test_price_matrix_cell_source_contains_file_id(db):
    """正文识别的单元格必须带 file_id，供前端直接打开原件。"""
    project = _project_with_tables(db, [TABLE_A])
    file = db.query(OriginalFile).filter(OriginalFile.project_id == project.id).first()
    data = build_price_matrix(db, project)
    soil = next(row for row in data["rows"] if row["name"] == "土方开挖")
    source = soil["cells"][0]["source"]
    assert source["file_id"] == file.id
    assert source["page_index"] == 1


def test_imported_price_item_source_keeps_file_id(db):
    """价格 Excel 导入的单元格同样补齐 file_id / page_index。"""
    from app.models import PriceItem

    project = _project_with_tables(db, [TABLE_A])
    company = db.query(Company).filter(Company.project_id == project.id).order_by(
        Company.sort_order
    ).first()
    db.add(
        PriceItem(
            project_id=project.id,
            company_id=company.id,
            item_key="土方开挖",
            item_name="土方开挖",
            unit_price=88.8,
            source_kind="import",
            source_ref={
                "file_id": "price-file-1",
                "filename": "甲公司价格.xlsx",
                "page_index": 2,
            },
            version_no=1,
            is_active=True,
        )
    )
    db.commit()

    data = build_price_matrix(db, project)
    soil = next(row for row in data["rows"] if row["name"] == "土方开挖")
    target = next(cell for cell in soil["cells"] if cell["company_id"] == company.id)
    assert target["source"]["file_id"] == "price-file-1"
    assert target["source"]["file_name"] == "甲公司价格.xlsx"
    assert target["source"]["page_index"] == 2


def test_imported_price_items_take_priority_over_text(db):
    """上传价格 Excel 后，矩阵以 Excel 为准，而不是正文识别。"""
    from app.models import PriceItem

    project = _project_with_tables(db, [TABLE_A, TABLE_B, TABLE_C])
    company = db.query(Company).filter(Company.project_id == project.id).order_by(
        Company.sort_order
    ).first()
    # 甲公司的「土方开挖」在正文里是 12.50，Excel 里改成 88.80
    db.add(
        PriceItem(
            project_id=project.id,
            company_id=company.id,
            item_key="土方开挖",
            item_name="土方开挖",
            unit_price=88.8,
            source_kind="import",
            source_ref={"filename": "甲公司价格.xlsx"},
            version_no=1,
            is_active=True,
        )
    )
    db.commit()

    data = build_price_matrix(db, project)
    soil = next(row for row in data["rows"] if row["name"] == "土方开挖")
    target = next(cell for cell in soil["cells"] if cell["company_id"] == company.id)
    assert target["amount"] == 88.8
    assert target["source"]["source_kind"] == "import"


# ---------------------------------------------------------------- 控制价 / 汇总 / 尾数分布


def _set_snapshot_amounts(db, project, amounts, thresholds=None):
    """给测试项目的最新分析任务写入总价快照（key 为企业名称）。"""
    from decimal import Decimal

    from sqlalchemy import select

    task = db.scalars(
        select(AnalysisTask)
        .where(AnalysisTask.project_id == project.id)
        .order_by(AnalysisTask.task_no.desc())
    ).first()
    company_ids = {
        company.company_name: company.id
        for company in db.scalars(select(Company).where(Company.project_id == project.id))
    }
    config = dict(task.analysis_config or {})
    config["price_snapshot"] = {
        "entries": {
            company_ids[name]: {
                "amount": amount,
                "source_kind": "auto",
                "needs_confirmation": False,
            }
            for name, amount in amounts.items()
        }
    }
    if thresholds is not None:
        config["thresholds"] = thresholds
    task.analysis_config = config
    if project.control_price is None:
        project.control_price = Decimal("605000.00")
    db.commit()
    return task


def test_price_matrix_summary_control_price_and_close_band(db):
    from statistics import pstdev

    project = _project_with_tables(db, [TABLE_A, TABLE_B, TABLE_C])
    _set_snapshot_amounts(
        db,
        project,
        {"甲公司": 600000.0, "乙公司": 600000.0, "丙公司": 610000.0},
    )

    data = build_price_matrix(db, project)
    assert data["control_price"] == 605000.0
    summary = data["summary"]
    assert summary["total_companies"] == 3
    assert summary["quoted_count"] == 3
    assert summary["min_amount"] == 600000.0
    assert summary["max_amount"] == 610000.0
    expected_mean = (600000.0 + 600000.0 + 610000.0) / 3
    assert summary["mean_amount"] == pytest.approx(expected_mean)
    assert summary["median_amount"] == 600000.0
    expected_cv = round(pstdev([600000.0, 600000.0, 610000.0]) / expected_mean, 6)
    assert summary["cv"] == pytest.approx(expected_cv)
    assert summary["close_band_low"] == pytest.approx(expected_mean * 0.99)
    assert summary["close_band_high"] == pytest.approx(expected_mean * 1.01)
    assert summary["over_control_count"] == 1
    assert summary["total_items"] == 3
    assert summary["identical_item_count"] >= 1
    # 旧字段保持兼容
    assert summary["row_count"] == 3

    assert data["totals"] == data["companies"]
    by_name = {item["name"]: item for item in data["companies"]}
    over = by_name["丙公司"]
    assert over["over_control"] is True
    assert over["vs_control_diff"] == 5000.0
    assert over["vs_control_rate"] == pytest.approx(round(5000.0 / 605000.0, 6))
    assert over["in_close_band"] is False

    under = by_name["甲公司"]
    assert under["over_control"] is False
    assert under["vs_control_diff"] == -5000.0
    assert under["vs_control_rate"] == pytest.approx(round(-5000.0 / 605000.0, 6))
    assert under["in_close_band"] is True


def test_price_matrix_tail_distribution_uses_active_rules_and_common_exclusion(db):
    from app.services.price_matrix_service import _build_tail_distribution

    project = _project_with_tables(db, [TABLE_A, TABLE_B, TABLE_C])
    extra = Company(project_id=project.id, company_name="丁公司", sort_order=3)
    db.add(extra)
    db.commit()
    _set_snapshot_amounts(
        db,
        project,
        {
            "甲公司": 600123.0,
            "乙公司": 601123.0,
            "丙公司": 602500.0,
            "丁公司": 603888.0,
        },
        thresholds={"tail_concentration_min_count": 2},
    )

    data = build_price_matrix(db, project)
    tails3 = {item["tail"]: item for item in data["tail_distribution"]["tail3"]}
    assert list(data["tail_distribution"]["tail3"])[0]["tail"] == "123"
    assert tails3["123"]["count"] == 2
    assert tails3["123"]["ratio"] == pytest.approx(0.5)
    assert set(tails3["123"]["companies"]) == {"甲公司", "乙公司"}
    assert tails3["123"]["is_concentrated"] is True
    assert tails3["500"]["is_common"] is True
    assert tails3["888"]["is_special"] is True

    tails2 = {item["tail"]: item for item in data["tail_distribution"]["tail2"]}
    assert tails2["23"]["count"] == 2
    assert tails2["23"]["is_concentrated"] is True
    assert tails2["00"]["is_common"] is True
    assert tails2["88"]["is_special"] is True

    # 常见取整尾数即使达到集中家数，也不能被标记为集中
    synthetic = _build_tail_distribution(
        [
            {"name": "甲", "total_amount": 600500.0},
            {"name": "乙", "total_amount": 601500.0},
            {"name": "丙", "total_amount": 602123.0},
            {"name": "丁", "total_amount": 603123.0},
        ],
        {
            "special_tail": ["888", "999", "998"],
            "common_tail_values": ["000", "500"],
            "tail_concentration_min_count": 2,
        },
    )
    flags = {item["tail"]: item for item in synthetic["tail3"]}
    assert flags["500"]["is_common"] is True
    assert flags["500"]["is_concentrated"] is False
    assert flags["123"]["is_concentrated"] is True
