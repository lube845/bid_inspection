"""Batch 1 后端能力：价格规则参数、项目模板库、清单比例浮动、总价汇总校验、OCR 表格重建。"""

from __future__ import annotations

import io
import math

import pytest
from openpyxl import Workbook
from sqlalchemy import select

from app.analysis.line_items import (
    build_proportional_evidence,
    compare_proportional,
    price_rows_to_line_items,
)
from app.analysis.price import QUALITY_RULES, Quote, analyze_total_sum_mismatch
from app.models import (
    AnalysisTask,
    Company,
    ComparisonEvidence,
    ComparisonPair,
    PriceItem,
    Project,
    TemplateFragment,
    User,
)
from app.schemas.analysis import StartAnalysisRequest  # noqa: F401  (保持依赖顺序)
from app.services import (
    analysis_service,
    company_price_service,
    ocr,
    quote_service,
    rule_service,
)
from app.services.company_price_service import parse_company_price_file
from app.services.quote_service import QuoteError

# --------------------------------------------------------------------------- 工具


def _xlsx(rows: list[list]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _login(client, username="admin", password="admin123"):
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# --------------------------------------------------------------------------- 任务 1


def test_price_dimension_registers_new_thresholds():
    params = rule_service.default_params("price")
    assert params["price_line_item_identical_tolerance"] == 0.0001
    assert params["price_matrix_outlier_ratio"] == 0.3
    assert params["price_proportional_min_shared"] == 5
    assert params["price_proportional_min_ratio_diff"] == 0.005
    assert params["price_proportional_tolerance"] == 0.01
    assert params["price_proportional_min_count"] == 4
    assert params["price_proportional_min_ratio"] == 0.6
    assert params["price_total_sum_tolerance"] == 0.02

    snapshot = rule_service.resolve_thresholds({})
    for key, value in params.items():
        if key in {"special_tail", "common_tail_values"}:
            continue
        assert snapshot[key] == value


@pytest.mark.parametrize(
    "params",
    [
        {"price_line_item_identical_tolerance": -0.1},
        {"price_matrix_outlier_ratio": 1.2},
        {"price_proportional_min_shared": 0},
        {"price_proportional_min_count": 0},
        {"price_proportional_min_ratio": 1.5},
        {"price_proportional_tolerance": -0.01},
        {"price_total_sum_tolerance": 2},
    ],
)
def test_price_rule_validation_rejects_out_of_range(db, params):
    with pytest.raises(rule_service.RuleError):
        rule_service.create_version(db, "price", params, "非法阈值")


def test_price_rule_validation_accepts_boundaries(db):
    record = rule_service.create_version(
        db,
        "price",
        {
            "price_line_item_identical_tolerance": 0,
            "price_matrix_outlier_ratio": 1,
            "price_proportional_min_shared": 1,
            "price_proportional_min_count": 1,
            "price_proportional_min_ratio": 1,
            "price_proportional_tolerance": 0,
            "price_total_sum_tolerance": 0,
        },
        "边界值",
        activate=True,
    )
    assert record.params["price_matrix_outlier_ratio"] == 1
    thresholds = rule_service.resolve_thresholds(
        {"price": {"params": {"price_proportional_min_shared": 1}}}
    )
    assert thresholds["price_proportional_min_shared"] == 1


# --------------------------------------------------------------------------- 任务 2


def _fragment(db, project_id, text, *, scope="project", revoked=False):
    fragment = TemplateFragment(
        scope=scope,
        project_id=project_id,
        normalized_text=text,
        content_hash=f"hash-{text}",
        shingle_size=3,
        shingle_hashes=[1, 2, 3],
        char_count=len(text),
        source_evidence_id="evidence-1",
    )
    if revoked:
        from app.models.base import utcnow

        fragment.revoked_at = utcnow()
        fragment.revoke_reason = "历史原因"
    db.add(fragment)
    db.commit()
    return fragment


def test_project_templates_are_isolated_and_revocable(db):
    from fastapi.testclient import TestClient

    from app.main import app

    p1 = Project(project_name="项目一")
    p2 = Project(project_name="项目二")
    db.add_all([p1, p2])
    db.commit()
    f1 = _fragment(db, p1.id, "项目一的行业范本片段")
    f2 = _fragment(db, p2.id, "项目二的行业范本片段")
    revoked = _fragment(db, p1.id, "项目一已撤销片段", revoked=True)
    global_fragment = _fragment(db, None, "全局片段", scope="global")

    with TestClient(app) as client:
        headers = _login(client)

        listing = client.get(f"/api/v1/projects/{p1.id}/templates", headers=headers)
        assert listing.status_code == 200, listing.text
        ids = {item["id"] for item in listing.json()["items"]}
        assert ids == {f1.id}
        # 其他项目、全局片段与已撤销片段都不出现
        assert f2.id not in ids
        assert global_fragment.id not in ids
        assert revoked.id not in ids

        with_revoked = client.get(
            f"/api/v1/projects/{p1.id}/templates?include_revoked=true", headers=headers
        )
        assert {item["id"] for item in with_revoked.json()["items"]} == {f1.id, revoked.id}

        revoked_response = client.post(
            f"/api/v1/projects/{p1.id}/templates/{f1.id}/revoke",
            json={"reason": "行业通用条款"},
            headers=headers,
        )
        assert revoked_response.status_code == 200, revoked_response.text
        assert revoked_response.json()["revoke_reason"] == "行业通用条款"
        db.expire_all()
        assert db.get(TemplateFragment, f1.id).revoked_at is not None

        # 跨项目撤销与全局片段一律按不存在处理
        assert (
            client.post(
                f"/api/v1/projects/{p1.id}/templates/{f2.id}/revoke", headers=headers
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/projects/{p1.id}/templates/{global_fragment.id}/revoke",
                headers=headers,
            ).status_code
            == 404
        )


def test_project_template_revoke_requires_review_permission(db):
    from fastapi.testclient import TestClient

    from app.core.security import hash_password
    from app.main import app

    project = Project(project_name="只读项目")
    db.add(project)
    db.commit()
    fragment = _fragment(db, project.id, "只读项目片段")
    db.add(
        User(
            username="outsider",
            employee_no="O001",
            password_hash=hash_password("secret"),
            display_name="外部用户",
            role="user",
        )
    )
    db.commit()

    with TestClient(app) as client:
        headers = _login(client, "O001", "secret")
        # 无权查看项目时按不可见处理
        assert (
            client.get(
                f"/api/v1/projects/{project.id}/templates", headers=headers
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/projects/{project.id}/templates/{fragment.id}/revoke",
                headers=headers,
            ).status_code
            == 404
        )


# --------------------------------------------------------------------------- 任务 3


BASE_PRICES = {"土方开挖": 100.0, "混凝土": 200.0, "钢筋": 300.0, "模板": 400.0, "砌体": 500.0, "防水": 600.0}


def _price_rows(prefix: str, prices: dict[str, float]) -> list[dict]:
    return [
        {
            "id": f"{prefix}-{name}",
            "name": name,
            "key": name,
            "unit_price": price,
            "quantity": 1.0,
            "source_ref": {"file_id": f"file-{prefix}", "filename": f"{prefix}价格.xlsx"},
        }
        for name, price in prices.items()
    ]


def test_proportional_prices_produce_high_evidence():
    scaled = {name: price * 1.1 for name, price in BASE_PRICES.items()}
    report = compare_proportional(
        price_rows_to_line_items("a", "甲公司", _price_rows("a", BASE_PRICES)),
        price_rows_to_line_items("b", "乙公司", _price_rows("b", scaled)),
        tolerance=0.01,
    )
    assert report.shared_count == 6
    assert report.ratio_median == pytest.approx(1.1)
    assert report.matched_count == 6
    assert report.matched_ratio == 1.0

    draft = build_proportional_evidence(
        report,
        min_shared=5,
        min_ratio_diff=0.005,
        min_count=4,
        min_ratio=0.6,
    )
    assert draft is not None
    assert draft.subtype == "line_item_proportional"
    assert draft.severity == "high"
    data = draft.evidence_data
    assert data["ratio_median"] == pytest.approx(1.1)
    assert data["matched_count"] == 6
    assert data["shared_count"] == 6
    assert data["matched_ratio"] == 1.0
    assert data["tolerance"] == 0.01
    assert data["items"][0]["source_a"]["file_id"] == "file-a"
    assert data["items"][0]["source_b"]["file_name"] == "b价格.xlsx"


def test_proportional_evidence_requires_systematic_scaling():
    # 一半 1.1、一半 0.9：中位数回到 1.0，不属于整体系数浮动
    mixed = {
        name: (price * 1.1 if index % 2 == 0 else price * 0.9)
        for index, (name, price) in enumerate(BASE_PRICES.items())
    }
    report = compare_proportional(
        price_rows_to_line_items("a", "甲公司", _price_rows("a", BASE_PRICES)),
        price_rows_to_line_items("b", "乙公司", _price_rows("b", mixed)),
        tolerance=0.01,
    )
    assert build_proportional_evidence(
        report,
        min_shared=5,
        min_ratio_diff=0.005,
        min_count=4,
        min_ratio=0.6,
    ) is None

    # 共同分项不足 5 条：小样本不触发
    small = dict(list(BASE_PRICES.items())[:4])
    small_scaled = {name: price * 1.1 for name, price in small.items()}
    report = compare_proportional(
        price_rows_to_line_items("a", "甲公司", _price_rows("a", small)),
        price_rows_to_line_items("b", "乙公司", _price_rows("b", small_scaled)),
        tolerance=0.01,
    )
    assert build_proportional_evidence(
        report,
        min_shared=5,
        min_ratio_diff=0.005,
        min_count=4,
        min_ratio=0.6,
    ) is None


def _stage_project(db, names=("甲公司", "乙公司")):
    project = Project(project_name="价格阶段项目")
    db.add(project)
    db.commit()
    companies = [
        Company(
            project_id=project.id,
            company_name=name,
            status="analyzable",
            sort_order=index,
        )
        for index, name in enumerate(names)
    ]
    db.add_all(companies)
    db.commit()
    task = AnalysisTask(
        project_id=project.id,
        task_no=1,
        status="running",
        analysis_config={
            "dimensions": ["price"],
            "thresholds": {},
            "price_snapshot": {"entries": {}},
        },
        company_snapshot={"companies": []},
        algorithm_version="test",
        progress={},
    )
    db.add(task)
    db.commit()
    pair = ComparisonPair(
        analysis_task_id=task.id,
        company_a_id=companies[0].id,
        company_b_id=companies[1].id,
        status="pending",
    )
    db.add(pair)
    db.commit()
    return project, companies, task, pair


def test_line_item_stage_uses_imported_excel_and_raises_pair_price_risk(db):
    project, companies, task, pair = _stage_project(db)
    scaled = {name: price * 1.1 for name, price in BASE_PRICES.items()}
    quote_service.set_price_items(
        db, project, companies[0], _price_rows("a", BASE_PRICES), source_kind="import"
    )
    quote_service.set_price_items(
        db, project, companies[1], _price_rows("b", scaled), source_kind="import"
    )

    analysis_service._run_line_item_stage(
        db,
        task,
        pair,
        {"company_name": companies[0].company_name},
        {"company_name": companies[1].company_name},
        {},
        {},
    )
    db.commit()

    evidences = list(
        db.scalars(
            select(ComparisonEvidence).where(
                ComparisonEvidence.analysis_task_id == task.id,
                ComparisonEvidence.evidence_subtype == "line_item_proportional",
            )
        )
    )
    assert len(evidences) == 1
    assert evidences[0].severity == "high"
    assert evidences[0].evidence_data["matched_count"] == 6

    analysis_service._apply_price_risk_to_pairs(db, task)
    db.commit()
    db.refresh(pair)
    assert pair.price_risk == "high"


# --------------------------------------------------------------------------- 任务 4


TABLE = [
    ["项目名称", "单位", "数量", "单价", "合价"],
    ["土方开挖", "m3", 100, 12.5, 1250],
    ["混凝土浇筑", "m3", 200, 380, 76000],
    ["钢筋制安", "t", 30, 4200, 126000],
    ["合计", "", "", "", 203250],
]


def test_import_preview_accepts_consistent_total():
    result = parse_company_price_file("price.xlsx", _xlsx(TABLE))
    assert result["total_amount"] == 203250
    assert result["items"][0]["line_total"] == 1250
    assert not any("分项汇总" in item["message"] for item in result["warnings"])


def test_import_preview_warns_when_declared_total_mismatches_item_sum():
    rows = [list(row) for row in TABLE]
    rows[-1][-1] = 999999
    result = parse_company_price_file("price.xlsx", _xlsx(rows))
    warning = next(item for item in result["warnings"] if "分项汇总" in item["message"])
    assert "申报总报价 999,999.00 元" in warning["message"]
    assert "分项汇总 203,250.00 元" in warning["message"]
    assert "偏差" in warning["message"]


def test_import_preview_magnitude_mismatch_is_flagged():
    rows = [
        ["项目名称", "数量", "单价", "合价"],
        ["土方开挖", 100, 12.5, 1250],
        ["混凝土浇筑", 200, 380, 76000],
        ["合计", "", "", 10000000],
    ]
    result = parse_company_price_file("price.xlsx", _xlsx(rows))
    warning = next(item for item in result["warnings"] if "分项汇总" in item["message"])
    assert "量级" in warning["message"]


def test_total_sum_mismatch_is_a_single_company_quality_rule():
    quote = Quote(
        company_id="c1",
        company_name="甲公司",
        amount=1000.0,
        raw="1000",
        upper=None,
        block=None,
        start=0,
        end=0,
    )
    covered = {"c1": {"item_sum": 800.0, "covered": True, "item_count": 2, "covered_count": 2}}
    findings = analyze_total_sum_mismatch([quote], covered, thresholds={})
    assert len(findings) == 1
    assert findings[0].rule == "total_sum_mismatch"
    assert findings[0].severity == "low"
    assert findings[0].metrics["difference"] == 200.0
    assert "total_sum_mismatch" in QUALITY_RULES

    # 偏差在容差内、覆盖不完整都不报
    within = {"c1": {"item_sum": 990.0, "covered": True, "item_count": 2, "covered_count": 2}}
    assert analyze_total_sum_mismatch([quote], within, thresholds={}) == []
    partial = {"c1": {"item_sum": 100.0, "covered": False, "item_count": 4, "covered_count": 1}}
    assert analyze_total_sum_mismatch([quote], partial, thresholds={}) == []


def test_total_sum_quality_evidence_does_not_raise_combo_price_risk(db):
    project, companies, task, pair = _stage_project(db)
    # 甲企业申报 1,000 元，但分项只有 300 元；乙企业报价明显不同
    quote_service.set_price_items(
        db,
        project,
        companies[0],
        [
            {"name": "土方开挖", "unit_price": 100.0, "quantity": 1.0},
            {"name": "混凝土", "unit_price": 200.0, "quantity": 1.0},
        ],
        source_kind="import",
    )
    entries = {
        companies[0].id: {
            "company_id": companies[0].id,
            "company_name": companies[0].company_name,
            "amount": 1000.0,
            "source_kind": "manual",
            "source": {"locator_precision": "quote", "source_kind": "manual"},
        },
        companies[1].id: {
            "company_id": companies[1].id,
            "company_name": companies[1].company_name,
            "amount": 5000.0,
            "source_kind": "manual",
            "source": {"locator_precision": "quote", "source_kind": "manual"},
        },
    }
    task.analysis_config = {
        **(task.analysis_config or {}),
        "price_snapshot": {"entries": entries},
    }
    db.commit()

    coverage = analysis_service._run_price_stage(
        db,
        task,
        [
            {"company_id": companies[0].id, "company_name": companies[0].company_name},
            {"company_id": companies[1].id, "company_name": companies[1].company_name},
        ],
        {},
    )
    db.commit()
    assert coverage["quality_count"] == 1

    evidence = db.scalars(
        select(ComparisonEvidence).where(
            ComparisonEvidence.analysis_task_id == task.id,
            ComparisonEvidence.evidence_subtype == "total_sum_mismatch",
        )
    ).one()
    assert evidence.evidence_data["quality_only"] is True
    assert evidence.evidence_data["metrics"]["declared_total"] == 1000.0
    assert evidence.evidence_data["metrics"]["item_sum"] == 300.0

    analysis_service._apply_price_risk_to_pairs(db, task)
    db.commit()
    db.refresh(pair)
    assert pair.price_risk == "none"


# --------------------------------------------------------------------------- 任务 5


def _table_blocks():
    return [
        ("项目名称", 0, 10, 40, 30),
        ("单位", 80, 10, 100, 30),
        ("单价", 160, 10, 200, 30),
        ("土方开挖", 0, 40, 40, 60),
        ("m3", 80, 40, 100, 60),
        ("12.50", 160, 40, 200, 60),
        ("混凝土", 0, 70, 40, 90),
        ("m3", 80, 70, 100, 90),
        ("380.00", 160, 70, 200, 90),
    ]


def test_reconstruct_ocr_tables_builds_tab_rows_from_geometry():
    text = ocr.reconstruct_ocr_tables(_table_blocks())
    assert text.splitlines() == [
        "项目名称\t单位\t单价",
        "土方开挖\tm3\t12.50",
        "混凝土\tm3\t380.00",
    ]


def test_reconstruct_ocr_tables_falls_back_to_plain_text():
    blocks = [("第一行", 0, 0, 100, 20), ("第二行", 0, 30, 100, 50)]
    assert ocr.reconstruct_ocr_tables(blocks) == "第一行\n第二行"
    assert ocr.reconstruct_ocr_tables([]) == ""


@pytest.mark.parametrize(
    "box",
    [
        {"bbox": [0, 10, 40, 30]},
        {"box": [[0, 10], [40, 10], [40, 30], [0, 30]]},
        {"location": {"left": 0, "top": 10, "width": 40, "height": 20}},
    ],
)
def test_reconstruct_ocr_tables_supports_vendor_box_formats(box):
    blocks = [
        {"text": "项目名称", **box, "row": 1},
        {"text": "单价", "bbox": [160, 10, 200, 30], "row": 1},
        {"text": "土方开挖", "location": {"left": 0, "top": 40, "width": 40, "height": 20}},
        {"text": "12.50", "box": [[160, 40], [200, 40], [200, 60], [160, 60]]},
    ]
    assert ocr.reconstruct_ocr_tables(blocks) == "项目名称\t单价\n土方开挖\t12.50"


def test_baidu_words_with_location_are_reconstructed():
    payload = {
        "words_result": [
            {"words": "项目名称", "location": {"left": 0, "top": 10, "width": 40, "height": 20}},
            {"words": "单价", "location": {"left": 160, "top": 10, "width": 40, "height": 20}},
            {"words": "土方开挖", "location": {"left": 0, "top": 40, "width": 40, "height": 20}},
            {"words": "12.50", "location": {"left": 160, "top": 40, "width": 40, "height": 20}},
        ]
    }
    assert ocr.BaiduOCRProvider._words_to_text(payload) == "项目名称\t单价\n土方开挖\t12.50"


def test_baidu_words_without_location_keep_plain_lines():
    payload = {"words_result": [{"words": "第一行"}, {"words": "第二行"}]}
    assert ocr.BaiduOCRProvider._words_to_text(payload) == "第一行\n第二行"


def test_http_ocr_parses_structured_blocks_with_bbox():
    payload = {
        "blocks": [
            {"text": "项目名称", "bbox": [0, 10, 40, 30]},
            {"text": "单价", "bbox": [160, 10, 200, 30]},
            {"text": "土方开挖", "bbox": [0, 40, 40, 60]},
            {"text": "12.50", "bbox": [160, 40, 200, 60]},
        ]
    }
    results = ocr.HttpOCRProvider._parse_payload(payload, [1])
    assert results == {1: "项目名称\t单价\n土方开挖\t12.50"}


def test_http_ocr_normalizes_markdown_table():
    payload = {
        "text": (
            "| 项目名称 | 单位 | 单价 |\n"
            "| --- | --- | --- |\n"
            "| 土方开挖 | m3 | 12.50 |"
        )
    }
    results = ocr.HttpOCRProvider._parse_payload(payload, [1])
    assert results == {1: "项目名称\t单位\t单价\n土方开挖\tm3\t12.50"}


def test_http_ocr_parses_html_table():
    payload = {
        "text": (
            "<table><tr><td>项目名称</td><td>单价</td></tr>"
            "<tr><td>土方开挖</td><td>12.50</td></tr></table>"
        )
    }
    results = ocr.HttpOCRProvider._parse_payload(payload, [1])
    assert results == {1: "项目名称\t单价\n土方开挖\t12.50"}


def test_http_ocr_plain_text_passes_through_unchanged():
    payload = {"text": "第一段正文\n第二段正文"}
    results = ocr.HttpOCRProvider._parse_payload(payload, [1])
    assert results == {1: "第一段正文\n第二段正文"}


def test_http_ocr_missing_coordinates_falls_back_safely():
    payload = {"blocks": [{"text": "第一行"}, {"text": "第二行"}]}
    results = ocr.HttpOCRProvider._parse_payload(payload, [2])
    assert results == {2: "第一行\n第二行"}


def test_http_ocr_pages_dict_still_supported():
    payload = {"pages": {"1": "第一页", "2": "第二页"}}
    assert ocr.HttpOCRProvider._parse_payload(payload, [1, 2]) == {1: "第一页", 2: "第二页"}


def test_unrecognized_price_table_still_raises():
    with pytest.raises(QuoteError):
        company_price_service.parse_company_price_file(
            "bad.xlsx", _xlsx([["随便写点", "别的"]])
        )
    # math 用于保证测试依赖顺序稳定，避免误删导入
    assert math.isfinite(1.0)
