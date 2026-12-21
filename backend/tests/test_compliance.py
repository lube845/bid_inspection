"""合规审查（标书符合性检测）服务、接口与导出回归测试。"""

from __future__ import annotations

from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select

from app.models import (
    AnalysisTask,
    AuditLog,
    Company,
    ComplianceResult,
    ComplianceRule,
    DocumentPage,
    OriginalFile,
    PriceItem,
    PriceQuote,
    Project,
    User,
)
from app.models.enums import ProjectRole, TaskStatus, UserRole
from app.services import (
    company_service,
    compliance_service,
    project_share_service,
    system_service,
)


# ---------------------------------------------------------------- 测试辅助


def _client() -> TestClient:
    from app.main import app

    return TestClient(app)


def _login(client: TestClient, account: str = "admin", password: str = "admin123") -> dict:
    response = client.post(
        "/api/v1/auth/login", json={"username": account, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _make_project(db, name="合规审查项目", control_price=None) -> Project:
    project = Project(project_name=name, control_price=control_price)
    db.add(project)
    db.commit()
    return project


def _make_company(db, project, name, sort_order=0) -> Company:
    company = Company(project_id=project.id, company_name=name, sort_order=sort_order)
    db.add(company)
    db.commit()
    return company


def _add_page(db, project, company, text, *, kind="bid", file_name="投标文件.pdf", page_index=1):
    original = OriginalFile(
        project_id=project.id,
        company_id=company.id if company else None,
        kind=kind,
        file_name=file_name,
        file_type="pdf",
        storage_key=f"{project.id}/{file_name}-{page_index}",
        file_size=10,
        file_hash="hash",
    )
    db.add(original)
    db.flush()
    page = DocumentPage(
        original_file_id=original.id,
        page_index=page_index,
        page_text=text,
    )
    db.add(page)
    db.commit()
    return original, page


def _add_quote(db, project, company, amount, source_ref=None) -> PriceQuote:
    quote = PriceQuote(
        project_id=project.id,
        company_id=company.id,
        amount=amount,
        source_kind="manual",
        raw_text=f"投标总报价 {amount} 元",
        source_ref=source_ref or {},
    )
    db.add(quote)
    db.commit()
    return quote


def _add_item(db, project, company, key, unit_price, quantity=None, line_total=None):
    source_ref = {"file_name": "清单.xlsx", "page_index": 1}
    if line_total is not None:
        source_ref["line_total"] = line_total
    item = PriceItem(
        project_id=project.id,
        company_id=company.id,
        item_key=key,
        item_name=key,
        unit_price=unit_price,
        quantity=quantity,
        source_kind="import",
        source_ref=source_ref,
    )
    db.add(item)
    db.commit()
    return item


def _result_for(db, project, company, rule_code):
    rule = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == project.id,
            ComplianceRule.rule_code == rule_code,
        )
    ).first()
    assert rule is not None, f"缺少规则 {rule_code}"
    return db.scalars(
        select(ComplianceResult).where(
            ComplianceResult.project_id == project.id,
            ComplianceResult.rule_id == rule.id,
            ComplianceResult.company_id == company.id,
        )
    ).first()


def _run(db, project):
    compliance_service.ensure_default_rules(db, project)
    compliance_service.run_compliance_check(db, project, None)
    db.expire_all()


# ---------------------------------------------------------------- 规则初始化与默认清单


def test_default_rules_initialized_once(db):
    project = _make_project(db)
    rules = compliance_service.ensure_default_rules(db, project)
    assert len(rules) == 5
    by_code = {rule.rule_code: rule for rule in rules}
    assert set(by_code) == {
        "control_price_limit",
        "boq_sum_check",
        "qualification_docs",
        "warranty_period",
        "blind_bid_leak",
    }
    assert by_code["control_price_limit"].category == "price_format"
    assert by_code["control_price_limit"].is_critical is True
    assert by_code["boq_sum_check"].category == "price_format"
    assert by_code["boq_sum_check"].is_critical is False
    assert by_code["qualification_docs"].category == "qualification"
    assert by_code["warranty_period"].category == "commercial"
    assert by_code["warranty_period"].config_json["min_value"] == 1
    assert by_code["blind_bid_leak"].check_kind == "blind_bid"
    assert by_code["blind_bid_leak"].enabled is False
    assert all(rule.source == "builtin" for rule in rules)

    again = compliance_service.ensure_default_rules(db, project)
    assert len(again) == 5
    assert db.scalars(
        select(ComplianceRule).where(ComplianceRule.project_id == project.id)
    ).all().__len__() == 5


