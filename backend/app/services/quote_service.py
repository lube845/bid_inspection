"""投标报价的人工导入与补录.

价格维度的自动抽取（``analysis/price.py``）依赖正文里能匹配到固定写法；一旦格式
不符，整个维度会「识别不到报价 → 没有异常」，这是验收报告里最典型的静默失效。

本服务提供两种人工权威输入：

- **批量导入**：Excel/CSV 模板，按企业名称或统一社会信用代码匹配；
- **页面补录**：单家企业单条报价。

自动抽取结果也会写入 ``price_quote`` / ``price_item``（``source_kind="auto"``），
方便清单页、矩阵与导出直接复用，同时仍固化到任务快照保证历史任务可复现。
权威优先级固定为人工导入/补录 > 自动识别：人工值存在时自动流程不会覆盖，
重跑/重试也不会把自动结果错当成人工确认。
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import datetime

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.analysis.price import parse_upper_amount
from app.models import AnalysisTask, Company, PriceItem, PriceQuote, Project, User
from app.models.base import utcnow
from app.services import audit
from app.utils.text import normalize_item_name

# 模板列：企业名称与信用代码二选一即可
TEMPLATE_HEADERS = ["企业名称", "统一社会信用代码", "投标总报价（元）", "大写金额", "备注"]

_NUMBER_CLEAN = re.compile(r"[^0-9.\-]")
_UNIT_HINT = re.compile(r"万元|千元|亿元")

# 导入时金额超过该量级视为疑似单位写错（元 vs 万元），给 warning 而不是直接拒绝
_SUSPICIOUS_AMOUNT = 1_000_000_000


class QuoteError(Exception):
    """报价相关的业务校验错误。"""


def _clean_amount(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if _UNIT_HINT.search(text):
        # "998.6 万元" 这类写法交给行级校验提示，不在数值清洗里静默换算
        return None
    cleaned = _NUMBER_CLEAN.sub("", text)
    if not cleaned or cleaned in {"-", ".", "-."}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


_SOURCE_PRIORITY = {"import": 0, "manual": 1, "auto": 2}


def _active_quotes(
    db: Session, project_id: str, company_id: str
) -> list[PriceQuote]:
    return list(
        db.scalars(
            select(PriceQuote)
            .where(
                PriceQuote.project_id == project_id,
                PriceQuote.company_id == company_id,
                PriceQuote.is_active.is_(True),
            )
            .order_by(PriceQuote.version_no.desc())
        )
    )


def _active_quote(
    db: Session, project_id: str, company_id: str
) -> PriceQuote | None:
    """当前生效报价：人工权威值优先，其次自动识别。"""
    rows = _active_quotes(db, project_id, company_id)
    if not rows:
        return None
    return min(
        rows,
        key=lambda row: (_SOURCE_PRIORITY.get(row.source_kind, 9), -row.version_no),
    )


def _active_authoritative_quote(
    db: Session, project_id: str, company_id: str
) -> PriceQuote | None:
    """只取人工导入/补录的当前报价，用于判断自动结果是否已被人工作答。"""
    rows = [
        row
        for row in _active_quotes(db, project_id, company_id)
        if row.source_kind != "auto"
    ]
    if not rows:
        return None
    return min(
        rows,
        key=lambda row: (_SOURCE_PRIORITY.get(row.source_kind, 9), -row.version_no),
    )


def _next_quote_version(db: Session, project_id: str, company_id: str) -> int:
    # 版本号要对历史（含已失效）行全局递增，避免与历史自动版本的唯一约束冲突
    current = db.scalar(
        select(func.max(PriceQuote.version_no)).where(
            PriceQuote.project_id == project_id,
            PriceQuote.company_id == company_id,
        )
    )
    return int(current or 0) + 1


def _auto_entries(db: Session, project_id: str) -> dict[str, dict]:
    """最新分析任务里自动识别到的报价（只读参考，不是人工权威值）。"""
    from app.services import task_scope

    task_id = task_scope.latest_task_id(db, project_id)
    if not task_id:
        return {}
    task = db.get(AnalysisTask, task_id)
    if task is None:
        return {}
    entries = ((task.analysis_config or {}).get("price_snapshot") or {}).get("entries") or {}
    return {
        company_id: entry
        for company_id, entry in entries.items()
        if (entry.get("source_kind") or "auto") == "auto"
    }


def list_quotes(db: Session, project: Project) -> list[dict]:
    companies = list(
        db.scalars(
            select(Company).where(
                Company.project_id == project.id, Company.deleted_at.is_(None)
            ).order_by(Company.sort_order)
        )
    )
    quotes = {
        quote.company_id: quote
        for quote in db.scalars(
            select(PriceQuote).where(
                PriceQuote.project_id == project.id,
                PriceQuote.is_active.is_(True),
                PriceQuote.source_kind != "auto",
            )
        )
    }
    # 人工报价为空时，清单页把任务快照里的自动识别值以只读形式一并展示：
    # 否则「分析已识别 4/4、清单页全部未录入」，人工无法复核自动金额。
    auto = _auto_entries(db, project.id)
    items = []
    for company in companies:
        manual = quotes.get(company.id)
        detected = auto.get(company.id)
        items.append(
            {
                "company_id": company.id,
                "company_name": company.company_name,
                "credit_code": company.credit_code,
                "quote": quote_payload(manual) if manual else None,
                "detected": (
                    {
                        "amount": float(detected.get("amount") or 0),
                        "amount_upper": detected.get("amount_upper"),
                        "raw": detected.get("raw") or "",
                        "source": detected.get("source") or {},
                        "needs_confirmation": bool(detected.get("needs_confirmation")),
                        "alternative_amounts": detected.get("alternative_amounts") or [],
                    }
                    if detected
                    else None
                ),
                # 人工报价优先；没有人工值时才以自动识别值为准
                "effective_source": (
                    "manual"
                    if manual
                    else ("auto" if detected else None)
                ),
            }
        )
    return items


def quote_payload(quote: PriceQuote) -> dict:
    return {
        "id": quote.id,
        "amount": float(quote.amount),
        "amount_upper": quote.amount_upper,
        "source_kind": quote.source_kind,
        "source_ref": quote.source_ref or {},
        "version_no": quote.version_no,
        "updated_at": quote.updated_at,
        "raw_text": quote.raw_text,
    }


def set_quote(
    db: Session,
    project: Project,
    company: Company,
    amount: float,
    *,
    amount_upper: str | None = None,
    source_kind: str = "manual",
    source_ref: dict | None = None,
    raw_text: str = "",
    actor: User | None = None,
    commit: bool = True,
) -> PriceQuote:
    """写入一条新的有效报价；旧版本保留为历史。"""
    if amount is None or amount <= 0:
        raise QuoteError("投标总报价必须大于 0")
    now = utcnow()
    for row in _active_quotes(db, project.id, company.id):
        row.is_active = False
        row.superseded_at = now
    version = _next_quote_version(db, project.id, company.id)
    quote = PriceQuote(
        project_id=project.id,
        company_id=company.id,
        amount=round(float(amount), 2),
        amount_upper=(amount_upper or "").strip() or None,
        source_kind=source_kind,
        source_ref=source_ref or {},
        raw_text=raw_text or "",
        version_no=version,
        is_active=True,
        created_by=actor.id if actor else None,
    )
    db.add(quote)
    db.flush()
    audit.log_audit(
        db,
        "price_quote.manual_entry" if source_kind == "manual" else "price_quote.import",
        "price_quote",
        quote.id,
        actor,
        {
            "company_name": company.company_name,
            "amount": float(quote.amount),
            "version_no": version,
        },
        entity_name=company.company_name,
    )
    if commit:
        db.commit()
        db.refresh(quote)
    return quote


def delete_quote(
    db: Session, project: Project, company: Company, actor: User | None = None
) -> None:
    current = _active_authoritative_quote(db, project.id, company.id)
    if current is None:
        raise QuoteError("该企业当前没有可用报价")
    current.is_active = False
    current.superseded_at = utcnow()
    audit.log_audit(
        db,
        "price_quote.delete",
        "price_quote",
        current.id,
        actor,
        {"company_name": company.company_name, "version_no": current.version_no},
        entity_name=company.company_name,
    )
    db.commit()


def save_auto_quote(
    db: Session,
    project: Project,
    company: Company,
    amount: float,
    *,
    amount_upper: str | None = None,
    source_ref: dict | None = None,
    raw_text: str = "",
    commit: bool = False,
) -> PriceQuote | None:
    """持久化自动识别到的总报价（``source_kind="auto"``）。

    - 当前已有人工导入/补录报价时直接跳过，绝不覆盖权威值；
    - 自动结果金额与来源未变化时幂等返回，不产生无意义版本；
    - 变化时旧自动版本置为失效、版本号全局递增；自动写入不记人工操作审计。
    """
    if amount is None or float(amount) <= 0:
        return None
    active = _active_quotes(db, project.id, company.id)
    if any(row.source_kind != "auto" for row in active):
        return None
    rounded = round(float(amount), 2)
    upper = (amount_upper or "").strip() or None
    ref = source_ref or {}
    raw = raw_text or ""
    existing = [row for row in active if row.source_kind == "auto"]
    if len(existing) == 1:
        row = existing[0]
        if (
            abs(float(row.amount) - rounded) <= 0.005
            and (row.amount_upper or None) == upper
            and (row.raw_text or "") == raw
            and (row.source_ref or {}) == ref
        ):
            return row
    now = utcnow()
    for row in active:
        row.is_active = False
        row.superseded_at = now
    quote = PriceQuote(
        project_id=project.id,
        company_id=company.id,
        amount=rounded,
        amount_upper=upper,
        source_kind="auto",
        source_ref=ref,
        raw_text=raw,
        version_no=_next_quote_version(db, project.id, company.id),
        is_active=True,
        created_by=None,
    )
    db.add(quote)
    db.flush()
    if commit:
        db.commit()
        db.refresh(quote)
    return quote


# ---------------------------------------------------------------- 导入


def build_template() -> bytes:
    """生成报价导入模板（xlsx）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "报价单"
    ws.append(TEMPLATE_HEADERS)
    ws.append(["示例科技有限公司", "91110000XXXXXXXXXX", 10000000, "壹仟万元整", "示例行，可删除"])
    for index, width in enumerate([32, 24, 20, 28, 24], start=1):
        ws.column_dimensions[chr(64 + index)].width = width
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _read_rows(filename: str, data: bytes) -> list[list]:
    suffix = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if suffix in {"xlsx", "xlsm"}:
        try:
            wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            ws = wb.active
            return [list(row) for row in ws.iter_rows(values_only=True)]
        except (
            zipfile.BadZipFile,
            InvalidFileException,
            KeyError,
            ValueError,
            OSError,
        ) as exc:
            raise QuoteError(
                "无法读取 Excel 文件，请确认文件未损坏且为有效的 .xlsx 格式"
            ) from exc
    if suffix == "csv":
        text = None
        for encoding in ("utf-8-sig", "gb18030", "utf-8"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise QuoteError("CSV 文件编码无法识别，请另存为 UTF-8 或 xlsx")
        return [row for row in csv.reader(io.StringIO(text))]
    raise QuoteError("仅支持 .xlsx / .csv 格式的报价单")


def import_quotes(
    db: Session,
    project: Project,
    filename: str,
    data: bytes,
    actor: User | None = None,
    *,
    dry_run: bool = True,
) -> dict:
    """解析报价单。

    ``dry_run=True`` 只返回预览与逐行校验结果；前端确认后以 ``dry_run=False``
    提交。这样可以避免一次错表把整批报价写脏。
    """
    rows = _read_rows(filename, data)
    if not rows:
        raise QuoteError("报价单内容为空")
    header = [str(cell or "").strip() for cell in rows[0]]
    if "企业名称" not in header and "统一社会信用代码" not in header:
        raise QuoteError("表头缺少「企业名称」或「统一社会信用代码」列")
    columns = {name: index for index, name in enumerate(header) if name}

    companies = list(
        db.scalars(
            select(Company).where(
                Company.project_id == project.id, Company.deleted_at.is_(None)
            )
        )
    )
    by_name = {company.company_name.strip(): company for company in companies}
    by_code = {
        company.credit_code.strip(): company
        for company in companies
        if company.credit_code and company.credit_code.strip()
    }

    seen: set[str] = set()
    parsed: list[dict] = []
    errors: list[dict] = []
    warnings: list[dict] = []
    batch_id = datetime.now().strftime("%Y%m%d%H%M%S")

    for offset, row in enumerate(rows[1:], start=2):
        if not any(str(cell or "").strip() for cell in row):
            continue

        def cell(name: str) -> str:
            index = columns.get(name)
            if index is None or index >= len(row):
                return ""
            return str(row[index] or "").strip()

        name = cell("企业名称")
        code = cell("统一社会信用代码")
        raw_amount = cell("投标总报价（元）")
        amount_upper = cell("大写金额")
        remark = cell("备注")

        company = by_name.get(name) if name else None
        if company is None and code:
            company = by_code.get(code)
        if company is None:
            errors.append(
                {"row": offset, "field": "company", "message": f"未找到企业：{name or code or '（空）'}"}
            )
            continue
        if company.id in seen:
            errors.append(
                {"row": offset, "field": "company", "message": f"企业「{company.company_name}」在文件中重复出现"}
            )
            continue

        amount = _clean_amount(raw_amount)
        if amount is None:
            errors.append(
                {"row": offset, "field": "amount", "message": "投标总报价无法解析，请填写纯数字金额（单位：元）"}
            )
            continue
        if amount <= 0:
            errors.append({"row": offset, "field": "amount", "message": "投标总报价必须大于 0"})
            continue
        if amount >= _SUSPICIOUS_AMOUNT:
            warnings.append(
                {
                    "row": offset,
                    "field": "amount",
                    "message": f"金额 {amount:,.2f} 元偏大，请确认是否误填为万元",
                }
            )
        if amount_upper:
            parsed_upper = parse_upper_amount(amount_upper)
            if parsed_upper is None:
                warnings.append(
                    {"row": offset, "field": "amount_upper", "message": "大写金额无法解析，已按数字金额处理"}
                )
            elif abs(parsed_upper - amount) > 0.01:
                errors.append(
                    {
                        "row": offset,
                        "field": "amount_upper",
                        "message": f"大小写金额不一致：数字 {amount:,.2f} 元，大写解析为 {parsed_upper:,.2f} 元",
                    }
                )
                continue

        seen.add(company.id)
        parsed.append(
            {
                "row": offset,
                "company_id": company.id,
                "company_name": company.company_name,
                "amount": amount,
                "amount_upper": amount_upper or None,
                "raw_text": remark,
            }
        )

    matched_ids = {item["company_id"] for item in parsed}
    unmatched_companies = [
        company.company_name
        for company in companies
        if company.participate_analysis and company.id not in matched_ids
    ]
    if unmatched_companies:
        warnings.append(
            {
                "row": 0,
                "field": "company",
                "message": "以下企业未出现在报价单中：" + "、".join(unmatched_companies[:10]),
            }
        )

    result = {
        "batch_id": batch_id,
        "dry_run": dry_run,
        "rows": parsed,
        "errors": errors,
        "warnings": warnings,
        "summary": {
            "total": len(parsed),
            "error_count": len(errors),
            "warning_count": len(warnings),
            "matched_companies": len(matched_ids),
        },
    }
    if dry_run or errors:
        return result

    for item in parsed:
        company = db.get(Company, item["company_id"])
        set_quote(
            db,
            project,
            company,
            item["amount"],
            amount_upper=item["amount_upper"],
            source_kind="import",
            source_ref={"batch_id": batch_id, "row": item["row"], "file": filename},
            raw_text=item["raw_text"],
            actor=actor,
            commit=False,
        )
    db.commit()
    return result


# --------------------------------------------------------------------------- 清单分项单价


def _active_items(db: Session, project_id: str, company_id: str) -> list[PriceItem]:
    return list(
        db.scalars(
            select(PriceItem).where(
                PriceItem.project_id == project_id,
                PriceItem.company_id == company_id,
                PriceItem.is_active.is_(True),
            )
        )
    )


def _normalize_price_item_entries(
    items: list[dict], default_source_ref: dict | None
) -> list[dict]:
    """清洗清单分项入参，保留行级来源与合价（PriceItem 无独立合价列）。"""
    normalized: list[dict] = []
    for entry in items:
        name = str(entry.get("name") or "").strip()
        price = entry.get("unit_price")
        if not name or price is None or float(price) <= 0:
            continue
        key = str(entry.get("key") or normalize_item_name(name))
        if len(key) < 2:
            continue
        ref = dict(default_source_ref or {})
        if isinstance(entry.get("source_ref"), dict):
            ref.update(entry["source_ref"])
        line_total = entry.get("line_total")
        if line_total not in (None, ""):
            try:
                line_total_value = round(float(line_total), 4)
            except (TypeError, ValueError):
                line_total_value = None
            if line_total_value is not None:
                ref["line_total"] = line_total_value
        else:
            line_total_value = ref.get("line_total")
        quantity = entry.get("quantity")
        quantity_value = None
        if quantity not in (None, ""):
            try:
                quantity_value = round(float(quantity), 4)
            except (TypeError, ValueError):
                quantity_value = None
        normalized.append(
            {
                "key": key,
                "name": name,
                "unit_price": round(float(price), 4),
                "unit": str(entry.get("unit") or "").strip() or None,
                "quantity": quantity_value,
                "line_total": line_total_value,
                "source_ref": ref,
            }
        )
    return normalized


def _json_signature(value) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )


