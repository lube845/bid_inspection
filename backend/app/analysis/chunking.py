"""结构化文本分块（方案第 4、6 章）.

把解析器产出的「页面级文本块」重新组织成用于相似度比较的 ``TextChunk``：

- 逐行识别章节标题，标题只作为结构元数据，不进入正文 Shingling；
- 以自然段落为最小单元，短段落同章节合并，长段落按句子边界拆分；
- 目标长度 300～500 字，最大 800 字，最小有效长度 50 字；
- 每个 Chunk 保留到原始文件、物理页码、原文偏移量的映射；
- 过滤页码、页眉页脚等重复噪声。

Chunk 不跨文件、不跨章节合并，保证证据可以稳定定位回原文。

标题识别分两档，避免把正文编号条目误判成标题后丢掉内容：

- **明确标题**（``第X章``/``第X节``/``一、``/``3.1``）：从正文中剥离，只保留结构元数据；
- **歧义编号**（``1.``/``1、``/``（一）``）：既可能是小节标题，也可能是正文里的编号条目，
  一律保留在正文中，只在足够短时登记为小节标签。宁可正文里多留几个字，也不能丢掉
  可能暴露串标的实施条款。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import NamedTuple

from app.analysis.sources import BlockRef
from app.utils.text import compact_snippet, normalize_with_map

# 结构识别规则 -------------------------------------------------------------

# 一级标题：第X章 / 第X篇 / 第X部，形态明确
_CHAPTER = re.compile(r"^第\s*[一二三四五六七八九十百零〇0-9]+\s*[章篇部]")
# 二级标题：第X节
_CHAPTER_SECTION = re.compile(r"^第\s*[一二三四五六七八九十百零〇0-9]+\s*[节]")
# 一、二、三 级标题
_LEVEL1 = re.compile(r"^[一二三四五六七八九十]+\s*[、.．]\s*\S")
# 3.1 / 3.1.2 形式的编号标题
_LEVEL2 = re.compile(r"^\d+(?:\.\d+)+\s*\S")
# 1. / 1、 形式的编号：既可能是小节标题，也可能是正文编号条目
_LEVEL2_AMBIGUOUS = re.compile(r"^(?:\d+\s*[、．]\s*\S|\d+\.(?!\d)\s*\S)")
# （一）/（1）形式的编号：歧义同上
_LEVEL3_AMBIGUOUS = re.compile(r"^[（(]\s*[一二三四五六七八九十\d]{1,3}\s*[）)]\s*\S")
# 编号条目：用于判断「新段落开始」
_LIST_START = re.compile(
    r"^(?:\d+\s*[、．]\s|\d+\.(?!\d)\s|[（(]\s*[一二三四五六七八九十\d]{1,3}\s*[）)]\s)"
)
# 中文标书常见的行内标题写法：「一、项目实施方案。正文……」
# 只收录形态明确的标记，避免把「（一）严格执行…」这类正文条目当成标题剥离掉。
_INLINE_HEADING_MARKER = re.compile(
    r"^[ \t　]*(?:"
    r"第\s*[一二三四五六七八九十百零〇0-9]+\s*[章篇部节]"
    r"|[一二三四五六七八九十]+\s*[、．]"
    r"|\d+(?:\.\d+)+"
    r")\s*"
)
_PAGE_NOISE = re.compile(
    r"^(?:第\s*\d+\s*页(?:\s*[/,，]?\s*共\s*\d+\s*页)?|共\s*\d+\s*页|[-—–]\s*\d+\s*[-—–]|\d{1,4})$"
)
_SENTENCE_END = re.compile(r"[。！？；!?;]")

# 单行标题的最大规范化长度
_MAX_HEADING_CHARS = 40
# 编号标题（3.1 形式）判定为标题的最大长度
_MAX_NUMBERED_HEADING_CHARS = 20
# 歧义编号登记为小节标签的最大长度
_MAX_LABEL_CHARS = 12
# 归一化后包含这些标点即认为是一句话而不是标题
_SENTENCE_MARKS = ("。", "；", "！", "？", "，", "!", "?", ";")
_TERMINAL_MARKS = ("。", "；", "！", "？", "，", "!", "?", ";", "、", "：", ":")
# 行内标题的标题文字最大长度
_MAX_INLINE_TITLE_CHARS = 20

# 内容类型关键词（用于选择处理策略，不改变核心算法）
_TYPE_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("personnel", ("人员", "团队", "组织机构", "项目班子", "项目经理", "负责人")),
    ("price", ("报价", "价格", "费用", "清单", "造价", "开标一览")),
    ("commercial", ("商务", "资格", "资质", "响应", "承诺函", "投标函")),
    ("company_profile", ("企业介绍", "公司简介", "企业简介", "业绩", "案例", "荣誉")),
    ("technical", ("技术", "方案", "实施", "施工", "服务", "质量", "安全", "工艺", "进度")),
]


@dataclass
class ChunkSegment:
    """Chunk 内的一个原文片段，保持到原始 Block 的偏移映射。"""

    block: BlockRef
    start: int
    end: int
    normalized: str
    index_map: list[int]

    @property
    def content(self) -> str:
        return self.block.content[self.start : self.end]


class _Heading(NamedTuple):
    level: str
    label: str
    strip: bool  # True 表示该行是标题，不进入正文


class _Line(NamedTuple):
    block: BlockRef
    start: int  # 在 block.content 内的偏移
    end: int
    text: str  # 去掉行尾空白后的原始文本
    indented: bool  # 是否带缩进（PDF 段落起始的常见信号）
    heading: tuple[str, str] | None = None  # 已知标题 (level, label)
    # 该行的规范化文本。分块过程要在噪声过滤、页眉页脚统计、长度计算与
    # 标题判定里反复使用同一结果，按行缓存一次即可。
    normalized: str = ""


@dataclass
class TextChunk:
    chunk_id: str
    company_id: str
    company_name: str
    file_id: str
    file_name: str
    file_type: str
    file_version: int
    chunk_index: int
    content_type: str
    chapter: str
    section: str
    segments: list[ChunkSegment] = field(default_factory=list)
    text: str = ""
    normalized: str = ""
    # 本块在所属文件「分块文本流」中的起点（按块文本顺序累加）。
    # 相邻证据融合时用它把块内偏移换算成全局偏移。
    stream_start: int = 0

    @property
    def page_start(self) -> int:
        return min(segment.block.page_index for segment in self.segments)

    @property
    def page_end(self) -> int:
        return max(segment.block.page_index for segment in self.segments)

    @property
    def block_ids(self) -> list[str]:
        return list(dict.fromkeys(segment.block.block_id for segment in self.segments))

    @property
    def first_block(self) -> BlockRef:
        return self.segments[0].block

    def _iter_original(self, start: int, end: int):
        """遍历 [start, end) 规范化区间覆盖的原文片段。"""
        start = max(0, min(start, len(self.normalized)))
        end = max(start, min(end, len(self.normalized)))
        cursor = 0
        for segment in self.segments:
            size = len(segment.normalized)
            seg_start = max(start, cursor)
            seg_end = min(end, cursor + size)
            if seg_start < seg_end:
                local_start = seg_start - cursor
                local_end = seg_end - cursor
                orig_start = segment.index_map[local_start]
                orig_end = segment.index_map[local_end - 1] + 1
                yield segment, orig_start, orig_end
            cursor += size

    def original_ranges(self, start: int, end: int) -> list[dict]:
        """把规范化区间转换为原文区间列表，用于展示排除范围。"""
        ranges: list[dict] = []
        for segment, orig_start, orig_end in self._iter_original(start, end):
            ranges.append(
                {
                    "start": orig_start,
                    "end": orig_end,
                    "block_id": segment.block.block_id,
                    "page_index": segment.block.page_index,
                    "file_id": segment.block.file_id,
                }
            )
        return ranges

    def source(self, start: int | None = None, end: int | None = None) -> dict:
        """把规范化偏移量映射回原始文件位置，并附带章节信息。"""
        if start is None:
            start = 0
        if end is None:
            end = len(self.normalized)
        pieces: list[str] = []
        ranges: list[dict] = []
        remaining = 300
        first_segment = None
        first_orig_start = first_orig_end = 0
        for segment, orig_start, orig_end in self._iter_original(start, end):
            if first_segment is None:
                first_segment = segment
                first_orig_start, first_orig_end = orig_start, orig_end
            ranges.append(
                {
                    "block_id": segment.block.block_id,
                    "page_index": segment.block.page_index,
                    "file_id": segment.block.file_id,
                    "start_offset": orig_start,
                    "end_offset": orig_end,
                }
            )
            piece = segment.block.content[orig_start:orig_end]
            if piece and remaining > 0:
                pieces.append(piece)
                remaining -= len(piece)
        if first_segment is None:
            return self.segments[0].block.source()
        source = first_segment.block.source(first_orig_start, first_orig_end)
        source.update(
            {
                "snippet": compact_snippet("\n".join(pieces), 300),
                "ranges": ranges,
                "chapter": self.chapter,
                "section": self.section,
                # 解析期章节路径 / Excel 工作表名优先于分块阶段的章节推断
                "section_path": source.get("section_path")
                or first_segment.block.section_path,
                "sheet_name": source.get("sheet_name") or first_segment.block.sheet_name,
                "content_type": self.content_type,
                "chunk_id": self.chunk_id,
                "chunk_index": self.chunk_index,
                "chunk_block_ids": self.block_ids,
                "page_start": min(item["page_index"] for item in ranges),
                "page_end": max(item["page_index"] for item in ranges),
            }
        )
        return source


def _looks_like_sentence(normalized: str) -> bool:
    """归一化文本是否像一句话（而不是标题）。"""
    if normalized.endswith(_TERMINAL_MARKS):
        return True
    return any(mark in normalized for mark in _SENTENCE_MARKS)


def _split_inline_heading(text: str) -> tuple[str, str, int] | None:
    """拆分中文标书常见的行内标题写法。

    例如 ``一、项目实施方案。我方将严格按照招标文件要求……``：
    前半段是标题，后半段是正文。返回 ``(level, label, split_at)``，
    ``split_at`` 是正文在原行中的起始位置。

    只有形态明确、且标题文字不含数字与逗号的标记才会被拆分，避免把
    「1. 本公司针对本项目建立完善的质量管理体系，配备专职质量管理人员。」
    这类正文句子当成标题剥离掉。
    """
    match = _INLINE_HEADING_MARKER.match(text)
    if not match:
        return None
    marker = match.group(0)
    rest = text[match.end() :]
    end = rest.find("。")
    if end <= 0:
        return None
    title = rest[:end]
    if not title.strip() or len(title) > _MAX_INLINE_TITLE_CHARS:
        return None
    if any(char.isdigit() for char in title):
        return None
    if any(char in title for char in "，、；：,;:"):
        return None

    label = (marker + title).strip()
    if marker.lstrip().startswith("第"):
        level = "chapter" if marker.rstrip()[-1] in "章篇部" else "section"
    elif marker.lstrip()[0].isdigit():
        level = "section"
    else:
        level = "chapter"
    return level, label, match.end() + end + 1


def _is_body_line(text: str, normalized: str | None = None) -> bool:
    """判断一行是否是正文（用于编号标题的上下文确认）。"""
    stripped = text.strip()
    if not stripped:
        return False
    if normalized is None:
        normalized = normalize_with_map(stripped)[0]
    if not normalized:
        return False
    if len(normalized) > _MAX_HEADING_CHARS:
        return True
    if _looks_like_sentence(normalized):
        return True
    # 只有明确的章节标题才说明「下一行不是正文」
    if _CHAPTER.match(stripped) or _CHAPTER_SECTION.match(stripped) or _LEVEL1.match(stripped):
        return False
    return True


def _classify_line(
    text: str,
    next_text: str | None,
    block_type: str = "paragraph",
    *,
    normalized: str | None = None,
    next_normalized: str | None = None,
) -> _Heading | None:
    """判断一行是否为章节标题。

    ``next_text`` 是同一文件中的下一行，用于确认「3.1 xxx」这类编号标题后面
    确实跟着正文，避免把正文句子当成标题剥离掉。

    ``normalized`` / ``next_normalized`` 允许调用方复用已经算好的规范化文本
    （分行缓存），不传时行为与旧版完全一致。
    """
    stripped = text.strip()
    if not stripped:
        return None
    if normalized is None:
        normalized = normalize_with_map(stripped)[0]
    if not normalized or len(normalized) > _MAX_HEADING_CHARS:
        return None
    if _looks_like_sentence(normalized):
        return None

    if _CHAPTER.match(stripped):
        return _Heading("chapter", stripped, True)
    if _CHAPTER_SECTION.match(stripped):
        return _Heading("section", stripped, True)
    if _LEVEL1.match(stripped):
        return _Heading("chapter", stripped, True)
    if _LEVEL2.match(stripped):
        # 编号标题必须够短，且后面紧跟正文，否则宁可留在正文里
        if (
            len(normalized) <= _MAX_NUMBERED_HEADING_CHARS
            and next_text is not None
            and _is_body_line(next_text, next_normalized)
        ):
            return _Heading("section", stripped, True)
        return None
    if block_type == "heading":
        return _Heading("section", stripped, True)
    # 歧义编号：保留在正文中，只在足够短时登记为小节标签
    if _LEVEL2_AMBIGUOUS.match(stripped) or _LEVEL3_AMBIGUOUS.match(stripped):
        if len(normalized) <= _MAX_LABEL_CHARS:
            return _Heading("section", stripped, False)
        return None
    if stripped.endswith(("：", ":")) and len(normalized) <= 20:
        return _Heading("section", stripped, False)
    return None


def classify_content(chapter: str, section: str) -> str:
    text = f"{chapter}{section}"
    for content_type, keywords in _TYPE_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return content_type
    return "general"


def _is_noise(normalized: str, raw: str) -> bool:
    if not normalized:
        return True
    if _PAGE_NOISE.match(raw.strip()):
        return True
    return False


def _iter_lines(content: str):
    """把块内文本拆成行，产出 (start, end, text, indented)。"""
    pos = 0
    total = len(content)
    while pos <= total:
        newline = content.find("\n", pos)
        end = total if newline == -1 else newline
        raw = content[pos:end].rstrip("\r")
        if raw.strip():
            yield pos, pos + len(raw), raw, raw[:1] in (" ", "\t", "　")
        if newline == -1:
            break
        pos = newline + 1


def _split_spans(content: str, max_chars: int, target_min: int) -> list[tuple[int, int]]:
    """把超长段落按句子边界拆分，返回原文偏移区间。"""
    if len(content) <= max_chars:
        return [(0, len(content))]

    spans: list[tuple[int, int]] = []
    cursor = 0
    while cursor < len(content):
        hard_end = min(len(content), cursor + max_chars)
        if hard_end >= len(content):
            spans.append((cursor, len(content)))
            break
        # 在 [target_min, max_chars] 内找最后一个句子结束符
        window = content[cursor:hard_end]
        cut = None
        for match in _SENTENCE_END.finditer(window):
            position = match.end()
            if position >= target_min:
                cut = cursor + position
        if cut is None or cut <= cursor:
            # 没有合适句末：优先保留完整句子；仍然没有则硬切
            first = _SENTENCE_END.search(window, target_min)
            cut = cursor + first.end() if first else hard_end
        spans.append((cursor, cut))
        cursor = cut
    return spans


def _make_segment(block: BlockRef, start: int, end: int) -> ChunkSegment:
    # 复用按块缓存的规范化结果：规范化逐字符进行，整块缓存按原文区间
    # 截取与对区间单独规范化完全等价，但避免每个片段重复跑 NFKC。
    normalized, index_map = block.normalized_slice(start, end)
    return ChunkSegment(
        block=block,
        start=start,
        end=end,
        normalized=normalized,
        index_map=index_map,
    )


def _new_chunk(
    segments: list[ChunkSegment],
    chapter: str,
    section: str,
    content_type: str,
    index: int,
) -> TextChunk:
    first = segments[0].block
    return TextChunk(
        chunk_id=f"{first.company_id}:{first.file_id}:{first.block_id}:{index}",
        company_id=first.company_id,
        company_name=first.company_name,
        file_id=first.file_id,
        file_name=first.file_name,
        file_type=first.file_type,
        file_version=first.file_version,
        chunk_index=index,
        content_type=content_type,
        chapter=chapter,
        section=section,
        segments=segments,
        text="\n".join(segment.content for segment in segments),
        normalized="".join(segment.normalized for segment in segments),
    )


def _expand_plain_line(
    block: BlockRef,
    start: int,
    end: int,
    text: str,
    indented: bool,
    max_chars: int,
    target_min: int,
    normalized: str | None = None,
) -> list[_Line]:
    """一行普通正文；超长时按句子边界再切。"""
    if len(text) <= max_chars:
        if normalized is None:
            normalized = block.normalized_slice(start, end)[0]
        return [_Line(block, start, end, text, indented, normalized=normalized)]
    lines: list[_Line] = []
    for span_start, span_end in _split_spans(text, max_chars, target_min):
        piece = text[span_start:span_end]
        if not piece.strip():
            continue
        piece_start = start + span_start
        piece_end = start + span_end
        lines.append(
            _Line(
                block,
                piece_start,
                piece_end,
                piece,
                indented and span_start == 0,
                normalized=block.normalized_slice(piece_start, piece_end)[0],
            )
        )
    return lines


def _expand_lines(block: BlockRef, max_chars: int, target_min: int) -> list[_Line]:
    """把一个块展开成行序列，并识别行内标题。

    每行的规范化文本只计算一次（复用 BlockRef 的按块缓存），后续噪声过滤、
    页眉页脚统计、长度计算与标题判定都直接使用该结果。
    """
    lines: list[_Line] = []
    for start, end, text, indented in _iter_lines(block.content):
        normalized = block.normalized_slice(start, end)[0]
        if _is_noise(normalized, text):
            continue
        inline = _split_inline_heading(text)
        if inline is not None:
            level, label, split_at = inline
            split_at_end = start + split_at
            lines.append(
                _Line(
                    block,
                    start,
                    split_at_end,
                    text[:split_at],
                    indented,
                    (level, label),
                    block.normalized_slice(start, split_at_end)[0],
                )
            )
            remainder = text[split_at:]
            if remainder.strip():
                lines.extend(
                    _expand_plain_line(
                        block,
                        split_at_end,
                        end,
                        remainder,
                        False,
                        max_chars,
                        target_min,
                        block.normalized_slice(split_at_end, end)[0],
                    )
                )
            continue
        lines.extend(
            _expand_plain_line(
                block, start, end, text, indented, max_chars, target_min, normalized
            )
        )
    return lines


def build_chunks(blocks: list[BlockRef], rules: dict) -> list[TextChunk]:
    """按规范化字符数切分文本块，切点与段落/空行排版无关。

    已上线版本的比对引擎以「连续字符流」为单位：同一份内容，一方段间有空行、
    另一方没有，按段落切块会得到完全不同的块序列，块对相似度被稀释到阈值以下。
    这里先把同一文件的正文行拼成字符流，每累积到 ``text_chunk_max_chars``
    就切开；尾块过短时并入前一块。章节标题只作为结构元数据（用于聚类与定位），
    不进入正文。

    行内的长段仍会先按句子边界拆开，保证单个块不会超过上限。
    """
    target_min = int(rules.get("text_chunk_target_min", 150))
    target_max = int(rules.get("text_chunk_target_max", 400))
    max_chars = max(int(rules.get("text_chunk_max_chars", 400)), target_max)
    min_chars = int(rules.get("text_chunk_min_chars", 150))

    # 先按行展开：解析器产出的块常常是整页文本，段落结构要在行粒度上还原。
    # 行按文件归拢，这样「下一行」的上下文判断可以跨块、跨页延续。
    file_lines: dict[str, list[_Line]] = {}
    file_order: list[str] = []
    for block in blocks:
        lines = _expand_lines(block, max_chars, target_min)
        if not lines:
            continue
        if block.file_id not in file_lines:
            file_lines[block.file_id] = []
            file_order.append(block.file_id)
        file_lines[block.file_id].extend(lines)

    # 页眉页脚识别：同一段短文本在 3 个以上页面重复出现
    page_counts: dict[str, set[tuple[str, int]]] = {}
    for lines in file_lines.values():
        for line in lines:
            if len(line.normalized) <= 60:
                page_counts.setdefault(line.normalized, set()).add(
                    (line.block.file_id, line.block.page_index)
                )

    chunks: list[TextChunk] = []
    for file_id in file_order:
        chapter = ""
        section = ""
        content_type = "general"
        kept: list[_Line] = []
        for line in file_lines[file_id]:
            if (
                len(line.normalized) <= 60
                and len(page_counts.get(line.normalized, set())) >= 3
            ):
                continue  # 页眉/页脚
            kept.append(line)

        buffer: list[_Line] = []
        buffer_length = 0
        buffer_meta: tuple[str, str, str] = ("", "", "general")
        stream_start = 0

        def flush() -> None:
            nonlocal buffer, buffer_length, buffer_meta, stream_start
            if not buffer:
                return
            segments = _segments_from_lines(buffer)
            if segments:
                chapter_value, section_value, type_value = buffer_meta
                chunk = _new_chunk(
                    segments, chapter_value, section_value, type_value, len(chunks)
                )
                chunk.stream_start = stream_start
                chunks.append(chunk)
                # 块之间以 \n 连接，全局偏移与 _text_between 的口径一致
                stream_start += len(chunk.text) + 1
            buffer, buffer_length = [], 0

        for index, line in enumerate(kept):
            next_line = kept[index + 1] if index + 1 < len(kept) else None
            next_text = next_line.text if next_line is not None else None
            if line.heading is not None:
                # 行内标题（「一、项目实施方案。正文……」）已在展开时切出来
                level, label = line.heading
                if level == "chapter":
                    # 章节边界才断开，段落边界不影响切块（切点只由字符数决定）
                    flush()
                    chapter, section = label, ""
                else:
                    section = label
                content_type = classify_content(chapter, section)
                continue
            heading = _classify_line(
                line.text,
                next_text,
                line.block.block_type,
                normalized=line.normalized,
                next_normalized=next_line.normalized if next_line is not None else None,
            )
            if heading is not None:
                if heading.level == "chapter":
                    flush()
                    chapter, section = heading.label, ""
                else:
                    section = heading.label
                content_type = classify_content(chapter, section)
                continue

            content_type = classify_content(chapter, section)
            line_length = len(line.normalized)
            # 先判断「再加这一行是否超上限」：否则一个接近上限的缓冲再塞进
            # 一整行，会切出超过 max_chars 的块。
            if buffer and buffer_length + line_length > max_chars:
                flush()
            if not buffer:
                # 块的元数据取「这一块开始时」的章节，避免标题恰好落在块中间时
                # 把整块都标成下一章。
                buffer_meta = (chapter, section, content_type)
            buffer.append(line)
            buffer_length += line_length
            if buffer_length >= max_chars:
                flush()
        flush()

    # 尾块过短时并入前一块（仅限同一文件、合并后不超上限）
    merged: list[TextChunk] = []
    for chunk in chunks:
        if (
            merged
            and len(chunk.normalized) < min_chars
            and merged[-1].file_id == chunk.file_id
            and len(merged[-1].normalized) + len(chunk.normalized) <= max_chars
        ):
            previous = merged[-1]
            previous.segments.extend(chunk.segments)
            previous.normalized += chunk.normalized
            previous.text += "\n" + chunk.text
            if chunk.section and chunk.section not in previous.section.split("；"):
                previous.section = "；".join(
                    item for item in (previous.section, chunk.section) if item
                )
            continue
        merged.append(chunk)
    # 合并短块会改变后续块的全局偏移，统一按文件重新累计
    cursor: dict[str, int] = {}
    for chunk in merged:
        chunk.stream_start = cursor.get(chunk.file_id, 0)
        cursor[chunk.file_id] = chunk.stream_start + len(chunk.text) + 1
    return merged


def _segments_from_lines(lines: list[_Line]) -> list[ChunkSegment]:
    """把连续的若干行合并成按 block 分组的原文片段。"""
    segments: list[ChunkSegment] = []
    current_block: BlockRef | None = None
    start = end = 0
    for line in lines:
        if line.block is not current_block:
            if current_block is not None:
                segments.append(_make_segment(current_block, start, end))
            current_block = line.block
            start = line.start
            end = line.end
        else:
            end = line.end
    if current_block is not None:
        segments.append(_make_segment(current_block, start, end))
    return segments
