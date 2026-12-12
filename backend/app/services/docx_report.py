"""正式 Word 核查报告导出。

面向纪检 / 评标委员会的正式材料：封面与项目概况、综合风险总览、疑似团伙
汇总、核心证据摘录、结论与签字栏。只使用已安装的 ``python-docx``，不引入
任何外部服务或模板文件，保证纯内网离线可用。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from io import BytesIO

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AnalysisTask, ComparisonEvidence, ComparisonPair, Project
from app.models.enums import EvidenceType, ReviewStatus, RiskLevel
from app.services import results_service, risk_graph, staleness

# XML 不接受的控制字符会让整个报告以异常结束，必须在写入前清理。
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_EXCERPT_LIMIT = 600
_MAX_EVIDENCE_ITEMS = 60
_TASK_STATUS_LABELS = {
    "queued": "排队中",
    "running": "执行中",
    "partial": "部分完成",
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
}


def _clean(value) -> str:
    if value is None:
        return ""
    return _ILLEGAL.sub("", str(value))


def _clip(value, limit: int = _EXCERPT_LIMIT) -> str:
    text = _clean(value)
    return text if len(text) <= limit else text[:limit] + "…（原文过长，已截断）"


def _set_east_asia(style, font_name: str) -> None:
    rpr = style.element.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        style.element.append(rpr)
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.append(fonts)
    fonts.set(qn("w:eastAsia"), font_name)


def _shade(cell, color: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), color)
    tc_pr.append(shd)


def _set_cell_margins(table, top=60, bottom=60, left=90, right=90) -> None:
    tbl_pr = table._tbl.tblPr
    margins = OxmlElement("w:tblCellMar")
    for side, value in (("top", top), ("left", left), ("bottom", bottom), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")
        margins.append(node)
    tbl_pr.append(margins)


def _write_table(
    doc: Document,
    headers: list[str],
    rows: list[list],
    *,
    widths: list[float] | None = None,
    font_size: float = 9,
    header_fill: str = "1F4E79",
) -> None:
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_cell_margins(table)
    header_cells = table.rows[0].cells
    for index, header in enumerate(headers):
        cell = header_cells[index]
        cell.text = ""
        paragraph = cell.paragraphs[0]
        run = paragraph.add_run(_clean(header))
        run.bold = True
        run.font.size = Pt(font_size)
        run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _shade(cell, header_fill)
    for row in rows:
        cells = table.add_row().cells
        for index, value in enumerate(row):
            cell = cells[index]
            cell.text = ""
            paragraph = cell.paragraphs[0]
            run = paragraph.add_run(_clip(value, 320))
            run.font.size = Pt(font_size)
    if widths:
        for row in table.rows:
            for index, width in enumerate(widths):
                if index < len(row.cells):
                    row.cells[index].width = Cm(width)


def _write_kv_table(doc: Document, rows: list[tuple[str, str]]) -> None:
    table = doc.add_table(rows=0, cols=2)
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_cell_margins(table)
    for label, value in rows:
        cells = table.add_row().cells
        cells[0].text = ""
        run = cells[0].paragraphs[0].add_run(_clean(label))
        run.bold = True
        run.font.size = Pt(9.5)
        _shade(cells[0], "EAF1F8")
        cells[1].text = ""
        value_run = cells[1].paragraphs[0].add_run(_clean(value) or "—")
        value_run.font.size = Pt(9.5)
        cells[0].width = Cm(4.2)
        cells[1].width = Cm(12.5)


def _page_value(source: dict) -> str:
    printed = source.get("printed_page_number")
    if printed not in (None, ""):
        return str(printed)
    start = source.get("page_start") or source.get("page_index")
    end = source.get("page_end") or source.get("page_index")
    if start and end and end != start:
        return f"{start}-{end}"
    return str(start) if start else ""


def _source_location(source: dict | None) -> str:
    if not source:
        return "未记录"
    file_name = source.get("file_name") or ""
    page = _page_value(source)
    sheet = source.get("sheet_name")
    if sheet and page:
        location = f"Sheet: {sheet} · 第{page}页"
    elif sheet:
        location = f"Sheet: {sheet}"
    elif page:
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


def _review_snapshot(evidence: ComparisonEvidence) -> tuple[str, str, str]:
    records = sorted(
        evidence.review_records, key=lambda item: item.created_at or evidence.created_at
    )
    if not records:
        return (
            results_service.REVIEW_LABELS.get(
                evidence.review_status, evidence.review_status
            ),
            "",
            "",
        )
    last = records[-1]
    comments = "；".join(
        f"{record.reviewer_name}：{record.comment}"
        for record in records
        if record.comment
    )
    return (
        results_service.REVIEW_LABELS.get(last.new_status, last.new_status),
        last.reviewer_name,
        comments,
    )


def _selected_evidences(evidences: list[ComparisonEvidence]) -> list[ComparisonEvidence]:
    severity_rank = {
        RiskLevel.HIGH.value: 3,
        RiskLevel.MEDIUM.value: 2,
        RiskLevel.LOW.value: 1,
        RiskLevel.NONE.value: 0,
    }
    core = [
        evidence
        for evidence in evidences
        if evidence.review_status == ReviewStatus.CONFIRMED.value
        or evidence.severity in {RiskLevel.HIGH.value, RiskLevel.MEDIUM.value}
    ]
    core.sort(
        key=lambda evidence: (
            0 if evidence.review_status == ReviewStatus.CONFIRMED.value else 1,
            -severity_rank.get(evidence.severity, 0),
            -int((evidence.evidence_data or {}).get("matched_chars") or 0),
            evidence.created_at,
        )
    )
    return core[:_MAX_EVIDENCE_ITEMS]


def _evidence_excerpts(
    evidence: ComparisonEvidence,
) -> list[tuple[str, str]]:
    data = evidence.evidence_data or {}
    if evidence.evidence_type == EvidenceType.TEXT.value:
        left = data.get("matched_text") or (evidence.source_a or {}).get("snippet")
        right = data.get("matched_text_b") or (evidence.source_b or {}).get("snippet")
        return [
            (label, _clip(value))
            for label, value in (("A 侧原文摘录", left), ("B 侧原文摘录", right))
            if value
        ]
    if evidence.evidence_type in {EvidenceType.FILE.value, EvidenceType.METADATA.value}:
        detail = results_service._forensics_detail(evidence, data)
        return [("取证内容", _clip(detail))] if detail and detail != "—" else []
    note = data.get("note")
    return [("补充说明", _clip(note))] if note else []


def _load_scope(
    db: Session,
    project: Project,
    task_id: str | None,
    pair_id: str | None,
) -> tuple[AnalysisTask, ComparisonPair | None, list[ComparisonPair], list[ComparisonEvidence]]:
    target_pair = None
    if pair_id:
        target_pair = db.get(ComparisonPair, pair_id)
        if target_pair is None:
            raise ValueError("企业组合不存在")
        task_id = target_pair.analysis_task_id

    task = results_service.get_task(db, project.id, task_id, finished_only=True)
    if task is None:
        raise ValueError("项目还没有可导出的分析结果")
    if target_pair is not None and target_pair.analysis_task_id != task.id:
        raise ValueError("企业组合不属于当前项目")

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
        wanted = {target_pair.company_a_id, target_pair.company_b_id}
        pairs = [pair for pair in pairs if pair.id == target_pair.id]
        evidences = [
            evidence
            for evidence in evidences
            if evidence.comparison_pair_id == target_pair.id
            or (
                evidence.evidence_type == EvidenceType.PRICE.value
                and wanted <= {participant.company_id for participant in evidence.participants}
            )
        ]

    stale_reasons = staleness.stale_reasons(db, task)
    if stale_reasons:
        raise ValueError(
            "本次比对结果已过期，请重新比对后再导出（" + "；".join(stale_reasons) + "）"
        )
    return task, target_pair, pairs, evidences


def build_report(
    db: Session,
    project: Project,
    task_id: str | None = None,
    pair_id: str | None = None,
) -> tuple[bytes, str]:
    task, target_pair, pairs, evidences = _load_scope(db, project, task_id, pair_id)
    names = {
        item["company_id"]: item["company_name"]
        for item in (task.company_snapshot or {}).get("companies", [])
    }
    pair_names = {
        pair.id: (
            names.get(pair.company_a_id, pair.company_a_id),
            names.get(pair.company_b_id, pair.company_b_id),
        )
        for pair in pairs
    }
    codes = results_service.evidence_codes(db, evidences)
    counts: dict[str, dict[str, int]] = {}
    price_evidences = [
        evidence
        for evidence in evidences
        if evidence.evidence_type == EvidenceType.PRICE.value
    ]
    for pair in pairs:
        pair_counts = {kind: 0 for kind in ("text", "personnel", "price", "file", "metadata")}
        for evidence in evidences:
            if evidence.comparison_pair_id == pair.id:
                pair_counts[evidence.evidence_type] = (
                    pair_counts.get(evidence.evidence_type, 0) + 1
                )
        wanted = {pair.company_a_id, pair.company_b_id}
        pair_counts["price"] += sum(
            1
            for evidence in price_evidences
            if wanted <= {participant.company_id for participant in evidence.participants}
        )
        counts[pair.id] = pair_counts

    graph = risk_graph.build(
        db, project, task.id, pair_ids=[pair.id for pair in pairs]
    )
    documents = (task.input_snapshot or {}).get("documents") or {}
    if not documents:
        file_count = sum(
            len(company.get("files") or [])
            for company in (task.company_snapshot or {}).get("companies", [])
        )
    else:
        file_count = len(documents)
    dimensions = [
        {"text": "文本相似", "personnel": "人员重复", "price": "价格异常"}.get(
            item, item
        )
        for item in (task.analysis_config or {}).get("dimensions", [])
    ]

    doc = Document()
    section = doc.sections[0]
    section.page_height = Cm(29.7)
    section.page_width = Cm(21.0)
    section.top_margin = Cm(1.9)
    section.bottom_margin = Cm(1.9)
    section.left_margin = Cm(1.9)
    section.right_margin = Cm(1.9)

    normal = doc.styles["Normal"]
    normal.font.name = "SimSun"
    normal.font.size = Pt(10.5)
    _set_east_asia(normal, "宋体")
    for style_name in ("Heading 1", "Heading 2", "Heading 3", "Title"):
        try:
            style = doc.styles[style_name]
        except KeyError:
            continue
        _set_east_asia(style, "黑体")
        if style_name == "Heading 1":
            style.font.size = Pt(16)
            style.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)

    # ---------------- 封面 / 标题 ----------------
    title = doc.add_paragraph()
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_run = title.add_run("投标文件围标串标疑似线索核查报告")
    title_run.bold = True
    title_run.font.size = Pt(22)
    title_run.font.name = "SimHei"
    title_run._element.rPr.rFonts.set(qn("w:eastAsia"), "黑体")
    subtitle = doc.add_paragraph()
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    subtitle_run = subtitle.add_run(_clean(project.project_name))
    subtitle_run.font.size = Pt(14)
    subtitle_run.font.color.rgb = RGBColor(0x33, 0x41, 0x55)

    note = doc.add_paragraph()
    note.alignment = WD_ALIGN_PARAGRAPH.CENTER
    note_run = note.add_run(
        "本报告输出为疑似线索，正式认定须结合人工复核及原始材料核验。"
    )
    note_run.bold = True
    note_run.font.size = Pt(10)
    note_run.font.color.rgb = RGBColor(0xB9, 0x1C, 0x1C)

    doc.add_paragraph()
    doc.add_heading("一、项目概况", level=1)
    project_code = project.project_code or "—"
    analysis_time = " · ".join(
        part
        for part in (
            f"创建 {results_service._format_display_time(task.created_at)}"
            if task.created_at
            else "",
            f"完成 {results_service._format_display_time(task.finished_at)}"
            if task.finished_at
            else "",
        )
        if part
    )
    _write_kv_table(
        doc,
        [
            ("项目名称", project.project_name),
            ("招标编号", project_code),
            ("项目描述", project.description or "—"),
            ("分析任务", f"#{task.task_no}（{_TASK_STATUS_LABELS.get(task.status, task.status)}）"),
            ("分析任务时间", analysis_time or "—"),
            ("算法版本", task.algorithm_version or "—"),
            ("分析维度", "、".join(dimensions) or "—"),
            ("参与企业数", str(len(names))),
            ("文件数", str(file_count)),
            ("报告生成时间", results_service._format_display_time(datetime.now(timezone.utc))),
            ("结论声明", "本报告内容为系统识别与人工复核形成的疑似线索，不构成围标串标的最终认定；正式认定须由有权机关结合原始材料、询问笔录等依法作出。"),
        ],
    )

    # ---------------- 综合风险总览 ----------------
    doc.add_heading("二、综合风险总览", level=1)
    high_count = sum(1 for pair in pairs if pair.overall_risk == RiskLevel.HIGH.value)
    medium_count = sum(1 for pair in pairs if pair.overall_risk == RiskLevel.MEDIUM.value)
    doc.add_paragraph(
        f"本次分析共形成 {len(pairs)} 个企业组合，其中综合风险为高的 {high_count} 组、"
        f"中的 {medium_count} 组。各维度风险等级与证据数量如下表所示。"
    )
    overview_rows = []
    for index, pair in enumerate(pairs, start=1):
        pair_count = counts[pair.id]
        overview_rows.append(
            [
                index,
                pair_names[pair.id][0],
                pair_names[pair.id][1],
                f"{pair.weighted_similarity:.1%}",
                results_service.RISK_LABELS.get(pair.text_risk, pair.text_risk),
                results_service.RISK_LABELS.get(pair.personnel_risk, pair.personnel_risk),
                results_service.RISK_LABELS.get(pair.price_risk, pair.price_risk),
                results_service.RISK_LABELS.get(pair.forensic_risk, pair.forensic_risk),
                results_service.RISK_LABELS.get(pair.overall_risk, pair.overall_risk),
                f"{pair_count['text']}/{pair_count['personnel']}/{pair_count['price']}/{pair_count['file'] + pair_count['metadata']}",
            ]
        )
    _write_table(
        doc,
        [
            "序号",
            "企业A",
            "企业B",
            "加权相似度",
            "文本风险",
            "人员风险",
            "价格风险",
            "取证风险",
            "综合风险",
            "证据数\n文/人/价/取",
        ],
        overview_rows or [[1, "—", "—", "—", "—", "—", "—", "—", "—", "—"]],
        widths=[1.0, 3.2, 3.2, 1.9, 1.4, 1.4, 1.4, 1.4, 1.4, 1.9],
        font_size=8.5,
    )

    # ---------------- 疑似团伙 ----------------
    doc.add_heading("三、疑似围标团伙汇总", level=1)
    clusters = graph.get("clusters") or []
    if clusters:
        doc.add_paragraph(
            "系统按中/高风险企业组合的连通关系形成以下疑似团伙分组。分组仅表示"
            "企业之间存在需要并案核查的关联线索，不代表已经认定存在围标串标行为。"
        )
        cluster_rows = [
            [
                index,
                cluster.get("name", ""),
                "、".join(cluster.get("companies") or []),
                results_service.RISK_LABELS.get(
                    cluster.get("risk_level"), cluster.get("risk_level")
                ),
                "、".join(cluster.get("dimensions") or []),
                cluster.get("pair_count", 0),
                "；".join(cluster.get("core_reasons") or []),
            ]
            for index, cluster in enumerate(clusters, start=1)
        ]
        _write_table(
            doc,
            ["序号", "团伙分组", "成员企业", "风险等级", "涉及维度", "关联组合", "核心原因"],
            cluster_rows,
            widths=[1.0, 2.2, 5.0, 1.5, 2.2, 1.5, 4.4],
            font_size=8.5,
        )
    else:
        doc.add_paragraph(
            "本次分析未形成跨企业疑似团伙聚类。若后续补充材料或人工复核发现新的"
            "关联线索，可重新分析后再行生成报告。"
        )

    # ---------------- 核心证据摘录 ----------------
    doc.add_heading("四、核心核查证据摘录", level=1)
    core_evidences = _selected_evidences(evidences)
    if not core_evidences:
        doc.add_paragraph("本次分析暂未形成已确认或高/中风险的核心证据。")
    else:
        confirmed_count = sum(
            1
            for evidence in core_evidences
            if evidence.review_status == ReviewStatus.CONFIRMED.value
        )
        doc.add_paragraph(
            f"以下按「已人工确认优先、风险等级其次」的顺序列出 {len(core_evidences)} 条核心证据，"
            f"其中已人工确认 {confirmed_count} 条。原文摘录过长时已做截断，完整原文请以原始文件为准。"
        )
        for index, evidence in enumerate(core_evidences, start=1):
            code = codes.get(evidence.id, "")
            label = results_service.TYPE_LABELS.get(
                evidence.evidence_type, evidence.evidence_type
            )
            heading = doc.add_heading(
                f"{index}. {code + ' · ' if code else ''}{label} · "
                f"{results_service.RISK_LABELS.get(evidence.severity, evidence.severity)}风险",
                level=3,
            )
            heading.paragraph_format.space_before = Pt(10)
            heading.paragraph_format.space_after = Pt(4)
            companies = list(
                dict.fromkeys(
                    participant.company_name
                    for participant in evidence.participants
                    if participant.company_name
                )
            )
            if not companies and evidence.comparison_pair_id in pair_names:
                companies = list(pair_names[evidence.comparison_pair_id])
            location = "；".join(
                part
                for part in (
                    f"A：{_source_location(evidence.source_a)}"
                    if evidence.source_a
                    else "",
                    f"B：{_source_location(evidence.source_b)}"
                    if evidence.source_b
                    else "",
                )
                if part
            )
            review_status, reviewer, review_comment = _review_snapshot(evidence)
            _write_kv_table(
                doc,
                [
                    ("证据编号", code or "—"),
                    ("证据类型", f"{label} / {evidence.evidence_subtype or '—'}"),
                    ("涉及企业", "、".join(companies) or "—"),
                    ("定位", location or "未记录"),
                    ("证据摘要", evidence.summary or "—"),
                    ("人工审核", review_status),
                    ("审核人", reviewer or "—"),
                    ("审核说明", review_comment or "—"),
                ],
            )
            for excerpt_label, excerpt in _evidence_excerpts(evidence):
                paragraph = doc.add_paragraph()
                label_run = paragraph.add_run(f"{excerpt_label}：")
                label_run.bold = True
                label_run.font.size = Pt(9)
                paragraph.add_run(excerpt).font.size = Pt(9)
                paragraph.paragraph_format.left_indent = Cm(0.5)
                paragraph.paragraph_format.space_after = Pt(4)

    # ---------------- 结论与签字 ----------------
    doc.add_heading("五、核查结论与审核签字", level=1)
    confirmed_total = sum(
        1
        for evidence in evidences
        if evidence.review_status == ReviewStatus.CONFIRMED.value
    )
    pending_total = sum(
        1
        for evidence in evidences
        if evidence.review_status == ReviewStatus.PENDING.value
    )
    doc.add_paragraph(
        f"经系统自动比对及人工复核，本项目共分析 {len(names)} 家企业、"
        f"{len(pairs)} 个企业组合。综合风险为高 {high_count} 组、中 {medium_count} 组；"
        f"已确认异常线索 {confirmed_total} 条，待审核 {pending_total} 条。"
    )
    doc.add_paragraph(
        "以上结论基于系统识别结果与人工审核记录形成，属于疑似线索。是否构成围标串标，"
        "须由有权机关结合投标文件原件、报价资料、人员劳动关系、询问笔录等证据依法认定。"
    )
    signature = doc.add_table(rows=3, cols=4)
    signature.style = "Table Grid"
    signature.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_cell_margins(signature, top=120, bottom=120)
    labels = [
        ("核查人（签字）", "", "复核人（签字）", ""),
        ("日期", "", "日期", ""),
    ]
    for row_index, values in enumerate(labels):
        cells = signature.rows[row_index].cells
        for cell_index, value in enumerate(values):
            cells[cell_index].text = ""
            run = cells[cell_index].paragraphs[0].add_run(_clean(value))
            run.font.size = Pt(10)
            if value:
                run.bold = True
                _shade(cells[cell_index], "EAF1F8")
    conclusion_cells = signature.rows[2].cells
    merged = conclusion_cells[0].merge(conclusion_cells[1]).merge(
        conclusion_cells[2]
    ).merge(conclusion_cells[3])
    merged.text = ""
    merged.paragraphs[0].add_run("结论意见：").bold = True
    merged.add_paragraph("")
    merged.add_paragraph("")
    merged.add_paragraph("")

    footer = doc.add_paragraph()
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    footer_run = footer.add_run(
        "本报告由投标文件智能比对与风险分析系统生成 · "
        f"{results_service._format_display_time(datetime.now(timezone.utc))}"
    )
    footer_run.font.size = Pt(8)
    footer_run.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    stream = BytesIO()
    doc.save(stream)
    if target_pair is not None:
        company_a, company_b = pair_names[target_pair.id]
        filename = f"{company_a} vs {company_b}-正式核查报告.docx"
    else:
        filename = f"{project.project_name}-正式核查报告.docx"
    return stream.getvalue(), _clean(filename)