def _price_item_signature(
    key: str,
    name: str,
    unit_price: float,
    unit: str | None,
    quantity: float | None,
    source_ref: dict,
) -> tuple:
    return (
        key,
        name,
        round(float(unit_price), 4),
        unit or None,
        round(float(quantity), 4) if quantity is not None else None,
        _json_signature(source_ref or {}),
    )


def _next_item_version(db: Session, project_id: str, company_id: str) -> int:
    current = db.scalar(
        select(func.max(PriceItem.version_no)).where(
            PriceItem.project_id == project_id,
            PriceItem.company_id == company_id,
        )
    )
    return int(current or 0) + 1


def set_price_items(
    db: Session,
    project: Project,
    company: Company,
    items: list[dict],
    *,
    source_kind: str = "import",
    source_ref: dict | None = None,
    actor: User | None = None,
    commit: bool = True,
) -> list[PriceItem]:
    """用一批分项单价替换该企业当前有效的清单。

    ``items`` 里每项需含 ``name`` 与 ``unit_price``，可选 ``unit`` / ``quantity`` /
    ``line_total`` / 行级 ``source_ref``。旧版本置为无效并保留（追加式，与报价
    总价一致），新版本号在全部历史版本之后递增。

    整表替换而不是逐项合并：同一份 Excel 重传应得到与文件完全一致的清单，
    残留的旧分项会污染矩阵的「同项对齐」。
    """
    if not items:
        return []
    normalized = _normalize_price_item_entries(items, source_ref)
    now = utcnow()
    for item in _active_items(db, project.id, company.id):
        item.is_active = False
        item.superseded_at = now
    db.flush()
    next_version = _next_item_version(db, project.id, company.id)

    created: list[PriceItem] = []
    for entry in normalized:
        created.append(
            PriceItem(
                project_id=project.id,
                company_id=company.id,
                item_key=entry["key"],
                item_name=entry["name"],
                unit_price=entry["unit_price"],
                unit=entry["unit"],
                quantity=entry["quantity"],
                source_kind=source_kind,
                source_ref=entry["source_ref"],
                version_no=next_version,
                is_active=True,
            )
        )
    db.add_all(created)
    db.flush()
    audit.log_audit(
        db,
        "price_item.import" if source_kind == "import" else "price_item.manual_entry",
        "price_item",
        company.id,
        actor,
        {
            "company_name": company.company_name,
            "count": len(created),
            "version_no": next_version,
            "source_kind": source_kind,
        },
        entity_name=company.company_name,
    )
    if commit:
        db.commit()
    return created