# ---------------------------------------------------------------- 确定性预审：控制价


def test_control_price_pass_fail_and_missing(db):
    project = _make_project(db, control_price=1000000)
    pass_co = _make_company(db, project, "甲公司", 0)
    fail_co = _make_company(db, project, "乙公司", 1)
    none_co = _make_company(db, project, "丙公司", 2)
    _add_quote(db, project, pass_co, 900000)
    _add_quote(db, project, fail_co, 1085000)
    _run(db, project)

    passed = _result_for(db, project, pass_co, "control_price_limit")
    assert passed.auto_status == "pass"
    assert "≤ 限价" in passed.summary

    failed = _result_for(db, project, fail_co, "control_price_limit")
    assert failed.auto_status == "fail"
    assert failed.summary == "超限价 +85,000 元"

    missing = _result_for(db, project, none_co, "control_price_limit")
    assert missing.auto_status == "warn"
    assert missing.summary == "未识别总报价"

    no_control = _make_project(db, name="未设置控制价项目")
    co = _make_company(db, no_control, "丁公司")
    _add_quote(db, no_control, co, 500000)
    _run(db, no_control)
    result = _result_for(db, no_control, co, "control_price_limit")
    assert result.auto_status == "warn"
    assert result.summary == "未设置控制价"


# ---------------------------------------------------------------- 确定性预审：合价校验


def test_boq_sum_arithmetic_check(db):
    project = _make_project(db)
    exact = _make_company(db, project, "甲", 0)
    _add_quote(db, project, exact, 1000)
    _add_item(db, project, exact, "A", 600, quantity=1)
    _add_item(db, project, exact, "B", 400, quantity=1)

    mismatch = _make_company(db, project, "乙", 1)
    _add_quote(db, project, mismatch, 1000)
    _add_item(db, project, mismatch, "A", 500, quantity=1)
    _add_item(db, project, mismatch, "B", 400, quantity=1)

    empty = _make_company(db, project, "丙", 2)
    _add_quote(db, project, empty, 1000)
    _run(db, project)

    ok = _result_for(db, project, exact, "boq_sum_check")
    assert ok.auto_status == "pass"
    assert "合价一致" in ok.summary

    bad = _result_for(db, project, mismatch, "boq_sum_check")
    assert bad.auto_status == "warn"
    assert bad.summary == "合价偏差 100 元"
    assert bad.bid_source is not None

    missing = _result_for(db, project, empty, "boq_sum_check")
    assert missing.auto_status == "warn"
    assert missing.summary == "未识别清单分项"


# ---------------------------------------------------------------- 确定性预审：资格要件组


def test_keyword_group_qualification_docs(db):
    project = _make_project(db)
    full = _make_company(db, project, "甲", 0)
    _add_page(
        db,
        project,
        full,
        "营业执照\n纳税证明\n社会保险缴纳证明\n法定代表人授权委托书",
    )
    partial = _make_company(db, project, "乙", 1)
    _add_page(db, project, partial, "营业执照\n完税凭证\n授权委托书")
    none = _make_company(db, project, "丙", 2)
    _run(db, project)

    full_result = _result_for(db, project, full, "qualification_docs")
    assert full_result.auto_status == "pass"
    assert full_result.summary == "4/4 项齐全"
    hit_pages = [
        hit["page_index"]
        for group in full_result.evidence_json["groups"]
        for hit in group["hits"]
    ]
    assert hit_pages and all(page == 1 for page in hit_pages)

    partial_result = _result_for(db, project, partial, "qualification_docs")
    assert partial_result.auto_status == "warn"
    assert partial_result.summary == "缺：社保证明"

    none_result = _result_for(db, project, none, "qualification_docs")
    assert none_result.auto_status == "warn"
    assert none_result.summary == "文件未解析"


