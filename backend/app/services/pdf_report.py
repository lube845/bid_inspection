"""离线 PDF 核查报告导出.

内容结构对齐 :mod:`app.services.docx_report`：项目概况、综合风险总览、
疑似围标团伙、重点证据清单、核查结论与审核签字栏。使用 ``reportlab`` 生成
标准 PDF，每页带页码与浅灰斜向水印。

字体策略（纯内网、零外网依赖）：
使用 reportlab 内置的 ``STSong-Light`` 简体中文 CID 字体，不需要安装任何
字体文件，也不引入 LibreOffice / WeasyPrint / PyMuPDF 等重依赖。
"""

from __future__ import annotations

import functools
from datetime import datetime, timezone
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas as pdfcanvas
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AnalysisTask, ComparisonEvidence, ComparisonPair, Project
from app.models.enums import EvidenceType, ReviewStatus, RiskLevel
from app.services import docx_report, results_service, risk_graph, staleness

DEFAULT_WATERMARK = "内部核查·请勿外传"

# 内置中文 CID 字体：随 reportlab 一起分发，无需任何外部字体文件。
_FONT_NAME = "STSong-Light"
pdfmetrics.registerFont(UnicodeCIDFont(_FONT_NAME))

_PAGE_WIDTH, _PAGE_HEIGHT = A4
_MARGIN_LEFT = 52.0
_MARGIN_RIGHT = 52.0
_MARGIN_TOP = 56.0
_MARGIN_BOTTOM = 64.0

_TITLE_COLOR = (0.09, 0.25, 0.39)
_HEADING_COLOR = (0.12, 0.31, 0.47)
_BODY_COLOR = (0.12, 0.16, 0.22)
_MUTED_COLOR = (0.42, 0.47, 0.54)


class ReportStaleError(ValueError):
    """分析结果已过期；路由据此返回 409。"""


def _task_status_label(status: str) -> str:
    return docx_report._TASK_STATUS_LABELS.get(status, status)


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
        raise ReportStaleError(
            "本次比对结果已过期，请重新比对后再导出（" + "；".join(stale_reasons) + "）"
        )
    return task, target_pair, pairs, evidences


def _pair_counts(
    pairs: list[ComparisonPair], evidences: list[ComparisonEvidence]
) -> dict[str, dict[str, int]]:
    price_evidences = [
        evidence
        for evidence in evidences
        if evidence.evidence_type == EvidenceType.PRICE.value
    ]
    counts: dict[str, dict[str, int]] = {}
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
    return counts


def _risk_label(value: str) -> str:
    return results_service.RISK_LABELS.get(value, value)


def _draw_watermark(target: pdfcanvas.Canvas, text: str) -> None:
    """在页面中央绘制浅灰 45° 斜向水印。"""
    if not text:
        return
    font_size = 34 if len(text) <= 9 else max(14, int(300 / len(text)))
    target.saveState()
    target.setFont(_FONT_NAME, font_size)
    target.setFillColorRGB(0.84, 0.84, 0.84)
    target.translate(_PAGE_WIDTH / 2, _PAGE_HEIGHT / 2)
    target.rotate(45)
    target.drawCentredString(0, 0, text)
    target.restoreState()


