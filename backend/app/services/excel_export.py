from __future__ import annotations

import re
from collections import Counter, defaultdict
from io import BytesIO

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    ComparisonEvidence,
    ComparisonPair,
    PriceQuote,
    Project,
)
from app.models.enums import EvidenceType
from app.services import staleness

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python 3.9+ 自带
    ZoneInfo = None  # type: ignore[assignment]


_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def clean_excel_text(value, limit: int = 32000):
    """清洗 Excel 不接受的 XML 控制字符，并按单元格上限截断。"""
    if not isinstance(value, str):
        return value
    clean = _ILLEGAL_XML.sub("", value)
    return clean if len(clean) <= limit else clean[:limit] + "…（原文过长，已截断）"


def safe_excel_cell(value):
    """防止文本被 Excel 当作公式执行（公式注入防护）。"""
    if isinstance(value, str) and value[:1] in {"=", "+", "-", "@"}:
        return "'" + value
    return value


def _display_tz():
    """报告里的时间统一换算到配置的展示时区。

    数据库存的是 UTC，页面按浏览器本地时间显示；Excel 在服务端生成，
    若不换算，同一条记录在页面与报告里会相差 8 小时（QA 首轮第 6 条）。
    """
    from app.core.config import settings

    name = getattr(settings, "display_timezone", None) or "Asia/Shanghai"
    if ZoneInfo is None:  # pragma: no cover
        return None
    try:
        return ZoneInfo(name)
    except Exception:  # pragma: no cover - 时区库缺失时退回 UTC
        return None


def _format_display_time(value):
    """UTC datetime → 「YYYY-MM-DD HH:MM」本地时间字符串。"""
    if value is None:
        return ""
    if value.tzinfo is None:
        from datetime import timezone

        value = value.replace(tzinfo=timezone.utc)
    tz = _display_tz()
    if tz is not None:
        value = value.astimezone(tz)
    return value.strftime("%Y-%m-%d %H:%M")


def _forensics_detail(evidence: ComparisonEvidence, data: dict) -> str:
    """把不同子类型的取证证据压成一行摘要文本，供 Excel 取证表展示。"""
    subtype = evidence.evidence_subtype
    if subtype == "identical_file":
        return f"SHA-256 {data.get('file_hash', '')}"
    if subtype == "structure_similarity":
        comparison = data.get("comparison") or {}
        parts = []
        if comparison.get("title_hit"):
            parts.append(f"标题 {comparison.get('title_common', 0)} 个同序")
        if comparison.get("table_hit"):
            parts.append(f"表格 {comparison.get('table_pairs', 0)} 张同构")
        if comparison.get("image_hit"):
            parts.append(f"图片 {comparison.get('image_run', 0)} 张同序")
        return "；".join(parts) or "—"
    if subtype == "shared_anomaly":
        return f"{data.get('term', '')} → 应为「{data.get('correction', '')}」"
    if subtype == "shared_image":
        return (
            f"匹配 {data.get('match_count', 0)} 张图片，"
            f"其中完全相同 {data.get('identical_count', 0)} 张"
        )
    if subtype == "shared_rsid":
        return (
            f"共同修订标识 {data.get('shared_count', 0)} 个，"
            f"真实编辑痕迹 {data.get('shared_trace_count', 0)} 个"
        )
    if subtype == "shared_contact":
        return f"{data.get('value', '')}"
    if subtype == "unusual_duration_match":
        return f"工期 {data.get('value', '')}"
    if subtype == "role_roster_match":
        roster = data.get("roster") or {}
        return "；".join(f"{role}={name}" for role, name in roster.items())
    # shared_metadata 与兜底：列出共同字段
    labels = data.get("shared_field_labels") or {}
    shared = data.get("shared_fields") or {}
    return "；".join(f"{labels.get(key, key)}={value}" for key, value in shared.items())



def _control_price_note(amount, control_price) -> str:
    """价格异常分析表备注：体现控制价与超/未超控制价状态。"""
    if control_price is None or amount in (None, ""):
        return ""
    try:
        numeric = float(amount)
    except (TypeError, ValueError):
        return ""
    diff = numeric - control_price
    rate = (diff / control_price) if control_price > 0 else None
    if diff > 0.005:
        suffix = f"，上浮 {rate * 100:.2f}%" if rate is not None else ""
        return f"控制价 {control_price:,.2f} 元，超控制价 {diff:,.2f} 元{suffix}"
    if diff < -0.005:
        suffix = f"，下浮 {abs(rate) * 100:.2f}%" if rate is not None else ""
        return f"控制价 {control_price:,.2f} 元，未超控制价（低于 {abs(diff):,.2f} 元）{suffix}"
    return f"控制价 {control_price:,.2f} 元，等于控制价"