# ---------------------------------------------------------------- 确定性预审：质保期与招标同步


def test_warranty_numeric_min_and_tender_sync(db):
    project = _make_project(db)
    _add_page(db, project, None, "★ 免费质保期不少于三年。", kind="tender", file_name="招标文件.pdf")
    rules = compliance_service.ensure_default_rules(db, project)
    warranty = next(rule for rule in rules if rule.rule_code == "warranty_period")
    assert warranty.config_json["min_value"] == 3
    assert "三年" in warranty.tender_requirement
    assert warranty.tender_source["file_name"] == "招标文件.pdf"

    short = _make_company(db, project, "甲", 0)
    _add_page(db, project, short, "本项目质保期 2 年。")
    cn = _make_company(db, project, "乙", 1)
    _add_page(db, project, cn, "质保期为三年。")
    months = _make_company(db, project, "丙", 2)
    _add_page(db, project, months, "质保期 36 个月。")
    silent = _make_company(db, project, "丁", 3)
    _add_page(db, project, silent, "其他商务说明。")
    _run(db, project)

    short_result = _result_for(db, project, short, "warranty_period")
    assert short_result.auto_status == "fail"
    assert short_result.summary == "仅 2 年（低于要求）"

    cn_result = _result_for(db, project, cn, "warranty_period")
    assert cn_result.auto_status == "pass"
    assert cn_result.summary == "承诺 3 年"

    months_result = _result_for(db, project, months, "warranty_period")
    assert months_result.auto_status == "pass"
    assert months_result.summary == "承诺 3 年"

    silent_result = _result_for(db, project, silent, "warranty_period")
    assert silent_result.auto_status == "warn"
    assert silent_result.summary == "未检出明确承诺"


# ---------------------------------------------------------------- 确定性预审：暗标泄露


def test_blind_bid_detection(db):
    project = _make_project(db)
    rules = compliance_service.ensure_default_rules(db, project)
    blind = next(rule for rule in rules if rule.rule_code == "blind_bid_leak")
    compliance_service.update_rule(db, project, blind, {"enabled": True}, None)

    leaked = _make_company(db, project, "北京星河科技有限公司", 0)
    _add_page(
        db,
        project,
        leaked,
        "投标人：北京星河科技有限公司，联系人电话 13800138000，邮箱 bid@star.com",
    )
    clean = _make_company(db, project, "华东建设集团", 1)
    _add_page(db, project, clean, "本项目施工组织设计，无身份信息。")
    _run(db, project)

    leak_result = _result_for(db, project, leaked, "blind_bid_leak")
    assert leak_result.auto_status == "fail"
    assert leak_result.summary == "检出疑似身份信息"
    types = {hit["type"] for hit in leak_result.evidence_json["hits"]}
    assert {"company_name", "phone", "email"} <= types
    assert leak_result.bid_source["file_id"]

    clean_result = _result_for(db, project, clean, "blind_bid_leak")
    assert clean_result.auto_status == "pass"
    assert clean_result.summary == "未检出身份泄露"


# ---------------------------------------------------------------- 自定义规则与 keyword_presence