class _NumberedCanvas(pdfcanvas.Canvas):
    """两遍绘制页码：先收集每页状态，保存时再统一写「第 X 页 / 共 Y 页」。"""

    def __init__(self, *args, footer: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states: list[dict] = []
        self._footer = footer

    def showPage(self) -> None:  # noqa: N802 - reportlab 约定的方法名
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        total = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_footer(total)
            super().showPage()
        super().save()

    def _draw_footer(self, total: int) -> None:
        self.saveState()
        self.setFont(_FONT_NAME, 8)
        self.setFillColorRGB(*_MUTED_COLOR)
        self.drawCentredString(
            _PAGE_WIDTH / 2, 24, f"第 {self._pageNumber} 页 / 共 {total} 页"
        )
        if self._footer:
            self.setFont(_FONT_NAME, 7.5)
            self.setFillColorRGB(0.55, 0.6, 0.66)
            self.drawCentredString(_PAGE_WIDTH / 2, 38, docx_report._clean(self._footer))
        self.restoreState()


class _Writer:
    """把段落按阅读顺序追加为 reportlab Flowable，自动分页。"""

    _STYLE_CACHE: dict[tuple, ParagraphStyle] = {}

    def __init__(self, watermark: str | None):
        self.watermark = docx_report._clean(watermark or "")
        self.story: list = []

    def _style(
        self,
        *,
        size: float,
        color: tuple[float, float, float],
        indent: float,
        lineheight: float,
        space_after: float,
        align: int = 0,
    ) -> ParagraphStyle:
        key = (size, color, indent, lineheight, space_after, align)
        style = self._STYLE_CACHE.get(key)
        if style is None:
            style = ParagraphStyle(
                name=f"body-{len(self._STYLE_CACHE)}",
                fontName=_FONT_NAME,
                fontSize=size,
                leading=size * lineheight,
                textColor=colors.Color(*color),
                leftIndent=indent,
                spaceAfter=space_after,
                alignment=align,
                # 中文没有空格分词，必须按字符断行，否则长段落会溢出页面
                wordWrap="CJK",
            )
            self._STYLE_CACHE[key] = style
        return style

    def _flow(
        self,
        text: str,
        *,
        size: float = 10.5,
        color: tuple[float, float, float] = _BODY_COLOR,
        indent: float = 0.0,
        space_after: float = 4.0,
        lineheight: float = 1.35,
    ) -> None:
        text = docx_report._clean(text)
        if not text:
            self.story.append(Spacer(1, size * lineheight))
            return
        markup = escape(text).replace("\n", "<br/>")
        style = self._style(
            size=size,
            color=color,
            indent=indent,
            lineheight=lineheight,
            space_after=space_after,
        )
        self.story.append(Paragraph(markup, style))

    def heading(self, text: str, *, size: float = 15.0) -> None:
        self.story.append(Spacer(1, 8))
        self._flow(text, size=size, color=_HEADING_COLOR, space_after=2)
        self.story.append(
            HRFlowable(
                width="100%",
                thickness=0.8,
                color=colors.Color(0.75, 0.82, 0.88),
                spaceBefore=1,
                spaceAfter=6,
            )
        )

    def kv(self, label: str, value) -> None:
        display = "—" if value in (None, "") else str(value)
        clean_label = docx_report._clean(label)
        clean_display = docx_report._clean(display)
        markup = f"<b>{escape(clean_label)}</b>：{escape(clean_display)}"
        style = self._style(
            size=10,
            color=_BODY_COLOR,
            indent=0.0,
            lineheight=1.35,
            space_after=3,
        )
        self.story.append(Paragraph(markup, style))

    def signature_line(self, label: str, width: float = 170.0) -> None:
        line = "＿" * max(6, int(width // 24))
        self._flow(f"{label}：{line}", size=10.5, space_after=16)

    def finish(self, footer: str | None = None) -> bytes:
        buffer = BytesIO()
        document = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=_MARGIN_LEFT,
            rightMargin=_MARGIN_RIGHT,
            topMargin=_MARGIN_TOP,
            bottomMargin=_MARGIN_BOTTOM,
            title="投标文件围标串标疑似线索核查报告",
            author="投标文件智能比对与风险分析系统",
        )
        watermark = self.watermark

        def _on_page(target: pdfcanvas.Canvas, _document) -> None:
            _draw_watermark(target, watermark)

        canvasmaker = functools.partial(_NumberedCanvas, footer=footer or "")
        document.build(
            self.story,
            onFirstPage=_on_page,
            onLaterPages=_on_page,
            canvasmaker=canvasmaker,
        )
        return buffer.getvalue()


def build_report(
    db: Session,
    project: Project,
    task_id: str | None = None,
    pair_id: str | None = None,
    watermark: str | None = None,
) -> tuple[bytes, str]:
    """生成 PDF 核查报告；结果过期时抛 :class:`ReportStaleError`。"""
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
    counts = _pair_counts(pairs, evidences)
    graph = risk_graph.build(
        db, project, task.id, pair_ids=[pair.id for pair in pairs]
    )
    documents = (task.input_snapshot or {}).get("documents") or {}
    file_count = (
        len(documents)
        if documents
        else sum(
            len(company.get("files") or [])
            for company in (task.company_snapshot or {}).get("companies", [])
        )
    )
    dimensions = [
        {"text": "文本相似", "personnel": "人员重复", "price": "价格异常"}.get(item, item)
        for item in (task.analysis_config or {}).get("dimensions", [])
    ]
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
    high_count = sum(1 for pair in pairs if pair.overall_risk == RiskLevel.HIGH.value)
    medium_count = sum(1 for pair in pairs if pair.overall_risk == RiskLevel.MEDIUM.value)
    confirmed_total = sum(
        1 for evidence in evidences if evidence.review_status == ReviewStatus.CONFIRMED.value
    )
    pending_total = sum(
        1 for evidence in evidences if evidence.review_status == ReviewStatus.PENDING.value
    )
    now_text = results_service._format_display_time(datetime.now(timezone.utc))

    writer = _Writer(watermark if watermark is not None else DEFAULT_WATERMARK)
    writer._flow(
        "投标文件围标串标疑似线索核查报告",
        size=21,
        color=_TITLE_COLOR,
        space_after=6,
    )
    writer._flow(project.project_name, size=13, color=(0.2, 0.25, 0.32), space_after=4)
    writer._flow(
        "本报告输出为疑似线索，正式认定须结合人工复核及原始材料核验。",
        size=9.5,
        color=(0.63, 0.11, 0.11),
        space_after=10,
    )

    writer.heading("一、项目概况")
    writer.kv("项目名称", project.project_name)
    writer.kv("招标编号", project.project_code or "—")
    writer.kv("项目描述", project.description or "—")
    writer.kv("分析任务", f"#{task.task_no}（{_task_status_label(task.status)}）")
    writer.kv("分析任务时间", analysis_time or "—")
    writer.kv("算法版本", task.algorithm_version or "—")
    writer.kv("分析维度", "、".join(dimensions) or "—")
    writer.kv("参与企业数", len(names))
    writer.kv("文件数", file_count)
    writer.kv("报告生成时间", now_text)
    writer.kv(
        "结论声明",
        "本报告内容为系统识别与人工复核形成的疑似线索，不构成围标串标的最终认定；"
        "正式认定须由有权机关结合原始材料、询问笔录等依法作出。",
    )

    writer.heading("二、综合风险总览")
    writer._flow(
        f"本次分析共形成 {len(pairs)} 个企业组合，其中综合风险为高的 {high_count} 组、"
        f"中的 {medium_count} 组。各维度风险等级与证据数量如下表所示。",
        size=10,
    )
    writer._flow(
        "序号 | 企业A | 企业B | 加权相似度 | 文本 | 人员 | 价格 | 取证 | 综合 | 证据数(文/人/价/取)",
        size=8.5,
        color=(0.3, 0.36, 0.44),
        space_after=2,
    )
    if not pairs:
        writer._flow("本次分析没有形成企业组合。", size=10)
    for index, pair in enumerate(pairs, start=1):
        pair_count = counts[pair.id]
        writer._flow(
            f"{index} | {pair_names[pair.id][0]} | {pair_names[pair.id][1]} | "
            f"{pair.weighted_similarity:.1%} | {_risk_label(pair.text_risk)} | "
            f"{_risk_label(pair.personnel_risk)} | {_risk_label(pair.price_risk)} | "
            f"{_risk_label(pair.forensic_risk)} | {_risk_label(pair.overall_risk)} | "
            f"{pair_count['text']}/{pair_count['personnel']}/{pair_count['price']}/"
            f"{pair_count['file'] + pair_count['metadata']}",
            size=8.5,
            space_after=2,
        )

    writer.heading("三、疑似围标团伙汇总")
    clusters = graph.get("clusters") or []
    if clusters:
        writer._flow(
            "系统按中/高风险企业组合的连通关系形成以下疑似团伙分组。分组仅表示"
            "企业之间存在需要并案核查的关联线索，不代表已经认定存在围标串标行为。",
            size=10,
        )
        for index, cluster in enumerate(clusters, start=1):
            writer._flow(
                f"{index}. {cluster.get('name', '')}（风险："
                f"{_risk_label(cluster.get('risk_level'))}，关联组合 "
                f"{cluster.get('pair_count', 0)} 组）",
                size=10,
                space_after=2,
            )
            writer.kv("成员企业", "、".join(cluster.get("companies") or []) or "—")
            writer.kv("涉及维度", "、".join(cluster.get("dimensions") or []) or "—")
            writer.kv("核心原因", "；".join(cluster.get("core_reasons") or []) or "—")
    else:
        writer._flow(
            "本次分析未形成跨企业疑似团伙聚类。若后续补充材料或人工复核发现新的"
            "关联线索，可重新分析后再行生成报告。",
            size=10,
        )

    writer.heading("四、重点证据清单")
    core_evidences = docx_report._selected_evidences(evidences)
    if not core_evidences:
        writer._flow("本次分析暂未形成已确认或高/中风险的核心证据。", size=10)
    else:
        confirmed_count = sum(
            1
            for evidence in core_evidences
            if evidence.review_status == ReviewStatus.CONFIRMED.value
        )
        writer._flow(
            f"以下按「已人工确认优先、风险等级其次」的顺序列出 "
            f"{len(core_evidences)} 条核心证据，其中已人工确认 {confirmed_count} 条。"
            "原文摘录过长时已做截断，完整原文请以原始文件为准。",
            size=10,
        )
        for index, evidence in enumerate(core_evidences, start=1):
            code = codes.get(evidence.id, "")
            label = results_service.TYPE_LABELS.get(
                evidence.evidence_type, evidence.evidence_type
            )
            writer._flow(
                f"{index}. {code + ' · ' if code else ''}{label} · "
                f"{_risk_label(evidence.severity)}风险",
                size=11.5,
                color=_HEADING_COLOR,
                space_after=2,
            )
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
                    f"A：{docx_report._source_location(evidence.source_a)}"
                    if evidence.source_a
                    else "",
                    f"B：{docx_report._source_location(evidence.source_b)}"
                    if evidence.source_b
                    else "",
                )
                if part
            )
            review_status, reviewer, review_comment = docx_report._review_snapshot(evidence)
            writer.kv("证据编号", code or "—")
            writer.kv("证据类型", f"{label} / {evidence.evidence_subtype or '—'}")
            writer.kv("涉及企业", "、".join(companies) or "—")
            writer.kv("定位", location or "未记录")
            writer.kv("证据摘要", evidence.summary or "—")
            writer.kv("人工审核", review_status)
            writer.kv("审核人", reviewer or "—")
            writer.kv("审核说明", review_comment or "—")
            for excerpt_label, excerpt in docx_report._evidence_excerpts(evidence):
                writer._flow(f"{excerpt_label}：{excerpt}", size=9, indent=10)

    writer.heading("五、核查结论与审核签字")
    writer._flow(
        f"经系统自动比对及人工复核，本项目共分析 {len(names)} 家企业、"
        f"{len(pairs)} 个企业组合。综合风险为高 {high_count} 组、中 {medium_count} 组；"
        f"已确认异常线索 {confirmed_total} 条，待审核 {pending_total} 条。",
        size=10,
    )
    writer._flow(
        "以上结论基于系统识别结果与人工审核记录形成，属于疑似线索。是否构成围标串标，"
        "须由有权机关结合投标文件原件、报价资料、人员劳动关系、询问笔录等证据依法认定。",
        size=10,
    )
    writer._flow("")
    writer.signature_line("核查人（签字）")
    writer.signature_line("复核人（签字）")
    writer.signature_line("日期")
    writer._flow("结论意见：", size=10.5, space_after=18)
    writer._flow("　", size=10.5)
    writer._flow("　", size=10.5)

    footer = (
        "本报告由投标文件智能比对与风险分析系统生成 · "
        f"{now_text}"
    )
    content = writer.finish(footer=footer)
    if target_pair is not None:
        company_a, company_b = pair_names[target_pair.id]
        filename = f"{company_a} vs {company_b}-核查报告.pdf"
    else:
        filename = f"{project.project_name}-核查报告.pdf"
    return content, docx_report._clean(filename)