def export_excel(
    db: Session,
    project: Project,
    task_id: str | None = None,
    pair_id: str | None = None,
) -> tuple[bytes, str]:
    import re

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter, quote_sheetname
    from openpyxl.worksheet.hyperlink import Hyperlink

    # 与统一外观层共享文案与查询入口；延迟导入避免模块级循环依赖。
    from app.services.results_service import (
        QUOTE_SOURCE_LABELS,
        REVIEW_LABELS,
        RISK_LABELS,
        SUBTYPE_LABELS,
        TYPE_LABELS,
        _snapshot_names,
        evidence_codes,
        get_task,
    )

    # Excel 单元格/工作表名限制。PDF/Word 提取的原文可能包含 XML 不接受的控制字符，
    # 不清理会让整个导出以 500 失败。
    cell_max = 32000
    sheet_name_max = 31
    illegal = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
    bad_sheet = re.compile(r"[:\\/?*\[\]']")

    def clip(value):
        if not isinstance(value, str):
            return value
        clean = illegal.sub("", value)
        return clean if len(clean) <= cell_max else clean[:cell_max] + "…（原文过长，已截断）"

    def page_label(start, end):
        if not start:
            return "页码未知"
        return f"第 {start}–{end} 页" if end and end != start else f"第 {start} 页"

    def text_note(data: dict) -> str:
        if data.get("excluded_by_tender"):
            return "招标文件公共内容，不计入相似度"
        if data.get("excluded_by_template"):
            return "模板化重复文本，不计入相似度"
        if data.get("low_information"):
            return "模板化重复文本，不计入相似度"
        if float(data.get("public_ratio") or 0) > 0:
            return f"其中 {float(data.get('public_ratio') or 0):.0%} 出自招标文件，已按比例扣减"
        return ""

    target_pair = None
    if pair_id:
        target_pair = db.get(ComparisonPair, pair_id)
        if target_pair is None:
            raise ValueError("企业组合不存在")
        task_id = target_pair.analysis_task_id

    task = get_task(db, project.id, task_id, finished_only=True)
    if task is None:
        raise ValueError("项目还没有可导出的分析结果")
    # 过期结果可以只读查看，但不允许作为正式材料导出
    stale_reasons = staleness.stale_reasons(db, task)
    if stale_reasons:
        raise ValueError(
            "本次比对结果已过期，请重新比对后再导出（" + "；".join(stale_reasons) + "）"
        )

    names = _snapshot_names(task)
    pairs = list(
        db.scalars(
            select(ComparisonPair)
            .where(ComparisonPair.analysis_task_id == task.id)
            .order_by(ComparisonPair.created_at)
        )
    )
    evidences = list(
        db.scalars(
            select(ComparisonEvidence)
            .where(
                ComparisonEvidence.analysis_task_id == task.id,
                ComparisonEvidence.is_current.is_(True),
            )
            .order_by(ComparisonEvidence.created_at)
        )
    )
    if target_pair is not None:
        # 单个企业组合导出：只保留该组合的证据，以及同时涉及两家企业的价格异常证据
        wanted = {target_pair.company_a_id, target_pair.company_b_id}
        pairs = [pair for pair in pairs if pair.id == target_pair.id]
        evidences = [
            evidence
            for evidence in evidences
            if evidence.comparison_pair_id == target_pair.id
            or (
                evidence.evidence_type == EvidenceType.PRICE.value
                and wanted <= {p.company_id for p in evidence.participants}
            )
        ]
    price_evidences = [e for e in evidences if e.evidence_type == EvidenceType.PRICE.value]
    counts: dict[str, Counter] = defaultdict(Counter)
    for evidence in evidences:
        if evidence.comparison_pair_id:
            counts[evidence.comparison_pair_id][evidence.evidence_type] += 1

    used_sheet_names = {
        "投标人比对概览",
        "文本雷同汇总表",
        "人员姓名重复表",
        "报价汇总表",
        "价格异常分析表",
        "逐项单价对比表",
        "文件取证表",
        "审核记录表",
    }

    def pair_sheet_name(pair: ComparisonPair) -> str:
        base = illegal.sub(
            "",
            f"{names.get(pair.company_a_id, '')} × {names.get(pair.company_b_id, '')} 文本明细",
        )
        base = bad_sheet.sub("_", base).strip("'").strip() or "组合文本明细"
        candidate = base[:sheet_name_max]
        suffix = 2
        while candidate.casefold() in {name.casefold() for name in used_sheet_names}:
            tail = f" ({suffix})"
            candidate = base[: sheet_name_max - len(tail)] + tail
            suffix += 1
        used_sheet_names.add(candidate)
        return candidate

    pair_sheets = {pair.id: pair_sheet_name(pair) for pair in pairs}

    # 全系统统一的证据编号：报告里的编号必须能直接在详情弹窗查到同一条证据
    codes = evidence_codes(db, evidences)

    def reviewer_summary(evidence: ComparisonEvidence) -> str:
        records = sorted(
            evidence.review_records, key=lambda r: r.created_at or evidence.created_at
        )
        if not records:
            return ""
        last = records[-1]
        return f"{last.reviewer_name}（{REVIEW_LABELS.get(last.new_status, last.new_status)}）"

    def reviewed_at(evidence: ComparisonEvidence) -> str:
        if not evidence.review_records:
            return ""
        last = max(evidence.review_records, key=lambda r: r.created_at or evidence.created_at)
        return _format_display_time(last.created_at)

    def review_comment(evidence: ComparisonEvidence) -> str:
        return "; ".join(
            f"{r.reviewer_name}：{r.comment}" for r in evidence.review_records if r.comment
        )

    def _page_value(source: dict):
        printed = source.get("printed_page_number")
        if printed not in (None, ""):
            return printed
        start = source.get("page_start") or source.get("page_index")
        end = source.get("page_end") or source.get("page_index")
        if start and end and end != start:
            return f"{start}-{end}"
        return start

    def source_location(source: dict | None) -> str:
        """把来源渲染成可读的「文件 · 第 N 页 · 章节/工作表」，缺失时明确写「未记录」。"""
        if not source:
            return "未记录"
        file_name = source.get("file_name") or ""
        page = _page_value(source)
        sheet = source.get("sheet_name")
        if sheet and page not in (None, ""):
            location = f"Sheet: {sheet} · 第{page}页"
        elif sheet:
            location = f"Sheet: {sheet}"
        elif page not in (None, ""):
            location = f"第{page}页"
        else:
            location = ""
        if file_name and location:
            location = f"{file_name} {location}"
        elif file_name:
            location = file_name
        section_path = source.get("section_path")
        if section_path:
            location = f"{location} · {section_path}" if location else str(section_path)
        return location or "未记录"

    def source_page_location(source: dict | None) -> str:
        """Excel 文本表的位置列：页码 + 章节路径 / 工作表名。"""
        if not source:
            return ""
        page = _page_value(source)
        sheet = source.get("sheet_name")
        if sheet and page not in (None, ""):
            location = f"Sheet: {sheet} · 第{page}页"
        elif page not in (None, ""):
            location = f"第{page}页"
        else:
            location = ""
        section_path = source.get("section_path")
        if section_path:
            location = f"{location} · {section_path}" if location else str(section_path)
        return location

    def evidence_source_text(evidence: ComparisonEvidence) -> str:
        if evidence.evidence_type == EvidenceType.PRICE.value:
            data = evidence.evidence_data or {}
            parts = [
                source_location(quote.get("source"))
                for quote in (data.get("quotes") or [])
                if quote.get("source")
            ]
            if parts:
                return "；".join(dict.fromkeys(parts))
            return "人工录入 / 未记录页码"
        return (
            f"A：{source_location(evidence.source_a)}；"
            f"B：{source_location(evidence.source_b)}"
        )

    wb = Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="2F5597")
    wrap = Alignment(wrap_text=True, vertical="top")

    def safe_cell(value):
        # 防止文本被 Excel 当作公式执行
        if isinstance(value, str) and value[:1] in {"=", "+", "-", "@"}:
            return "'" + value
        return value

    def write_sheet(ws, headers, rows, widths):
        ws.append([clip(header) for header in headers])
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for row in rows:
            # 先清洗控制字符/截断，再套公式防护：避免「\x00=...」清洗后变成公式。
            ws.append([safe_cell(clip(value)) for value in row])
        for index, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(index)].width = width
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = wrap

    control_price = (
        float(project.control_price) if project.control_price is not None else None
    )

    # 1. 投标人比对概览
    ws = wb.active
    ws.title = "投标人比对概览"
    overview_ws = ws
    overview_rows = []
    for index, pair in enumerate(pairs, start=1):
        # 与概览接口同口径：项目级价格规则 + 组合级逐项单价雷同
        price_count = (
            sum(
                1
                for evidence in price_evidences
                if {pair.company_a_id, pair.company_b_id}
                <= {p.company_id for p in evidence.participants}
            )
            + counts[pair.id][EvidenceType.PRICE.value]
        )
        overview_rows.append(
            [
                index,
                names.get(pair.company_a_id, ""),
                names.get(pair.company_b_id, ""),
                pair.weighted_similarity,
                pair.max_similarity,
                pair.matched_chars,
                counts[pair.id][EvidenceType.TEXT.value],
                counts[pair.id][EvidenceType.PERSONNEL.value],
                price_count,
                counts[pair.id][EvidenceType.FILE.value],
                counts[pair.id][EvidenceType.METADATA.value],
                RISK_LABELS.get(pair.text_risk, pair.text_risk),
                RISK_LABELS.get(pair.personnel_risk, pair.personnel_risk),
                RISK_LABELS.get(pair.price_risk, pair.price_risk),
                RISK_LABELS.get(pair.forensic_risk, pair.forensic_risk),
                RISK_LABELS.get(pair.overall_risk, pair.overall_risk),
                "已完成" if pair.status == "completed" else pair.status,
            ]
        )
    write_sheet(
        ws,
        [
            "序号",
            "企业A",
            "企业B",
            "加权相似度",
            "最高相似度",
            "相似字符",
            "文本证据数",
            "人员重复数",
            "价格异常规则数",
            "文件指纹数",
            "元数据证据数",
            "文本风险",
            "人员风险",
            "价格风险",
            "取证风险",
            "综合风险",
            "状态",
        ],
        overview_rows,
        [8, 26, 26, 12, 12, 12, 12, 12, 16, 12, 14, 10, 10, 10, 10, 12, 10],
    )
    link_font = Font(color="0563C1", underline="single", bold=True)
    for row_index, pair in enumerate(pairs, start=2):
        ws.cell(row=row_index, column=4).number_format = "0.0%"
        ws.cell(row=row_index, column=5).number_format = "0.0%"
        # 公司名跳转到该组合的文本明细表。必须用 location（工作簿内部链接），
        # 不能用 "#Sheet!A1" 的 target，否则会被写成外部链接。
        sheet_name = pair_sheets[pair.id]
        for column in (2, 3):
            cell = ws.cell(row=row_index, column=column)
            cell.hyperlink = Hyperlink(
                ref=cell.coordinate, location=f"{quote_sheetname(sheet_name)}!A1"
            )
            cell.font = link_font
    if pairs:
        hint = ws.cell(row=len(pairs) + 3, column=1)
        hint.value = "提示：点击「企业A / 企业B」可跳转到该组合的文本比对明细表"
        hint.font = Font(color="666666", size=10)
    control_row = (len(pairs) + 5) if pairs else 3
    control_label = overview_ws.cell(row=control_row, column=1, value="招标控制价（元）")
    control_label.font = Font(bold=True)
    control_value = overview_ws.cell(
        row=control_row,
        column=2,
        value=control_price if control_price is not None else "未设置",
    )
    if control_price is not None:
        control_value.number_format = "#,##0.00"

    # 2. 文本雷同汇总表
    ws = wb.create_sheet("文本雷同汇总表")
    text_rows = []
    text_evidences = [e for e in evidences if e.evidence_type == EvidenceType.TEXT.value]
    for index, evidence in enumerate(text_evidences, start=1):
        data = evidence.evidence_data
        source_a, source_b = evidence.source_a or {}, evidence.source_b or {}
        text_rows.append(
            [
                index,
                codes.get(evidence.id, ""),
                data.get("matched_text", ""),
                source_a.get("company_name", ""),
                source_a.get("file_name", ""),
                source_page_location(source_a),
                source_b.get("company_name", ""),
                source_b.get("file_name", ""),
                source_page_location(source_b),
                data.get("matched_chars", 0),
                data.get("local_similarity_percent", data.get("similarity_percent", 0)),
                data.get("chunk_similarity", 0) * 100,
                data.get("matched_chars", 0),
                data.get("effective_chars", 0),
                "是" if data.get("excluded_by_tender") else "否",
                "是" if data.get("excluded_by_template") or data.get("low_information") else "否",
                REVIEW_LABELS.get(evidence.review_status, evidence.review_status),
                reviewer_summary(evidence),
                reviewed_at(evidence),
                review_comment(evidence),
            ]
        )
    write_sheet(
        ws,
        [
            "序号",
            "证据编号",
            "雷同内容",
            "企业A",
            "企业A文件",
            "企业A页码",
            "企业B",
            "企业B文件",
            "企业B页码",
            "雷同字数",
            "局部一致度(%)",
            "分块相似度(%)",
            "相似字符",
            "有效字数",
            "公共内容排除",
            "共同模板",
            "审核状态",
            "审核人",
            "审核时间",
            "审核说明",
        ],
        text_rows,
        [8, 26, 60, 22, 20, 10, 22, 20, 10, 10, 14, 14, 10, 10, 12, 12, 16, 16, 18, 40],
    )

    # 3. 人员姓名重复表
    ws = wb.create_sheet("人员姓名重复表")
    person_rows = []
    for index, evidence in enumerate(
        [e for e in evidences if e.evidence_type == EvidenceType.PERSONNEL.value], start=1
    ):
        data = evidence.evidence_data
        occurrences = (data.get("occurrences_a") or []) + (data.get("occurrences_b") or [])
        name = data.get("name") or f"{data.get('name_a', '')}/{data.get('name_b', '')}"
        companies = "、".join(dict.fromkeys(o.get("company_name", "") for o in occurrences))
        files = "、".join(dict.fromkeys(o.get("file_name", "") for o in occurrences))
        pages = "、".join(
            dict.fromkeys(
                f"{o.get('file_name', '')} 第{o.get('page_index', '')}页"
                + (f" · {o.get('section_path')}" if o.get("section_path") else "")
                for o in occurrences
            )
        )
        roles = "、".join(sorted({o.get("role", "") for o in occurrences}))
        person_rows.append(
            [
                index,
                codes.get(evidence.id, ""),
                name,
                companies,
                roles,
                files,
                pages,
                len(occurrences),
                data.get("identity_info", ""),
                REVIEW_LABELS.get(evidence.review_status, evidence.review_status),
                reviewer_summary(evidence),
                reviewed_at(evidence),
                review_comment(evidence),
                data.get("note", ""),
            ]
        )
    write_sheet(
        ws,
        [
            "序号",
            "证据编号",
            "重复姓名",
            "涉及企业",
            "对应岗位",
            "对应文件",
            "对应页码",
            "出现次数",
            "身份辅助信息",
            "审核状态",
            "审核人",
            "审核时间",
            "审核说明",
            "备注",
        ],
        person_rows,
        [8, 26, 14, 30, 20, 30, 34, 10, 20, 16, 16, 18, 40, 40],
    )

    # 3.5 报价汇总表：不论是否触发价格异常，都列出全部参与企业的报价与来源。
    # 只有「价格异常分析表」时，没有异常就只剩表头，自动识别的金额、页码
    # 与覆盖情况都无从复核（QA：覆盖 4/4 却静默报错价，无法被发现）。
    quote_entries = ((task.analysis_config or {}).get("price_snapshot") or {}).get("entries") or {}
    # 当前有效的人工报价：用于判断自动识别的「待确认」是否已经被人工作答，
    # 避免页面已改人工报价、导出仍标「待确认」的前后不一致。
    manual_quotes = {
        quote.company_id: quote
        for quote in db.scalars(
            select(PriceQuote).where(
                PriceQuote.project_id == project.id,
                PriceQuote.is_active.is_(True),
                PriceQuote.source_kind != "auto",
            )
        )
    }
    quote_rows = []
    for company in (task.company_snapshot or {}).get("companies", []):
        company_id = company.get("company_id")
        entry = quote_entries.get(company_id) or {}
        amount = entry.get("amount")
        source = entry.get("source") or {}
        origin = entry.get("source_kind") or "auto"
        manual = manual_quotes.get(company_id)
        # 人工报价等于任务快照里的金额时，待确认项视为已确认
        confirmed_manually = bool(
            manual is not None
            and amount is not None
            and abs(float(manual.amount) - float(amount)) <= 0.01
        )
        quote_rows.append(
            [
                len(quote_rows) + 1,
                company.get("company_name", ""),
                round(float(amount), 2) if amount is not None else "",
                entry.get("amount_upper") or "",
                QUOTE_SOURCE_LABELS.get(origin, origin),
                source_location(source) if source.get("file_name") else ("人工录入" if origin in {"manual", "import"} else "未记录"),
                entry.get("raw") or "",
                "是" if entry.get("needs_confirmation") and not confirmed_manually else "否",
                "、".join(
                    f"{float(value):,.2f}" for value in (entry.get("alternative_amounts") or [])
                ),
            ]
        )
    write_sheet(
        wb.create_sheet("报价汇总表"),
        [
            "序号",
            "投标人名称",
            "投标总报价（元）",
            "大写金额",
            "来源",
            "原文位置",
            "识别原文",
            "是否待确认",
            "候选金额",
        ],
        quote_rows,
        [8, 28, 18, 30, 12, 28, 44, 12, 30],
    )
    if control_price is not None and quote_rows:
        status_row = control_row + 2
        for column, title in enumerate(
            ["投标人名称", "投标总报价（元）", "控制价差额（元）", "是否超控制价"],
            start=1,
        ):
            cell = overview_ws.cell(
                row=status_row, column=column, value=safe_cell(clip(title))
            )
            cell.font = Font(bold=True)
        row_offset = 0
        for row in quote_rows:
            amount = row[2]
            if amount in (None, ""):
                continue
            row_offset += 1
            numeric = float(amount)
            diff = numeric - control_price
            cells = [
                ("control_company", row[1]),
                ("control_amount", numeric),
                ("control_diff", diff),
                ("control_over", "是" if diff > 0.005 else "否"),
            ]
            for column, (_, value) in enumerate(cells, start=1):
                target = overview_ws.cell(
                    row=status_row + row_offset,
                    column=column,
                    value=safe_cell(clip(value)),
                )
                if column == 2:
                    target.number_format = "#,##0.00"
                if column == 3:
                    target.number_format = "#,##0.00;[Red]-#,##0.00"
                if column == 4 and value == "是":
                    target.font = Font(color="C00000", bold=True)

    # 4. 价格异常分析表
    ws = wb.create_sheet("价格异常分析表")
    price_rows = []
    line_item_rows = []
    for evidence in price_evidences:
        data = evidence.evidence_data
        rule_label = data.get("rule_label", evidence.evidence_subtype)
        # 逐项单价证据的结构是 items，不是 quotes，必须单独展开，
        # 否则这类证据在价格表里整行消失。逐项雷同与等比例系数浮动都基于 items。
        if evidence.evidence_subtype in {"line_item_duplicate", "line_item_proportional"}:
            is_proportional = evidence.evidence_subtype == "line_item_proportional"
            base_note = data.get("note", "")
            if is_proportional:
                ratio_median = data.get("ratio_median")
                ratio_text = (
                    f"{float(ratio_median):.4f}"
                    if ratio_median not in (None, "")
                    else "—"
                )
                hit_text = (
                    f"{data.get('matched_count', '')}/{data.get('shared_count', '')}"
                )
                extra = f"推算系数 {ratio_text} 倍；命中 {hit_text} 项"
                base_note = f"{extra}；{base_note}" if base_note else extra
            for item in data.get("items", []):
                relative_diff = item.get("relative_diff")
                if relative_diff is None and item.get("unit_price_a"):
                    relative_diff = (
                        (item.get("unit_price_b") or 0) - item.get("unit_price_a")
                    ) / item.get("unit_price_a")
                same_price = item.get("same_price")
                if same_price is None and is_proportional:
                    price_same = "同系数" if item.get("matched") else "否"
                else:
                    price_same = "是" if same_price else "否"
                line_item_rows.append(
                    [
                        len(line_item_rows) + 1,
                        codes.get(evidence.id, ""),
                        item.get("name", ""),
                        item.get("unit_price_a", ""),
                        item.get("unit_price_b", ""),
                        round((relative_diff or 0) * 100, 3),
                        price_same,
                        data.get("shared_count", ""),
                        data.get("identical_count", ""),
                        rule_label,
                        RISK_LABELS.get(evidence.severity, evidence.severity),
                        base_note,
                        REVIEW_LABELS.get(evidence.review_status, evidence.review_status),
                        reviewer_summary(evidence),
                        reviewed_at(evidence),
                        review_comment(evidence),
                    ]
                )
            continue
        # 单家总价 vs 分项汇总质量项偶尔没有 quotes（旧快照/异常数据），
        # 此时按 metrics 写一行，避免整条证据在价格表里静默丢失。
        if evidence.evidence_subtype == "total_sum_mismatch" and not data.get("quotes"):
            metrics = data.get("metrics") or {}
            declared = metrics.get("declared_total")
            if declared is None:
                declared = data.get("amount", "")
            company_name = data.get("company_name") or ""
            if not company_name:
                for participant in evidence.participants:
                    if participant.company_id and names.get(participant.company_id):
                        company_name = names[participant.company_id]
                        break
            source = evidence.source_a or {}
            if not company_name:
                company_name = source.get("company_name", "")
            note = data.get("note", "")
            item_sum = metrics.get("item_sum")
            if item_sum is not None:
                detail = f"分项汇总 {float(item_sum):,.2f} 元"
                note = f"{detail}；{note}" if note else detail
            control_note = _control_price_note(declared, control_price)
            if control_note:
                note = f"{note}；{control_note}" if note else control_note
            try:
                tail = str(int(float(declared or 0)))[-3:].zfill(3)
            except (TypeError, ValueError):
                tail = ""
            deviation_rate = metrics.get("deviation_ratio")
            price_rows.append(
                [
                    len(price_rows) + 1,
                    codes.get(evidence.id, ""),
                    company_name,
                    declared,
                    data.get("amount_upper", ""),
                    round(float(deviation_rate or 0) * 100, 3),
                    "否",
                    tail,
                    rule_label,
                    RISK_LABELS.get(evidence.severity, evidence.severity),
                    source_location(source)
                    if source.get("file_name")
                    else "未记录",
                    note,
                    REVIEW_LABELS.get(evidence.review_status, evidence.review_status),
                    reviewer_summary(evidence),
                    reviewed_at(evidence),
                    review_comment(evidence),
                ]
            )
            continue
        for quote in data.get("quotes", []):
            source = quote.get("source") or {}
            price_rows.append(
                [
                    len(price_rows) + 1,
                    codes.get(evidence.id, ""),
                    quote.get("company_name", ""),
                    quote.get("amount", ""),
                    quote.get("amount_upper", ""),
                    round((quote.get("deviation_rate") or 0) * 100, 3),
                    "是" if "sequence" in evidence.evidence_subtype else "否",
                    str(int(float(quote.get("amount") or 0)))[-3:].zfill(3),
                    rule_label,
                    RISK_LABELS.get(evidence.severity, evidence.severity),
                    # 人工录入的报价没有原文页码，明确写出来而不是留「第页」
                    source_location(source)
                    if source.get("file_name")
                    else ("人工录入" if quote.get("origin") in {"manual", "import"} else "未记录"),
                    "；".join(
                        part
                        for part in (
                            data.get("note", ""),
                            _control_price_note(quote.get("amount"), control_price),
                        )
                        if part
                    ),
                    REVIEW_LABELS.get(evidence.review_status, evidence.review_status),
                    reviewer_summary(evidence),
                    reviewed_at(evidence),
                    review_comment(evidence),
                ]
            )
    write_sheet(
        ws,
        [
            "序号",
            "证据编号",
            "投标人名称",
            "总报价（元）",
            "大写金额",
            "偏差率(%)",
            "是否等差序列",
            "尾数特征",
            "异常类型",
            "风险提示",
            "原文位置",
            "备注",
            "审核状态",
            "审核人",
            "审核时间",
            "审核说明",
        ],
        price_rows,
        [8, 26, 28, 18, 30, 12, 14, 12, 26, 10, 28, 40, 16, 16, 18, 40],
    )

    if line_item_rows:
        ws = wb.create_sheet("逐项单价对比表")
        write_sheet(
            ws,
            [
                "序号",
                "证据编号",
                "分项名称",
                "企业A单价",
                "企业B单价",
                "单价差异(%)",
                "价格相同",
                "共同分项数",
                "完全相同条数",
                "异常类型",
                "风险提示",
                "备注",
                "审核状态",
                "审核人",
                "审核时间",
                "审核说明",
            ],
            line_item_rows,
            [8, 26, 36, 16, 16, 14, 12, 14, 14, 26, 10, 40, 16, 16, 18, 40],
        )

    # 5. 文件取证表：文件指纹与文档元数据。它和前面三张内容表正交，
    #    改抬头、换措辞都洗不掉，是评审材料里最直接的一类证据。
    ws = wb.create_sheet("文件取证表")
    forensics_rows = []
    for evidence in evidences:
        if evidence.evidence_type not in {
            EvidenceType.FILE.value,
            EvidenceType.METADATA.value,
        }:
            continue
        data = evidence.evidence_data or {}
        source_a = evidence.source_a or {}
        source_b = evidence.source_b or {}
        detail = _forensics_detail(evidence, data)
        forensics_rows.append(
            [
                len(forensics_rows) + 1,
                codes.get(evidence.id, ""),
                SUBTYPE_LABELS.get(evidence.evidence_subtype)
                or TYPE_LABELS.get(evidence.evidence_type, evidence.evidence_type),
                source_a.get("company_name", ""),
                source_a.get("file_name", ""),
                source_b.get("company_name", ""),
                source_b.get("file_name", ""),
                detail,
                RISK_LABELS.get(evidence.severity, evidence.severity),
                data.get("note", ""),
                REVIEW_LABELS.get(evidence.review_status, evidence.review_status),
                reviewer_summary(evidence),
                reviewed_at(evidence),
                review_comment(evidence),
            ]
        )
    write_sheet(
        ws,
        [
            "序号",
            "证据编号",
            "证据类型",
            "企业A",
            "文件A",
            "企业B",
            "文件B",
            "取证内容",
            "风险提示",
            "备注",
            "审核状态",
            "审核人",
            "审核时间",
            "审核说明",
        ],
        forensics_rows,
        [8, 26, 14, 28, 34, 28, 34, 46, 10, 44, 16, 16, 18, 40],
    )

    # 6. 审核记录表：只追加的审核历史，报告可独立还原审核过程
    review_rows = []
    for evidence in evidences:
        records = sorted(
            evidence.review_records, key=lambda r: r.created_at or evidence.created_at
        )
        for record in records:
            review_rows.append(
                [
                    len(review_rows) + 1,
                    codes.get(evidence.id, ""),
                    TYPE_LABELS.get(evidence.evidence_type, evidence.evidence_type),
                    evidence.summary,
                    record.reviewer_name,
                    REVIEW_LABELS.get(record.old_status, record.old_status),
                    REVIEW_LABELS.get(record.new_status, record.new_status),
                    record.comment or "",
                    _format_display_time(record.created_at)
                    if record.created_at
                    else "",
                ]
            )
    if review_rows:
        ws = wb.create_sheet("审核记录表")
        write_sheet(
            ws,
            [
                "序号",
                "证据编号",
                "证据类型",
                "证据摘要",
                "审核人",
                "原结论",
                "新结论",
                "审核说明",
                "审核时间",
            ],
            review_rows,
            [8, 26, 14, 60, 16, 16, 16, 50, 20],
        )

    # 7. 每个企业组合一张文本比对明细表：顶部组合指标 + 逐条证据原文。
    #    概览里的企业名通过工作簿内部超链接跳到这里。
    warn_fill = PatternFill("solid", fgColor="FFF2CC")
    for pair in pairs:
        detail_ws = wb.create_sheet(pair_sheets[pair.id])
        title = (
            f"{names.get(pair.company_a_id, '')} × "
            f"{names.get(pair.company_b_id, '')}"
        )
        detail_ws["A1"] = illegal.sub("", title)
        detail_ws["A1"].font = Font(bold=True, size=14)
        detail_ws.merge_cells("A1:M1")
        detail_ws["A2"] = (
            f"加权相似度 {pair.weighted_similarity:.1%} · "
            f"最高相似度 {pair.max_similarity:.1%} · "
            f"相似字符 {pair.matched_chars} · "
            f"文本风险 {RISK_LABELS.get(pair.text_risk, pair.text_risk)}"
        )
        detail_ws["A2"].font = Font(color="666666", size=10)
        detail_ws.merge_cells("A2:M2")

        detail_headers = [
            "序号",
            "A方文件",
            "A方页码",
            "B方文件",
            "B方页码",
            "局部一致度",
            "分块相似度",
            "相似字符",
            "有效字数",
            "备注",
            "审核状态",
            "A方原文",
            "B方原文",
        ]
        header_row = 4
        for column, value in enumerate(detail_headers, start=1):
            cell = detail_ws.cell(row=header_row, column=column, value=value)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
        pair_texts = [
            evidence
            for evidence in evidences
            if evidence.evidence_type == EvidenceType.TEXT.value
            and evidence.comparison_pair_id == pair.id
        ]
        pair_texts.sort(key=lambda e: (e.evidence_data or {}).get("matched_chars", 0), reverse=True)
        for index, evidence in enumerate(pair_texts, start=1):
            data = evidence.evidence_data or {}
            source_a = evidence.source_a or {}
            source_b = evidence.source_b or {}
            row = header_row + index
            values = [
                index,
                source_a.get("file_name", ""),
                source_page_location(source_a),
                source_b.get("file_name", ""),
                source_page_location(source_b),
                float(data.get("local_ratio") or data.get("similarity") or 0),
                float(data.get("chunk_similarity") or 0),
                int(data.get("matched_chars") or 0),
                int(data.get("effective_chars") or 0),
                text_note(data),
                REVIEW_LABELS.get(evidence.review_status, evidence.review_status),
                data.get("matched_text") or source_a.get("snippet") or "",
                data.get("matched_text_b") or source_b.get("snippet") or "",
            ]
            for column, value in enumerate(values, start=1):
                cell = detail_ws.cell(row=row, column=column, value=clip(safe_cell(value)))
                cell.alignment = wrap
            detail_ws.cell(row=row, column=6).number_format = "0.0%"
            detail_ws.cell(row=row, column=7).number_format = "0.0%"
            if data.get("excluded_by_tender") or data.get("excluded_by_template") or data.get("low_information"):
                for column in range(1, len(detail_headers) + 1):
                    detail_ws.cell(row=row, column=column).fill = warn_fill
            detail_ws.row_dimensions[row].height = 90
        widths = [6, 24, 12, 24, 12, 11, 11, 10, 10, 26, 12, 56, 56]
        for column, width in enumerate(widths, start=1):
            detail_ws.column_dimensions[get_column_letter(column)].width = width
        if pair_texts:
            detail_ws.auto_filter.ref = (
                f"A{header_row}:M{header_row + len(pair_texts)}"
            )
            detail_ws.freeze_panes = f"A{header_row + 1}"

    stream = BytesIO()
    wb.save(stream)
    if target_pair is not None:
        company_a = names.get(target_pair.company_a_id, target_pair.company_a_id)
        company_b = names.get(target_pair.company_b_id, target_pair.company_b_id)
        filename = f"{company_a} vs {company_b}-比对证据.xlsx"
    else:
        filename = f"{project.project_name}-分析报告.xlsx"
    return stream.getvalue(), filename