def test_custom_keyword_presence_rule(db):
    project = _make_project(db)
    rule = compliance_service.create_rule(
        db,
        project,
        {
            "name": "售后服务承诺",
            "category": "technical",
            "check_kind": "keyword_presence",
            "is_critical": True,
            "keywords": ["售后服务", "响应时间", "24小时"],
            "tender_requirement": "投标人须承诺售后服务响应时间不超过 24 小时。",
        },
        None,
    )
    assert rule.source == "custom"
    assert rule.config_json["keywords"] == ["售后服务", "响应时间", "24小时"]

    high = _make_company(db, project, "甲", 0)
    _add_page(db, project, high, "我司提供完善的售后服务，响应时间为 2 小时。")
    partial = _make_company(db, project, "乙", 1)
    _add_page(db, project, partial, "我司提供售后服务。")
    blank = _make_company(db, project, "丙", 2)
    _add_page(db, project, blank, "这是无关章节内容。")
    _run(db, project)

    high_result = db.scalars(
        select(ComplianceResult).where(
            ComplianceResult.rule_id == rule.id,
            ComplianceResult.company_id == high.id,
        )
    ).first()
    assert high_result.auto_status == "pass"
    assert "命中 2/3 项" in high_result.summary
    assert high_result.bid_source is not None

    partial_result = db.scalars(
        select(ComplianceResult).where(
            ComplianceResult.rule_id == rule.id,
            ComplianceResult.company_id == partial.id,
        )
    ).first()
    assert partial_result.auto_status == "warn"
    assert partial_result.summary == "命中 1/3 项"

    blank_result = db.scalars(
        select(ComplianceResult).where(
            ComplianceResult.rule_id == rule.id,
            ComplianceResult.company_id == blank.id,
        )
    ).first()
    assert blank_result.auto_status == "warn"
    assert blank_result.summary == "未检出对应响应"


# ---------------------------------------------------------------- 招标条款抽取


def test_extract_rules_from_tender_dedup_and_warranty(db):
    project = _make_project(db)
    tender_text = (
        "★ 投标人须提供有效的营业执照及纳税证明。\n"
        "▲ 投标报价不得超过最高限价。\n"
        "未提供社保证明的，作无效投标处理。\n"
        "否决投标条款：技术参数不满足要求。\n"
        "★ 投标人须提供有效的营业执照及纳税证明。\n"
        "免费质保期不少于 3 年。\n"
    )
    _add_page(db, project, None, tender_text, kind="tender", file_name="招标文件.pdf")
    subsidiary = _make_project(db, name="many clauses")
    _add_page(
        db,
        subsidiary,
        None,
        "\n".join(f"★ 实质性要求第 {i} 条：投标人须满足要求。" for i in range(20)),
        kind="tender",
        file_name="招标文件2.pdf",
    )

    result = compliance_service.extract_rules_from_tender(db, project, None)
    assert result["added"] == 4
    assert result["warranty_updated"] is True
    rules = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == project.id,
            ComplianceRule.source == "tender",
        )
    ).all()
    assert len(rules) == 4
    assert all(rule.check_kind == "keyword_presence" for rule in rules)
    assert all(rule.tender_source["file_name"] == "招标文件.pdf" for rule in rules)
    categories = {rule.category for rule in rules}
    assert "qualification" in categories
    assert "price_format" in categories
    assert "technical" in categories
    warranty = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == project.id,
            ComplianceRule.rule_code == "warranty_period",
        )
    ).first()
    assert warranty.config_json["min_value"] == 3

    again = compliance_service.extract_rules_from_tender(db, project, None)
    assert again["added"] == 0

    compliance_service.extract_rules_from_tender(db, subsidiary, None)
    subsidiary_rules = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.project_id == subsidiary.id,
            ComplianceRule.source == "tender",
        )
    ).all()
    # 不再限制最多 15 条：20 条带 ★ 的实质性条款全部保留
    assert len(subsidiary_rules) == 20


# ---------------------------------------------------------------- 专家裁定保留


def test_manual_review_survives_rerun(db):
    project = _make_project(db, control_price=1000000)
    company = _make_company(db, project, "甲公司")
    _add_quote(db, project, company, 900000)
    _run(db, project)
    result = _result_for(db, project, company, "control_price_limit")
    assert result.auto_status == "pass"

    reviewer = User(
        username="reviewer",
        employee_no="RV1",
        password_hash="x",
        role=UserRole.USER.value,
        display_name="复核专家",
    )
    db.add(reviewer)
    db.commit()
    compliance_service.review_result(
        db, project, result, "pass", "人工确认有效", reviewer
    )
    db.refresh(result)
    assert result.manual_status == "pass"
    assert result.manual_note == "人工确认有效"
    assert result.reviewed_by == reviewer.id
    assert result.reviewed_at is not None

    # 控制价下调导致机器结论翻转，重跑只更新自动结论，人工裁定保持不变
    project.control_price = 800000
    db.commit()
    _run(db, project)
    refreshed = _result_for(db, project, company, "control_price_limit")
    assert refreshed.auto_status == "fail"
    assert refreshed.manual_status == "pass"
    assert refreshed.manual_note == "人工确认有效"
    assert refreshed.reviewed_by == reviewer.id

    compliance_service.review_result(db, project, refreshed, None, "", reviewer)
    db.refresh(refreshed)
    assert refreshed.manual_status is None
    assert refreshed.manual_note == ""
    assert refreshed.reviewed_by is None


