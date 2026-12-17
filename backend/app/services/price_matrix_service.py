"""价格比对矩阵（项目内可视化）.

报价清单回答「每家报了多少」，但围标串标最有说服力的线索在**逐项单价**上：
两家在不同分项上报出同一个价格、或同一个人算错同一个数，都只可能来自同一份底稿。

这个服务把「企业 × 清单项」拼成一张矩阵，并为每个单元格算出可解释的标记：

- ``identical``：与其他至少一家企业的单价完全相同（保留同样的两位小数）；
- ``near``：与至少一家的单价偏差在阈值内（例如都算成 1.2345 元）；
- ``outlier``：与「同一清单项的多家中位价」偏差显著（偏离市场/同行价）；
- ``peer``：有可比的同行价但落在正常区间；
- ``single``：只有这一家报了这个分项，无法横向比较。

所有阈值都复用价格维度的规则版本（``price_line_item_identical_tolerance``、
``price_matrix_outlier_ratio``），不另起一套口径。

数据来源是最新分析任务的文本块（与证据识别同源），因此「矩阵里看到的一致」
与「证据里报的雷同」永远是同一份数据，不会出现两套结论。
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import mean, median, pstdev

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis.line_items import extract_line_items
from app.models import AnalysisTask, Company, Project
from app.services import quote_service, task_scope


@dataclass
class _Cell:
    """一家企业在某个清单项上的单价。"""

    company_id: str
    amount: float
    source: dict
    raw_name: str


def _company_order(db: Session, project: Project) -> list[Company]:
    return list(
        db.scalars(
            select(Company)
            .where(Company.project_id == project.id, Company.deleted_at.is_(None))
            .order_by(Company.sort_order, Company.created_at)
        )
    )


def _task_blocks(db: Session, task: AnalysisTask) -> list[dict]:
    """按企业加载任务快照里的文本块（与证据识别同一份输入）。"""
    from app.services.analysis_service import _blocks_for_snapshot

    companies = (task.company_snapshot or {}).get("companies", [])
    return [
        {"company_id": company["company_id"], "blocks": _blocks_for_snapshot(db, company)}
        for company in companies
    ]


def _source_payload(source: dict | None) -> dict:
    """单元格来源统一补齐定位字段。

    正文识别出的 ``BlockRef.source`` 本来就带 ``file_id/file_name/page_index``；
    价格 Excel 导入的来源只有文件名。这里统一补齐键，前端点击单元格时可以
    直接按 ``file_id + page_index`` 打开原件，无需再判断来源类型。
    """
    payload = dict(source or {})
    payload.setdefault("file_id", None)
    payload.setdefault("file_name", "")
    if payload.get("page_index") in (None, ""):
        payload["page_index"] = 1
    return payload


def _cell_payload(cell: _Cell, *, status: str, peers: list[float]) -> dict:
    return {
        "company_id": cell.company_id,
        "amount": round(cell.amount, 4),
        "status": status,
        # 同项其他企业的价格（去重、升序），前端悬浮提示直接展示
        "peers": sorted({round(value, 4) for value in peers}),
        "source": _source_payload(cell.source),
        "raw_name": cell.raw_name,
    }


def _valid_amount(value) -> bool:
    """有效总价：非空且大于 0（与报价录入校验保持一致）。"""
    if value is None:
        return False
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def _normalize_tail_values(values, width: int = 3) -> set[str]:
    """把规则里的尾数取值规范化为定宽数字字符串。"""
    normalized: set[str] = set()
    for value in values or []:
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        if text.isdigit():
            text = text.zfill(width)[-width:]
        normalized.add(text)
    return normalized


def _tail_entry(
    tail: str,
    companies: list[str],
    total_quoted: int,
    *,
    special: set[str],
    common: set[str],
    min_count: int,
) -> dict:
    count = len(companies)
    is_special = tail in special
    is_common = tail in common
    # 常见取整尾数（000/500）不算异常；特殊尾数由单独的 special_tail 规则标记，
    # 这里不再重复算「高频集中」，与 analysis.price 的判定口径保持一致。
    is_concentrated = count >= min_count and not is_common and not is_special
    return {
        "tail": tail,
        "count": count,
        "ratio": round(count / total_quoted, 4) if total_quoted else 0.0,
        "companies": list(companies),
        "is_special": is_special,
        "is_concentrated": is_concentrated,
        "is_common": is_common,
    }


def _tail_entries(
    grouped: dict[str, list[str]],
    total_quoted: int,
    *,
    special: set[str],
    common: set[str],
    min_count: int,
) -> list[dict]:
    entries = [
        _tail_entry(
            tail,
            companies,
            total_quoted,
            special=special,
            common=common,
            min_count=min_count,
        )
        for tail, companies in grouped.items()
    ]
    entries.sort(key=lambda item: (-item["count"], item["tail"]))
    return entries


def _build_tail_distribution(company_totals: list[dict], rules: dict) -> dict:
    """按当前生效价格规则统计报价尾数分布（末 3 位 / 末 2 位）。"""
    quoted = [
        (item["name"], float(item["total_amount"]))
        for item in company_totals
        if _valid_amount(item.get("total_amount"))
    ]
    grouped3: dict[str, list[str]] = {}
    grouped2: dict[str, list[str]] = {}
    for name, amount in quoted:
        whole = str(int(amount))
        tail3 = whole[-3:].zfill(3)
        tail2 = whole[-2:].zfill(2)
        grouped3.setdefault(tail3, []).append(name)
        grouped2.setdefault(tail2, []).append(name)

    special3 = _normalize_tail_values(rules.get("special_tail"), 3)
    common3 = _normalize_tail_values(rules.get("common_tail_values"), 3)
    special2 = {tail[-2:].zfill(2) for tail in special3}
    common2 = {tail[-2:].zfill(2) for tail in common3}
    try:
        min_count = int(rules.get("tail_concentration_min_count") or 3)
    except (TypeError, ValueError):
        min_count = 3
    total_quoted = len(quoted)
    return {
        "tail3": _tail_entries(
            grouped3,
            total_quoted,
            special=special3,
            common=common3,
            min_count=min_count,
        ),
        "tail2": _tail_entries(
            grouped2,
            total_quoted,
            special=special2,
            common=common2,
            min_count=min_count,
        ),
    }


def _total_metrics(
    raw_companies: list[dict],
    rules: dict,
    control_price: float | None,
) -> tuple[list[dict], dict]:
    """计算总价汇总指标，并给每家企业补齐控制价 / 聚集带标记。"""
    amounts = [
        float(item["total_amount"])
        for item in raw_companies
        if _valid_amount(item.get("total_amount"))
    ]
    mean_amount = mean(amounts) if amounts else None
    median_amount = median(amounts) if amounts else None
    cv = None
    if len(amounts) >= 2 and mean_amount is not None and mean_amount > 0:
        cv = round(pstdev(amounts) / mean_amount, 6)

    close_deviation = float(rules.get("close_deviation", 0.01) or 0.01)
    if mean_amount is None:
        close_low = None
        close_high = None
    else:
        close_low = mean_amount * (1 - close_deviation)
        close_high = mean_amount * (1 + close_deviation)

    totals: list[dict] = []
    over_control_count = 0
    for item in raw_companies:
        amount = item.get("total_amount")
        numeric_amount = float(amount) if amount is not None else None
        has_control = control_price is not None
        over_control = bool(
            has_control and numeric_amount is not None and numeric_amount > control_price
        )
        if over_control:
            over_control_count += 1
        vs_control_diff = (
            round(numeric_amount - control_price, 2)
            if has_control and numeric_amount is not None
            else None
        )
        vs_control_rate = (
            round((numeric_amount - control_price) / control_price, 6)
            if has_control
            and numeric_amount is not None
            and control_price is not None
            and control_price > 0
            else None
        )
        in_close_band = bool(
            numeric_amount is not None
            and close_low is not None
            and close_high is not None
            and close_low <= numeric_amount <= close_high
        )
        totals.append(
            {
                **item,
                "over_control": over_control,
                "vs_control_diff": vs_control_diff,
                "vs_control_rate": vs_control_rate,
                "in_close_band": in_close_band,
            }
        )

    metrics = {
        "total_companies": len(raw_companies),
        "quoted_count": len(amounts),
        "min_amount": min(amounts) if amounts else None,
        "max_amount": max(amounts) if amounts else None,
        "mean_amount": mean_amount,
        "median_amount": median_amount,
        "cv": cv,
        "cv_threshold": float(rules.get("cv_threshold", 0.05) or 0.05),
        "close_band_low": close_low,
        "close_band_high": close_high,
        "over_control_count": over_control_count,
    }
    return totals, metrics


def _summary_payload(
    totals: list[dict],
    metrics: dict,
    rows: list[dict],
    *,
    cell_count: int,
    flagged_cells: int,
    identical_cells: int,
) -> dict:
    return {
        "row_count": len(rows),
        "cell_count": cell_count,
        "flagged_cell_count": flagged_cells,
        "identical_cell_count": identical_cells,
        "company_count": len(totals),
        **metrics,
        "total_items": len(rows),
        "identical_item_count": sum(
            1
            for row in rows
            if any(cell.get("status") == "identical" for cell in row.get("cells", []))
        ),
        "outlier_item_count": sum(
            1
            for row in rows
            if any(cell.get("status") == "outlier" for cell in row.get("cells", []))
        ),
    }


def build_price_matrix(db: Session, project: Project) -> dict:
    """组装「企业 × 清单项」的价格矩阵。

    没有分析任务时返回空矩阵并给出提示，由前端引导先跑一次分析——逐项单价
    只能从已解析的正文里读，报价清单页录入的是总价，两类数据不同源。
    """
    task_id = task_scope.latest_task_id(db, project.id)
    task = db.get(AnalysisTask, task_id) if task_id else None
    control_price = (
        float(project.control_price) if project.control_price is not None else None
    )

    companies = _company_order(db, project)
    imported = quote_service.list_price_items(db, project)
    if task is None and not imported:
        rules = _price_rules(db, None)
        raw_companies = [
            _company_payload(db, company, None) for company in companies
        ]
        totals, metrics = _total_metrics(raw_companies, rules, control_price)
        rows: list[dict] = []
        return {
            "task": None,
            "control_price": control_price,
            "companies": totals,
            "totals": totals,
            "rows": rows,
            "summary": _summary_payload(
                totals,
                metrics,
                rows,
                cell_count=0,
                flagged_cells=0,
                identical_cells=0,
            ),
            "tail_distribution": _build_tail_distribution(totals, rules),
            "reason": (
                "还没有可比较的价格：请在「文件管理」为企业上传价格 Excel（含清单分项），"
                "或先完成一次分析让系统从正文识别。"
            ),
        }
    names = {company.id: company.company_name for company in companies}
    ordered_ids = [company.id for company in companies]

    # 分项单价来源优先级：价格 Excel（PriceItem）> 正文自动识别。
    # 上传过价格文件的企业以文件为准，没有再回退到正文解析——这正是
    # 「如果上传了企业价格信息 excel 就以 excel 为准」的落地位置。
    imported_by_company = quote_service.list_price_items(db, project)
    cells_source: dict[str, dict[str, _Cell]] = {}
    for company_id, rows in imported_by_company.items():
        if company_id not in names:
            continue
        company_cells: dict[str, _Cell] = {}
        for row in rows:
            ref = row.get("source_ref") or {}
            source_kind = row.get("source_kind") or "import"
            is_price_file = source_kind in {"import", "manual"}
            source = {
                "locator_precision": (
                    "price_file"
                    if is_price_file
                    else (ref.get("locator_precision") or "block")
                ),
                "source_kind": source_kind,
                "file_id": ref.get("file_id"),
                "file_name": (
                    ref.get("filename")
                    or ref.get("file_name")
                    or ("价格文件" if is_price_file else "投标文件")
                ),
                "page_index": ref.get("page_index") or 1,
                "raw_name": row["name"],
            }
            for extra_key in (
                "block_id",
                "block_index",
                "start_offset",
                "end_offset",
                "snippet",
                "extraction_method",
            ):
                if extra_key in ref:
                    source[extra_key] = ref[extra_key]
            company_cells[row["key"]] = _Cell(
                company_id=company_id,
                amount=float(row["unit_price"]),
                source=source,
                raw_name=row["name"],
            )
        cells_source[company_id] = company_cells
    for entry in _task_blocks(db, task) if task is not None else []:
        company_id = entry["company_id"]
        if company_id not in names or company_id in cells_source:
            continue
        items = extract_line_items(entry["blocks"])
        if items:
            cells_source[company_id] = {
                key: _Cell(
                    company_id=company_id,
                    amount=float(item.unit_price),
                    source=item.source,
                    raw_name=item.raw_name,
                )
                for key, item in items.items()
            }

    rules = _price_rules(db, task)
    identical_tolerance = float(rules.get("identical_tolerance", 0.0001))
    outlier_ratio = float(rules.get("outlier_ratio", 0.3))

    # 以「规范化项目名」为行键；展示名取第一个遇到的原名
    row_keys: dict[str, str] = {}
    for company_id in ordered_ids:
        for key, cell in cells_source.get(company_id, {}).items():
            row_keys.setdefault(key, cell.raw_name)

    rows = []
    cell_count = 0
    flagged_cells = 0
    identical_cells = 0
    for key, display_name in row_keys.items():
        cells: dict[str, _Cell] = {}
        for company_id in ordered_ids:
            cell = cells_source.get(company_id, {}).get(key)
            if cell is None or cell.amount <= 0:
                continue
            cells[company_id] = cell
        if not cells:
            continue

        amounts = [cell.amount for cell in cells.values()]
        row_median = median(amounts) if amounts else 0.0
        row_payload = {
            "key": key,
            "name": display_name,
            "peer_count": len(amounts),
            "median": round(row_median, 4) if amounts else None,
            "min": round(min(amounts), 4) if amounts else None,
            "max": round(max(amounts), 4) if amounts else None,
            "cells": [],
        }

        for company_id in ordered_ids:
            cell = cells.get(company_id)
            if cell is None:
                row_payload["cells"].append(
                    {
                        "company_id": company_id,
                        "amount": None,
                        "status": "missing",
                        "peers": [],
                        "source": None,
                        "raw_name": "",
                    }
                )
                continue
            cell_count += 1
            peers = [other.amount for other in cells.values() if other is not cell]
            status = _classify(
                cell.amount,
                peers,
                identical_tolerance=identical_tolerance,
                outlier_ratio=outlier_ratio,
            )
            if status in {"identical", "near"}:
                identical_cells += 1
            if status in {"identical", "near", "outlier"}:
                flagged_cells += 1
            row_payload["cells"].append(
                _cell_payload(cell, status=status, peers=peers)
            )
        rows.append(row_payload)

    # 有最多企业共同参与的分项排在前面：这些行的横向可比性最强
    rows.sort(key=lambda row: (-row["peer_count"], row["name"]))

    raw_companies = [
        _company_payload(db, company, task) for company in companies
    ]
    totals, metrics = _total_metrics(raw_companies, rules, control_price)
    return {
        "task": (
            {
                "id": task.id,
                "task_no": task.task_no,
                "status": task.status,
                "finished_at": task.finished_at,
            }
            if task is not None
            else None
        ),
        "control_price": control_price,
        # 总价来自任务快照：人工确认 > 自动识别，与报价清单页同口径
        "companies": totals,
        # ``totals`` 与 ``companies`` 保持一致，兼容以 totals 命名的调用方
        "totals": totals,
        "rows": rows,
        "summary": _summary_payload(
            totals,
            metrics,
            rows,
            cell_count=cell_count,
            flagged_cells=flagged_cells,
            identical_cells=identical_cells,
        ),
        "tail_distribution": _build_tail_distribution(totals, rules),
        "reason": (
            ""
            if rows
            else "未从正文识别到可比较的逐项单价。清单需要是「项目名称 + 单价」的行式表格；"
            "嵌套合并单元格或纯图片清单无法自动解析。"
        ),
    }


def _price_rules(db: Session | None, task: AnalysisTask | None) -> dict:
    """矩阵判定阈值：沿用价格维度的规则版本；尾数分布取当前生效规则。"""
    from app.analysis.thresholds import price_thresholds
    from app.services import rule_service

    thresholds = (
        (task.analysis_config or {}).get("thresholds") if task is not None else None
    )
    rules = price_thresholds(thresholds)
    tail_source = rules
    active = rule_service.active_version(db, "price") if db is not None else None
    if active is not None:
        params = dict(rule_service.default_params("price"))
        params.setdefault(
            "common_tail_values", rule_service.PRICE_PARAMS["common_tail_values"]
        )
        params.update(active.params or {})
        tail_source = price_thresholds(params)
    return {
        # 完全相同：两位小数内无差异（与逐项单价证据同一判定）
        "identical_tolerance": rules.get(
            "price_line_item_identical_tolerance", 0.0001
        ),
        # 偏离：相对同一分项的多家中位价超过该比例即提示
        "outlier_ratio": rules.get("price_matrix_outlier_ratio", 0.3),
        "close_deviation": rules.get("price_close_deviation", 0.01),
        "cv_threshold": rules.get("price_cv", 0.05),
        "special_tail": tail_source.get("special_tail", ["888", "999", "998"]),
        "common_tail_values": tail_source.get("common_tail_values", ["000", "500"]),
        "tail_concentration_min_count": tail_source.get(
            "tail_concentration_min_count", 3
        ),
    }


def _classify(
    amount: float,
    peers: list[float],
    *,
    identical_tolerance: float,
    outlier_ratio: float,
) -> str:
    """单个单元格的价格状态。

    判定顺序：相同 > 接近 > 偏离 > 同行 > 独有。相同优先，是因为「多家报出
    同一个价格」本身就是线索，即使这个价格也偏离中位价，也应该先说「一致」。
    """
    if not peers:
        return "single"
    diffs = [
        abs(amount - other) / max(abs(amount), abs(other), 1e-9) for other in peers
    ]
    if min(diffs) <= identical_tolerance:
        return "identical"
    if min(diffs) <= max(identical_tolerance, 0.001):
        return "near"
    # 偏离只有在「有至少两家其他企业可以互相印证」时才有意义：
    # 两家企业报价不同时，任何一方都会被算成偏离另一方，那不是异常而是常态，
    # 标出来只会淹没真正的线索。这里要求 peers 至少两家，并以其中位价为参照。
    if len(peers) >= 2:
        peer_median = median(peers)
        if peer_median > 0:
            deviation = abs(amount - peer_median) / peer_median
            if deviation >= outlier_ratio:
                return "outlier"
    return "peer"


def _company_payload(
    db: Session, company: Company, task: AnalysisTask | None
) -> dict:
    """企业的总价信息（与报价速览同口径：人工/导入 > 自动识别）。"""
    from app.services.quote_service import _active_authoritative_quote

    entries = (
        ((task.analysis_config or {}).get("price_snapshot") or {}).get("entries") or {}
        if task is not None
        else {}
    )
    entry = entries.get(company.id) or {}
    manual = _active_authoritative_quote(db, company.project_id, company.id)
    amount = float(manual.amount) if manual else entry.get("amount")
    return {
        "id": company.id,
        "name": company.company_name,
        "total_amount": round(float(amount), 2) if amount is not None else None,
        "source_kind": (
            manual.source_kind if manual else (entry.get("source_kind") or None)
        ),
        # 人工确认后不再提示「待确认」
        "needs_confirmation": bool(entry.get("needs_confirmation")) and not manual,
    }