def save_auto_price_items(
    db: Session,
    project: Project,
    company: Company,
    items: list[dict],
    *,
    source_ref: dict | None = None,
    commit: bool = False,
) -> list[PriceItem]:
    """持久化正文/OCR 自动识别到的清单分项（``source_kind="auto"``）。

    与 :func:`save_auto_quote` 同一套优先级：已有人工导入/补录分项时跳过；
    自动结果未变化时幂等返回；变化时追加新版本并使旧自动版本失效。
    """
    if not items:
        return []
    active = _active_items(db, project.id, company.id)
    if any(row.source_kind != "auto" for row in active):
        return []
    normalized = _normalize_price_item_entries(items, source_ref)
    if not normalized:
        return []
    existing = sorted(
        (row for row in active if row.source_kind == "auto"),
        key=lambda row: row.item_key,
    )
    target_signatures = sorted(
        _price_item_signature(
            entry["key"],
            entry["name"],
            entry["unit_price"],
            entry["unit"],
            entry["quantity"],
            entry["source_ref"],
        )
        for entry in normalized
    )
    existing_signatures = sorted(
        _price_item_signature(
            row.item_key,
            row.item_name,
            float(row.unit_price),
            row.unit,
            float(row.quantity) if row.quantity is not None else None,
            row.source_ref or {},
        )
        for row in existing
    )
    if existing and existing_signatures == target_signatures:
        return existing

    now = utcnow()
    for row in active:
        row.is_active = False
        row.superseded_at = now
    db.flush()
    next_version = _next_item_version(db, project.id, company.id)
    created: list[PriceItem] = []
    for entry in normalized:
        created.append(
            PriceItem(
                project_id=project.id,
                company_id=company.id,
                item_key=entry["key"],
                item_name=entry["name"],
                unit_price=entry["unit_price"],
                unit=entry["unit"],
                quantity=entry["quantity"],
                source_kind="auto",
                source_ref=entry["source_ref"],
                version_no=next_version,
                is_active=True,
            )
        )
    db.add_all(created)
    db.flush()
    if commit:
        db.commit()
    return created