# ---------------------------------------------------------------- 视图 KPI


def test_compliance_view_kpis_and_payload(db):
    project = _make_project(db, control_price=1000000)
    all_pass = _make_company(db, project, "全部通过公司", 0)
    _add_quote(db, project, all_pass, 900000, source_ref={"file_name": "甲.pdf", "page_index": 2})
    _add_item(db, project, all_pass, "A", 900000, quantity=1)
    _add_page(
        db,
        project,
        all_pass,
        "营业执照 纳税证明 社保证明 授权委托书 免费质保期 3 年",
    )
    fail = _make_company(db, project, "疑似废标公司", 1)
    _add_quote(db, project, fail, 1200000)
    _pending = _make_company(db, project, "待核实公司", 2)
    _run(db, project)

    view = compliance_service.build_compliance_view(db, project)
    assert view["kpis"] == {
        "companies": 3,
        "all_pass": 1,
        "suspected_fail": 1,
        "pending": 1,
    }
    assert view["control_price"] == 1000000
    assert view["tender_file_count"] == 0
    assert len(view["companies"]) == 3
    assert view["companies"][0]["total_price"] == 900000
    assert len(view["rules"]) == 5
    # 默认启用 4 条规则（暗标检测默认停用），3 家企业共 12 条预审结果
    assert len(view["results"]) == 12
    control_result = next(
        item
        for item in view["results"]
        if item["company_id"] == fail.id
        and next(rule for rule in view["rules"] if rule["id"] == item["rule_id"])["rule_code"]
        == "control_price_limit"
    )
    assert control_result["effective_status"] == "fail"
    assert control_result["is_manual"] is False


# ---------------------------------------------------------------- 接口：CRUD、权限、导出


