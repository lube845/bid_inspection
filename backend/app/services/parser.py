"""文档解析适配层.

V1 先支持可稳定提取文本的格式：
- PDF：pypdf 提取原生文本（坐标映射留了扩展位）
- DOCX：python-docx 提取段落
- TXT / MD：按文本读取

扫描件 OCR 通过 OCRProvider 接口接入（V1 为百度智能云 OCR），由调用方
（文件解析服务）按当前生效的「OCR 识别」规则构造识别器传入。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.core.config import settings
from app.models.enums import ExtractionMethod, PageStatus
from app.services.furniture import strip_page_furniture, strip_page_numbers
from app.services.ocr import NoopOCRProvider, OCRProvider
from app.services.pdfgeom import extract_page_text_and_geometry
from app.utils.text import tidy_whitespace

_logger = logging.getLogger(__name__)


class ParseError(Exception):
    pass


@dataclass
class ParsedBlock:
    block_type: str
    content: str
    start_offset: int
    end_offset: int
    bbox: list[float] | None = None
    # DOCX 章节路径（如「第三章 技术方案 > 3.2 施工组织」）/ Excel 工作表名
    section_path: str | None = None


@dataclass
class ParsedPage:
    page_index: int
    page_text: str
    extraction_method: str = ExtractionMethod.NATIVE.value
    parse_status: str = PageStatus.SUCCESS.value
    width: float | None = None
    height: float | None = None
    printed_page_number: str | None = None
    note: str | None = None
    # Excel 工作表名（其它格式为 None），用于「Sheet: 报价明细 · 第 2 页」定位
    sheet_name: str | None = None
    blocks: list[ParsedBlock] = field(default_factory=list)


@dataclass
class ParsedDocument:
    pages: list[ParsedPage]
    note: str | None = None


def parse_document(
    path: Path, file_type: str, ocr_provider: OCRProvider | None = None
) -> ParsedDocument:
    file_type = file_type.lower().lstrip(".")
    if file_type == "pdf":
        return _parse_pdf(path, ocr_provider)
    if file_type == "docx":
        return _parse_docx(path)
    if file_type == "xlsx":
        return _parse_xlsx(path)
    if file_type in {"txt", "md"}:
        return _parse_text(path)
    if file_type == "doc":
        raise ParseError("旧版 DOC 暂不支持解析，请转换为 DOCX 或 PDF 后重新上传")
    if file_type == "wps":
        # WPS 的 OOXML 兼容格式可以直接按 DOCX 读取；旧版二进制 WPS 仍提示转换
        try:
            return _parse_docx(path)
        except ParseError as exc:
            raise ParseError(
                "该 WPS 文件为旧版二进制格式，暂不支持直接解析，请导出为 PDF 或 DOCX 后上传"
            ) from exc
    raise ParseError(f"不支持的文件格式: {file_type}")


_MAX_BLOCK_CHARS = 800


def _split_blocks(text: str) -> list[ParsedBlock]:
    """按空行/长度切块，并保留相对原始 page_text 的字符偏移。"""
    blocks: list[ParsedBlock] = []
    buffer_start: int | None = None
    buffer_end = 0
    cursor = 0

    for line in text.splitlines(keepends=True):
        line_start = cursor
        cursor += len(line)
        stripped = line.strip()
        if not stripped:
            if buffer_start is not None and buffer_end > buffer_start:
                blocks.append(_make_block(text, buffer_start, buffer_end))
            buffer_start, buffer_end = None, 0
            continue
        if buffer_start is None:
            buffer_start = line_start
        buffer_end = line_start + len(line.rstrip("\r\n"))
        if buffer_end - buffer_start >= _MAX_BLOCK_CHARS:
            blocks.append(_make_block(text, buffer_start, buffer_end))
            buffer_start, buffer_end = None, 0

    if buffer_start is not None and buffer_end > buffer_start:
        blocks.append(_make_block(text, buffer_start, buffer_end))
    return blocks


def _make_block(text: str, start: int, end: int) -> ParsedBlock:
    content = text[start:end]
    looks_heading = len(content) <= 40 and bool(re.search(r"[：:]$", content.strip()))
    return ParsedBlock(
        block_type="heading" if looks_heading else "paragraph",
        content=content,
        start_offset=start,
        end_offset=end,
    )


def _parse_pdf(path: Path, ocr_provider: OCRProvider | None = None) -> ParsedDocument:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - dependency is pinned
        raise ParseError("缺少 PDF 解析依赖 pypdf") from exc

    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise ParseError(f"PDF 无法打开: {exc}") from exc

    ocr = ocr_provider or NoopOCRProvider()
    # 先收集每页的原始文本与几何信息；页眉页脚要跨整份文档统计后才好判定，
    # 因此统一在 OCR 兜底完成后处理。
    records: dict[int, dict] = {}
    pending: list[tuple[int, float | None, float | None]] = []
    for index, pdf_page in enumerate(reader.pages, start=1):
        geometry = None
        text = ""
        try:
            # 坐标提取同时服务于 PDF 表格行重建；PDF_GEOMETRY_FURNITURE=0
            # 只关闭页眉页脚的几何判定，不放弃表格列定位。
            text, geometry = extract_page_text_and_geometry(pdf_page)
            if not settings.pdf_geometry_furniture:
                geometry = None
        except Exception as exc:  # 单页失败不阻断整个文件
            records[index] = {
                "text": "",
                "geometry": None,
                "extraction_method": ExtractionMethod.NONE.value,
                "parse_status": PageStatus.FAILED.value,
                "width": None,
                "height": None,
                "note": f"页面文本提取失败: {exc}",
            }
            continue

        width = height = None
        try:
            box = pdf_page.mediabox
            width, height = float(box.width), float(box.height)
        except Exception:
            pass

        if not text.strip():
            pending.append((index, width, height))
            continue

        records[index] = {
            "text": text,
            "geometry": geometry,
            "extraction_method": ExtractionMethod.NATIVE.value,
            "parse_status": PageStatus.SUCCESS.value,
            "width": width,
            "height": height,
            "note": None,
        }

    if pending:
        recognized: dict[int, str | None] = {}
        try:
            recognized = ocr.extract_pages(path, [item[0] for item in pending])
        except Exception as exc:  # OCR 整体失败不阻断文件解析
            recognized = {}
            _logger.warning("OCR 识别失败：%s", exc)
        for index, width, height in pending:
            ocr_text = (recognized.get(index) or "").strip()
            if ocr_text:
                records[index] = {
                    "text": ocr_text,
                    "geometry": None,
                    "extraction_method": ExtractionMethod.OCR.value,
                    "parse_status": PageStatus.SUCCESS.value,
                    "width": width,
                    "height": height,
                    "note": f"{ocr.describe()} · 识别文本",
                }
            else:
                records[index] = {
                    "text": "",
                    "geometry": None,
                    "extraction_method": ExtractionMethod.NONE.value,
                    "parse_status": PageStatus.EMPTY.value,
                    "width": width,
                    "height": height,
                    "note": f"空白页或扫描页，{ocr.describe()}未识别到文本",
                }

    if not records:
        raise ParseError("PDF 中没有可解析页面")

    ordered = sorted(records.items())
    # 空白规整：统一换行、去掉行首尾空白、折叠连续空行，使同一内容的
    # 不同排版得到相同的分块结果。
    texts = [tidy_whitespace(item["text"]) for _, item in ordered]
    geometry_list = [item["geometry"] for _, item in ordered]
    # 页眉/页脚/页码不参与比对：两家用同一套模板时它们会制造虚假雷同。
    cleaned = strip_page_furniture(texts, geometry=geometry_list)
    pages = [
        ParsedPage(
            page_index=index,
            page_text=text,
            extraction_method=item["extraction_method"],
            parse_status=item["parse_status"],
            width=item["width"],
            height=item["height"],
            note=item["note"],
            blocks=_split_blocks(text),
        )
        for (index, item), text in zip(ordered, cleaned)
    ]
    # 注意：即使所有页最终都没有正文（全空白/扫描件且 OCR 不可用，或 OCR
    # 结果只有页码被当成页眉页脚清掉），也返回页面并保留 EMPTY 状态，由
    # 上层决定「解析成功 / 部分成功 / 失败」。不能在这里抛错，否则会丢失
    # OCR 链路与页级取证信息。
    return ParsedDocument(pages=pages)


def _table_to_text(table) -> str:
    """把 DOCX 表格转成「一行一条、单元格用制表符分隔」的文本。

    报价表常以表格形式给出，而 python-docx 的 ``document.paragraphs`` 不包含
    表格内容——直接读段落会把整张报价表丢掉，价格维度只能靠正文里的落款句
    兜底。转成文本后，既进入文本相似度比较，也让报价正则有机会从表格里抽到
    总价（「投标总报价 | 9986000」这类一行一条的写法）。

    合并单元格在 python-docx 里会对同一格返回多次，这里按首次出现去重，
    避免把「序号/项目名称」这类跨列表头重复拼成噪声。
    """
    lines: list[str] = []
    for row in table.rows:
        cells: list[str] = []
        seen: set[str] = set()
        for cell in row.cells:
            value = re.sub(r"\s+", " ", cell.text or "").strip()
            # 同一行里重复的单元格文本来自横向合并，只保留一份
            if not value or value in seen:
                continue
            seen.add(value)
            cells.append(value)
        if cells:
            lines.append("\t".join(cells))
    return "\n".join(lines)


# DOCX 章节标题识别：Word 内置样式优先，其次常见中文编号形态。
_DOCX_HEADING_STYLE = re.compile(r"^(?:heading|标题)\s*([1-6])$", re.IGNORECASE)
_DOCX_CHAPTER = re.compile(r"^第\s*[一二三四五六七八九十百零〇0-9]+\s*[章篇部]")
_DOCX_SECTION = re.compile(r"^第\s*[一二三四五六七八九十百零〇0-9]+\s*[节]")
_DOCX_NUMBERED = re.compile(r"^\d+(?:\.\d+)+\s*\S")
_DOCX_CN_ENUM = re.compile(r"^[（(]\s*[一二三四五六七八九十\d]{1,3}\s*[）)]\s*\S")
_DOCX_SENTENCE_MARK = re.compile(r"[。；！？!?;]")


@dataclass
class _DocxPiece:
    text: str
    page_index: int
    block_type: str
    section_path: str | None


def _docx_qn(tag: str):
    """按需导入 python-docx 的 qn，避免解析模块在导入期依赖 docx。"""
    from docx.oxml.ns import qn

    return qn(tag)


def _docx_heading_level(text: str, style_name: str | None) -> int | None:
    """识别标题级别：Heading N / 标题 N，或常见中文章节写法。"""
    match = _DOCX_HEADING_STYLE.match((style_name or "").strip())
    if match:
        return int(match.group(1))
    stripped = (text or "").strip()
    if not stripped or len(stripped) > 80 or _DOCX_SENTENCE_MARK.search(stripped):
        return None
    if _DOCX_CHAPTER.match(stripped):
        return 1
    if _DOCX_SECTION.match(stripped):
        return 2
    numbered = _DOCX_NUMBERED.match(stripped)
    if numbered and len(stripped) <= 40:
        return numbered.group(0).split()[0].count(".") + 1
    if _DOCX_CN_ENUM.match(stripped) and len(stripped) <= 40:
        return 2
    return None


def _docx_section_path(stack: list[tuple[int, str]]) -> str | None:
    return " > ".join(title for _, title in stack if title) or None


def _has_page_break_before(paragraph_element) -> bool:
    p_pr = paragraph_element.find(_docx_qn("w:pPr"))
    if p_pr is None:
        return False
    marker = p_pr.find(_docx_qn("w:pageBreakBefore"))
    if marker is None:
        return False
    value = marker.get(_docx_qn("w:val"))
    return value not in {"0", "false", "off"}


def _paragraph_page_segments(
    paragraph_element, page: int, page_has_content: bool
) -> tuple[list[tuple[str, int]], int, bool, bool]:
    """按 Word 分页标记切分一个段落，返回 (片段, 新页码, 是否有内容, 是否含标记)。"""
    segments: list[tuple[str, int]] = []
    buffer: list[str] = []
    marker_seen = False

    def flush() -> None:
        nonlocal buffer
        text = "".join(buffer)
        buffer = []
        if text:
            segments.append((text, page))

    for run in paragraph_element.iter(_docx_qn("w:r")):
        for node in run.iterchildren():
            local = node.tag.rsplit("}", 1)[-1]
            if local == "t":
                buffer.append(node.text or "")
            elif local == "tab":
                buffer.append("\t")
            elif local == "br":
                if node.get(_docx_qn("w:type")) == "page":
                    flush()
                    marker_seen = True
                    if page_has_content or segments:
                        page += 1
                    page_has_content = False
                else:
                    buffer.append("\n")
            elif local == "cr":
                buffer.append("\n")
            elif local == "lastRenderedPageBreak":
                flush()
                marker_seen = True
                if page_has_content or segments:
                    page += 1
                page_has_content = False
    flush()
    return segments, page, page_has_content or bool(segments), marker_seen


def _docx_element_page_markers(element) -> int:
    """统计表格等元素内部的分页标记数量。"""
    count = 0
    for node in element.iter():
        local = node.tag.rsplit("}", 1)[-1]
        if local == "lastRenderedPageBreak":
            count += 1
        elif local == "br" and node.get(_docx_qn("w:type")) == "page":
            count += 1
    return count


def _split_piece_for_estimation(
    piece: _DocxPiece, cursor: int, chars_per_page: int
) -> tuple[list[_DocxPiece], int]:
    """没有 Word 分页标记时，按版面字数把一个段落切到估算页。"""
    chunks: list[_DocxPiece] = []
    text = piece.text
    start = 0
    while start < len(text):
        page = cursor // chars_per_page + 1
        room = chars_per_page - (cursor % chars_per_page)
        end = min(len(text), start + room)
        if end < len(text):
            newline = text.rfind("\n", start, end)
            if newline > start:
                end = newline + 1
        chunk = text[start:end]
        if chunk.strip():
            chunks.append(
                _DocxPiece(
                    text=chunk,
                    page_index=page,
                    block_type=piece.block_type,
                    section_path=piece.section_path,
                )
            )
        cursor += len(chunk)
        start = end
    return chunks, cursor


def _blocks_from_docx_piece(piece: _DocxPiece, start: int) -> list[ParsedBlock]:
    if piece.block_type == "heading" or len(piece.text) <= _MAX_BLOCK_CHARS:
        return [
            ParsedBlock(
                block_type=piece.block_type,
                content=piece.text,
                start_offset=start,
                end_offset=start + len(piece.text),
                section_path=piece.section_path,
            )
        ]
    blocks = _split_blocks(piece.text)
    for block in blocks:
        block.start_offset += start
        block.end_offset += start
        block.section_path = piece.section_path
    return blocks


def _parse_xlsx(path: Path) -> ParsedDocument:
    """原生解析 Excel 工程量清单 / 报价表。

    每个工作表映射为一页（``page_index`` 从 1 起，保留 ``sheet_name``）；非空
    单元格按列顺序用 ``\\t`` 拼接成行，输出格式与 ``line_items.py`` 及
    ``price.py`` 的表格行识别天然兼容。
    """
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - dependency is pinned
        raise ParseError("缺少 Excel 解析依赖 openpyxl") from exc

    try:
        workbook = load_workbook(filename=str(path), read_only=True, data_only=True)
    except Exception as exc:
        raise ParseError(f"Excel 无法打开: {exc}") from exc

    pages: list[ParsedPage] = []
    try:
        for sheet_index, worksheet in enumerate(workbook.worksheets, start=1):
            lines: list[str] = []
            for row in worksheet.iter_rows(values_only=True):
                cells: list[str] = []
                for value in row:
                    if value is None:
                        continue
                    text = re.sub(r"\s+", " ", str(value)).strip()
                    if text:
                        cells.append(text)
                if cells:
                    lines.append("\t".join(cells))
            text = tidy_whitespace("\n".join(lines))
            pages.append(
                ParsedPage(
                    page_index=sheet_index,
                    page_text=text,
                    extraction_method=ExtractionMethod.NATIVE.value,
                    parse_status=(
                        PageStatus.SUCCESS.value if text.strip() else PageStatus.EMPTY.value
                    ),
                    note=f"Excel 工作表：{worksheet.title}",
                    sheet_name=str(worksheet.title),
                    blocks=_split_blocks(text),
                )
            )
    finally:
        workbook.close()

    if not pages:
        raise ParseError("Excel 中没有工作表")
    return ParsedDocument(pages=pages, note="Excel 按工作表组织为页")


def _parse_docx(path: Path) -> ParsedDocument:
    try:
        from docx import Document
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as exc:  # pragma: no cover
        raise ParseError("缺少 DOCX 解析依赖 python-docx") from exc

    try:
        document = Document(str(path))
    except Exception as exc:
        raise ParseError(f"DOCX 无法打开: {exc}") from exc

    pieces: list[_DocxPiece] = []
    table_count = 0
    has_page_marker = False
    section_stack: list[tuple[int, str]] = []
    page = 1
    page_has_content = False

    # 按 body 顺序遍历段落与表格：表格必须留在原来的位置，
    # 否则「表头在前、报价表在后」的文档会被打乱语境。
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(child, document)
            text = paragraph.text.strip()
            style_name = paragraph.style.name if paragraph.style is not None else ""
            level = _docx_heading_level(text, style_name)
            if level is not None:
                while section_stack and section_stack[-1][0] >= level:
                    section_stack.pop()
                section_stack.append((level, text))
                block_type = "heading"
            else:
                block_type = "paragraph"
            section_path = _docx_section_path(section_stack)

            if _has_page_break_before(child):
                has_page_marker = True
                if page_has_content:
                    page += 1
                    page_has_content = False

            segments, page, page_has_content, marker = _paragraph_page_segments(
                child, page, page_has_content
            )
            has_page_marker = has_page_marker or marker
            for segment_text, segment_page in segments:
                if segment_text.strip():
                    pieces.append(
                        _DocxPiece(
                            text=segment_text,
                            page_index=segment_page,
                            block_type=block_type,
                            section_path=section_path,
                        )
                    )
        elif tag == "tbl":
            table_text = _table_to_text(Table(child, document))
            if table_text:
                table_count += 1
                pieces.append(
                    _DocxPiece(
                        text=table_text,
                        page_index=page,
                        block_type="paragraph",
                        section_path=_docx_section_path(section_stack),
                    )
                )
                page_has_content = True
            markers = _docx_element_page_markers(child)
            if markers:
                has_page_marker = True
                page += markers
                page_has_content = False

    if not pieces:
        return ParsedDocument(
            pages=[
                ParsedPage(
                    page_index=1,
                    page_text="",
                    extraction_method=ExtractionMethod.NONE.value,
                    parse_status=PageStatus.EMPTY.value,
                    note="文档没有可提取文本，可能是纯图片文档",
                )
            ]
        )

    estimated = False
    chars_per_page = max(1, int(settings.docx_estimated_chars_per_page or 1200))
    total_chars = sum(len(piece.text.strip()) for piece in pieces)
    if not has_page_marker and total_chars > chars_per_page:
        estimated = True
        estimated_pieces: list[_DocxPiece] = []
        cursor = 0
        for piece in pieces:
            chunks, cursor = _split_piece_for_estimation(piece, cursor, chars_per_page)
            estimated_pieces.extend(chunks)
        pieces = estimated_pieces

    buckets: dict[int, list[_DocxPiece]] = {}
    for piece in pieces:
        buckets.setdefault(piece.page_index, []).append(piece)

    pages: list[ParsedPage] = []
    for page_index in sorted(buckets):
        cleaned: list[_DocxPiece] = []
        for piece in buckets[page_index]:
            # 只清掉正文中写明的页码行（DOCX 页眉页脚本就不在正文里）
            text = strip_page_numbers([piece.text])[0]
            text = tidy_whitespace(text).strip()
            if text:
                cleaned.append(
                    _DocxPiece(
                        text=text,
                        page_index=page_index,
                        block_type=piece.block_type,
                        section_path=piece.section_path,
                    )
                )
        if not cleaned:
            continue
        texts: list[str] = []
        blocks: list[ParsedBlock] = []
        offset = 0
        for piece in cleaned:
            texts.append(piece.text)
            blocks.extend(_blocks_from_docx_piece(piece, offset))
            offset += len(piece.text) + 1
        pages.append(
            ParsedPage(
                page_index=page_index,
                page_text="\n".join(texts),
                extraction_method=ExtractionMethod.NATIVE.value,
                note=None,
                blocks=blocks,
            )
        )

    note = (
        f"DOCX 未检测到 Word 分页标记，按约 {chars_per_page} 字/页估算页码"
        if estimated
        else "DOCX 按 Word 分页标记/渲染标记组织页码"
    )
    note += "；如需精确页码映射，建议上传 PDF"
    if table_count:
        note += f"；已提取 {table_count} 个表格"
    for parsed_page in pages:
        parsed_page.note = note
    return ParsedDocument(pages=pages, note=note)


def _parse_text(path: Path) -> ParsedDocument:
    raw = path.read_bytes()
    text = ""
    for encoding in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        raise ParseError("无法识别文本编码")

    chunks = text.split("\f") if "\f" in text else [text]
    # 多页文本按位置识别页眉页脚；单页没有可重复的规律，只删写明的页码行。
    if len(chunks) > 1:
        chunks = strip_page_furniture([tidy_whitespace(chunk) for chunk in chunks])
    else:
        chunks = [tidy_whitespace(chunks[0])]
        chunks = strip_page_numbers(chunks)
    pages = [
        ParsedPage(
            page_index=index,
            page_text=chunk,
            extraction_method=ExtractionMethod.NATIVE.value,
            parse_status=PageStatus.SUCCESS.value if chunk.strip() else PageStatus.EMPTY.value,
            blocks=_split_blocks(chunk),
        )
        for index, chunk in enumerate(chunks, start=1)
    ]
    return ParsedDocument(pages=pages)