def list_price_items(db: Session, project: Project) -> dict[str, list[dict]]:
    """按企业汇总当前有效的分项单价（`{company_id: [...]}`）。

    同一家企业若同时存在多档来源（如自动识别后又有价格 Excel），只返回优先级
    最高的那一档：``import`` > ``manual`` > ``auto``。
    """
    rows = list(
        db.scalars(
            select(PriceItem)
            .where(
                PriceItem.project_id == project.id,
                PriceItem.is_active.is_(True),
            )
            .order_by(PriceItem.item_key)
        )
    )
    by_company: dict[str, list[PriceItem]] = {}
    for row in rows:
        by_company.setdefault(row.company_id, []).append(row)
    result: dict[str, list[dict]] = {}
    for company_id, company_rows in by_company.items():
        best_priority = min(
            _SOURCE_PRIORITY.get(row.source_kind, 9) for row in company_rows
        )
        selected = sorted(
            (
                row
                for row in company_rows
                if _SOURCE_PRIORITY.get(row.source_kind, 9) == best_priority
            ),
            key=lambda row: row.item_key,
        )
        result[company_id] = [
            {
                "id": row.id,
                "key": row.item_key,
                "name": row.item_name,
                "unit_price": float(row.unit_price),
                "unit": row.unit,
                "quantity": float(row.quantity) if row.quantity is not None else None,
                "line_total": (
                    float((row.source_ref or {}).get("line_total"))
                    if (row.source_ref or {}).get("line_total") not in (None, "")
                    else None
                ),
                "source_kind": row.source_kind,
                "source_ref": row.source_ref or {},
                "version_no": row.version_no,
            }
            for row in selected
        ]
    return result