def test_compliance_api_crud_permissions_and_export(db):
    system_service.create_user(
        db, "owner_c", "pass1234", "管理者", UserRole.USER.value, employee_no="OC1"
    )
    system_service.create_user(
        db, "viewer_c", "pass1234", "查看者", UserRole.USER.value, employee_no="VC1"
    )
    system_service.create_user(
        db, "reviewer_c", "pass1234", "审批者", UserRole.USER.value, employee_no="RC1"
    )
    db.commit()
    owner = db.scalars(select(User).where(User.employee_no == "OC1")).first()
    viewer = db.scalars(select(User).where(User.employee_no == "VC1")).first()
    reviewer = db.scalars(select(User).where(User.employee_no == "RC1")).first()
    assert owner and viewer and reviewer

    project = Project(
        project_name="接口合规项目",
        control_price=1000000,
        created_by=owner.id,
    )
    db.add(project)
    db.commit()
    company = _make_company(db, project, "接口企业")
    _add_quote(db, project, company, 900000)
    _add_page(
        db,
        project,
        company,
        "营业执照 纳税证明 社保证明 授权委托书 免费质保期 3 年",
    )
    project_share_service.share_project(db, project, owner, "VC1", ProjectRole.VIEWER.value)
    project_share_service.share_project(db, project, owner, "RC1", ProjectRole.REVIEWER.value)

    with _client() as client:
        admin_headers = _login(client)
        viewer_headers = _login(client, "VC1", "pass1234")
        reviewer_headers = _login(client, "RC1", "pass1234")

        # 首次 GET 初始化默认规则
        view_resp = client.get(f"/api/v1/projects/{project.id}/compliance", headers=admin_headers)
        assert view_resp.status_code == 200, view_resp.text
        view = view_resp.json()
        assert len(view["rules"]) == 5

        # 查看者只读，不能运行、不能管理规则、不能裁定
        assert client.get(
            f"/api/v1/projects/{project.id}/compliance", headers=viewer_headers
        ).status_code == 200
        assert client.post(
            f"/api/v1/projects/{project.id}/compliance/run", headers=viewer_headers
        ).status_code == 403
        assert client.post(
            f"/api/v1/projects/{project.id}/compliance/rules",
            headers=viewer_headers,
            json={"name": "无权新增"},
        ).status_code == 403

        # 管理员运行预审
        run_resp = client.post(
            f"/api/v1/projects/{project.id}/compliance/run", headers=admin_headers
        )
        assert run_resp.status_code == 200, run_resp.text
        run_view = run_resp.json()
        assert run_view["run"]["evaluated"] == 4
        result = next(
            item
            for item in run_view["results"]
            if item["company_id"] == company.id
            and next(
                rule for rule in run_view["rules"] if rule["id"] == item["rule_id"]
            )["rule_code"]
            == "control_price_limit"
        )
        assert result["effective_status"] == "pass"

        # 审批者可以裁定，但不能重跑或改规则
        review_resp = client.put(
            f"/api/v1/projects/{project.id}/compliance/results/{result['id']}/review",
            headers=reviewer_headers,
            json={"manual_status": "warn", "manual_note": "需要补正"},
        )
        assert review_resp.status_code == 200, review_resp.text
        reviewed = review_resp.json()
        assert reviewed["manual_status"] == "warn"
        assert reviewed["effective_status"] == "warn"
        assert reviewed["reviewed_by_name"] == "审批者"
        assert client.post(
            f"/api/v1/projects/{project.id}/compliance/run", headers=reviewer_headers
        ).status_code == 403
        assert client.patch(
            f"/api/v1/projects/{project.id}/compliance/rules/{view['rules'][0]['id']}",
            headers=reviewer_headers,
            json={"enabled": False},
        ).status_code == 403

        # 自定义规则增改删；内置规则不可删除
        create_resp = client.post(
            f"/api/v1/projects/{project.id}/compliance/rules",
            headers=admin_headers,
            json={
                "name": "=恶意公式审查",
                "category": "technical",
                "keywords": ["技术方案", "实施计划"],
                "tender_requirement": "须提供技术方案。",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        custom = create_resp.json()
        assert custom["source"] == "custom"
        assert custom["config_json"]["keywords"] == ["技术方案", "实施计划"]

        patch_resp = client.patch(
            f"/api/v1/projects/{project.id}/compliance/rules/{custom['id']}",
            headers=admin_headers,
            json={"enabled": False, "is_critical": False},
        )
        assert patch_resp.status_code == 200, patch_resp.text
        assert patch_resp.json()["enabled"] is False
        assert patch_resp.json()["is_critical"] is False
        # 恢复启用以便导出矩阵检查公式注入防护
        restore_resp = client.patch(
            f"/api/v1/projects/{project.id}/compliance/rules/{custom['id']}",
            headers=admin_headers,
            json={"enabled": True},
        )
        assert restore_resp.status_code == 200
        assert restore_resp.json()["enabled"] is True

        builtin = next(rule for rule in view["rules"] if rule["source"] == "builtin")
        assert client.delete(
            f"/api/v1/projects/{project.id}/compliance/rules/{builtin['id']}",
            headers=admin_headers,
        ).status_code == 400

        create_resp2 = client.post(
            f"/api/v1/projects/{project.id}/compliance/rules",
            headers=admin_headers,
            json={"name": "临时审查项", "category": "commercial"},
        )
        assert create_resp2.status_code == 201
        temp_rule = create_resp2.json()
        assert client.delete(
            f"/api/v1/projects/{project.id}/compliance/rules/{temp_rule['id']}",
            headers=admin_headers,
        ).status_code == 200

        bad_category = client.post(
            f"/api/v1/projects/{project.id}/compliance/rules",
            headers=admin_headers,
            json={"name": "非法分类", "category": "unknown"},
        )
        assert bad_category.status_code == 422

        # 从招标提取接口
        extract_resp = client.post(
            f"/api/v1/projects/{project.id}/compliance/extract-tender",
            headers=admin_headers,
        )
        assert extract_resp.status_code == 200, extract_resp.text
        assert extract_resp.json()["extract"]["added"] == 0

        # Excel 导出：双 Sheet、UTF-8 文件名、公式注入防护
        export_resp = client.get(
            f"/api/v1/projects/{project.id}/compliance/export", headers=admin_headers
        )
        assert export_resp.status_code == 200, export_resp.text
        assert "spreadsheetml" in export_resp.headers["content-type"]
        assert "filename*=UTF-8''" in export_resp.headers["content-disposition"]
        workbook = load_workbook(BytesIO(export_resp.content))
        assert workbook.sheetnames == ["符合性审查矩阵", "异常与复核明细"]
        matrix_values = [
            cell.value for row in workbook["符合性审查矩阵"].iter_rows() for cell in row
        ]
        assert any(
            isinstance(value, str) and value.startswith("'=恶意公式审查")
            for value in matrix_values
        )
        detail_values = [
            cell.value for row in workbook["异常与复核明细"].iter_rows() for cell in row
        ]
        assert "接口企业" in detail_values
        assert "需要补正" in detail_values
        detail_ws = workbook["异常与复核明细"]
        assert detail_ws.max_row > 1
        assert detail_ws.auto_filter.ref == detail_ws.dimensions
        assert detail_ws.auto_filter.ref != "A1:M1"


def test_delete_company_clears_compliance_results(db):
    project = _make_project(db, control_price=1000000)
    company = _make_company(db, project, "待删除企业")
    _add_quote(db, project, company, 900000)
    _run(db, project)
    assert db.scalars(
        select(ComplianceResult).where(ComplianceResult.company_id == company.id)
    ).all()

    company_service.delete_company(db, company, None)
    assert db.get(Project, project.id) is not None
    assert db.scalars(
        select(ComplianceResult).where(ComplianceResult.company_id == company.id)
    ).all() == []


def test_project_purge_covers_compliance():
    # 外键严格模式下的完整清理由 test_purge_project_foreign_keys.py 覆盖；
    # 这里通过空项目验证 purge 路由不会因合规新表报错。
    with _client() as client:
        headers = _login(client)
        created = client.post(
            "/api/v1/projects", headers=headers, json={"project_name": "清理合规项目"}
        )
        assert created.status_code == 201, created.text
        project_id = created.json()["id"]
        client.get(f"/api/v1/projects/{project_id}/compliance", headers=headers)
        purged = client.delete(
            f"/api/v1/projects/{project_id}?purge=true", headers=headers
        )
        assert purged.status_code == 200, purged.text
        assert purged.json()["purged"] is True


# ---------------------------------------------------------------- 审计修复回归


def test_warranty_parses_half_and_ignores_calendar_dates(db):
    def candidates(text, unit="年"):
        page = {
            "text": text,
            "file_id": "file-1",
            "file_name": "投标文件.pdf",
            "page_index": 1,
        }
        return compliance_service._warranty_candidates([page], ["质保期"], unit)

    assert candidates("质保期半年")[0]["value"] == 0.5
    assert candidates("质保期一年半")[0]["value"] == 1.5
    assert candidates("质保期 1 年半")[0]["value"] == 1.5
    assert candidates("质保期两年半")[0]["value"] == 2.5
    assert candidates("质保期 2 年半")[0]["value"] == 2.5
    assert candidates("质保期三个半月", "月")[0]["value"] == 3.5
    assert candidates("1年 2年质保期")[0]["value"] == 2

    assert candidates("质保期 2026 年") == []
    assert candidates("质保期 2026年12月31日") == []
    assert candidates("质保期 12月31日") == []
    assert candidates("质保期二〇二五年") == []


def test_tender_warranty_sync_ignores_calendar_year(db):
    project = _make_project(db)
    _add_page(
        db,
        project,
        None,
        "★ 免费质保期自2026年1月1日起计算。",
        kind="tender",
        file_name="招标文件.pdf",
    )
    rules = compliance_service.ensure_default_rules(db, project)
    warranty = next(rule for rule in rules if rule.rule_code == "warranty_period")
    assert warranty.config_json["min_value"] == 1


def test_builtin_rule_code_cannot_be_modified(db):
    project = _make_project(db)
    rules = compliance_service.ensure_default_rules(db, project)
    rule = next(item for item in rules if item.rule_code == "control_price_limit")
    with pytest.raises(compliance_service.ComplianceError):
        compliance_service.update_rule(
            db, project, rule, {"rule_code": "hacked_code"}, None
        )
    assert rule.rule_code == "control_price_limit"


def test_blind_bid_ignores_generic_industry_word(db):
    project = _make_project(db)
    rules = compliance_service.ensure_default_rules(db, project)
    blind = next(rule for rule in rules if rule.rule_code == "blind_bid_leak")
    compliance_service.update_rule(db, project, blind, {"enabled": True}, None)
    company = _make_company(db, project, "北京科技有限公司", 0)
    _add_page(
        db,
        project,
        company,
        "本公司高度重视科技创新，持续提升服务水平。",
    )
    _run(db, project)
    result = _result_for(db, project, company, "blind_bid_leak")
    assert result.auto_status == "pass"
    assert result.evidence_json["core_name"] == "科技"
    assert result.evidence_json["hits"] == []


def test_boq_sum_detects_line_arithmetic_error(db):
    project = _make_project(db)
    company = _make_company(db, project, "甲")
    _add_quote(db, project, company, 1000)
    _add_item(db, project, company, "A", 100, quantity=3, line_total=250)
    _add_item(db, project, company, "B", 750, quantity=1, line_total=750)
    _run(db, project)
    result = _result_for(db, project, company, "boq_sum_check")
    assert result.auto_status == "warn"
    assert result.summary == "分项行内算术不符 1 项"
    mismatches = result.evidence_json["line_mismatches"]
    assert len(mismatches) == 1
    assert mismatches[0]["key"] == "A"
    assert mismatches[0]["diff"] == 50


def test_boq_sum_partial_items_report_missing_not_total_diff(db):
    project = _make_project(db)
    company = _make_company(db, project, "甲")
    _add_quote(db, project, company, 1000)
    _add_item(db, project, company, "A", 400, quantity=1)
    _add_item(db, project, company, "B", 600)
    _run(db, project)
    result = _result_for(db, project, company, "boq_sum_check")
    assert result.auto_status == "warn"
    assert result.summary == "部分分项缺少数量/合价"
    assert result.evidence_json["diff"] is None
    assert result.evidence_json["incomplete_count"] == 1


def test_export_compliance_audit_action_and_report_todo(db):
    from app.services import project_service

    admin = db.scalars(select(User).where(User.username == "admin")).first()
    project = Project(
        project_name="导出/审计项目",
        created_by=admin.id if admin is not None else None,
    )
    db.add(project)
    db.commit()
    company = _make_company(db, project, "甲公司")
    _add_quote(db, project, company, 900000)
    db.add(
        AnalysisTask(
            project_id=project.id,
            task_no=1,
            status=TaskStatus.COMPLETED.value,
        )
    )
    db.commit()
    before = project_service.collect_todos(db, project)
    assert any(todo["code"] == "report_not_exported" for todo in before)

    with _client() as client:
        headers = _login(client)
        response = client.get(
            f"/api/v1/projects/{project.id}/compliance/export", headers=headers
        )
        assert response.status_code == 200, response.text
        disposition = response.headers["content-disposition"]
        encoded_name = disposition.split("filename*=UTF-8''", 1)[1]
        assert "%2F" in encoded_name
        assert "/" not in encoded_name

    db.expire_all()
    project = db.get(Project, project.id)
    actions = [
        log.action
        for log in db.scalars(
            select(AuditLog).where(AuditLog.entity_id == project.id)
        )
    ]
    assert "compliance.export" in actions
    assert "report.export" not in actions
    after = project_service.collect_todos(db, project)
    assert any(todo["code"] == "report_not_exported" for todo in after)
