"""从 PDF 页面提取「每行文字的位置与字号」，供页眉页脚判定使用。

文本规则（见 app/furniture.py）只能看见行的先后顺序，分不清「顶端那一行是页眉
还是正文首行」。这里用 pypdf 的 ``visitor_text`` 回调拿每个文字片的基线坐标和
字号，再与 ``extract_text`` 的分行结果对齐，得到每一行的：

- ``y``：文字基线在页面坐标系里的纵坐标（PDF 原点在左下，``0`` 为底边）；
- ``font_size``：换算过 ``Tm`` / ``Cm`` 缩放后的实际字号。

只做提取，不做判定；判定留在家具模块，便于单元测试不依赖 PDF 文件。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# 坐标/字号保留的小数位（PDF 用户空间单位，约 1/72 英寸）
_ROUND = 2


@dataclass(frozen=True)
class LineGeometry:
    y: float
    font_size: float
    x: float = 0.0


@dataclass(frozen=True)
class PageGeometry:
    height: float
    # 与 page.text.splitlines() 一一对应；空行/无法定位的行为 None
    lines: list[LineGeometry | None]


@dataclass(frozen=True)
class TextFragment:
    """一个文字片的位置与内容，用于重建表格行。"""

    text: str
    x: float
    y: float
    font_size: float


def _fragment_geometry(cm, tm, font_size) -> LineGeometry | None:
    """把一个文字片的变换矩阵换算成（基线纵坐标, 实际字号, 横坐标）。"""
    scale_y = math.hypot(float(tm[2]), float(tm[3]))
    cm_scale = math.hypot(float(cm[0]), float(cm[1]))
    if cm_scale <= 0:
        return None
    # 文字片基线在页面坐标系里的位置：先经 Tm，再经 Cm 平移
    y = float(tm[4]) * float(cm[1]) + float(tm[5]) * float(cm[3]) + float(cm[5])
    x = float(tm[4]) * float(cm[0]) + float(tm[5]) * float(cm[2]) + float(cm[4])
    size = (font_size or 0.0) * scale_y * cm_scale
    if size <= 0:
        return None
    return LineGeometry(
        y=round(y, _ROUND), font_size=round(size, 2), x=round(x, _ROUND)
    )


# 同一行的纵坐标容差：PDF 各列文字的基线常有 1～2pt 的偏差
_ROW_Y_TOLERANCE = 3.0
# 估算文字片宽度时，按“中文 1 em、ASCII 0.5 em、空格 0.25 em”折算
def _text_width(text: str, font_size: float) -> float:
    width = 0.0
    for char in text:
        if char.isspace():
            width += 0.25
        elif ord(char) < 128:
            width += 0.5
        else:
            width += 1.0
    return width * max(font_size, 1.0)


def _reconstruct_table_rows(fragments: list[TextFragment]) -> str | None:
    """把同一行里水平分离的文字片按 X 排序，用 ``\\t`` 拼接成表格行。

    只有页面存在**明显多列结构**（至少两行各有 2 个以上列间隙）时才重建；
    普通正文即使被提取成多个文字片，也不会被插入制表符。坐标异常或重建后
    行数与原文本不一致时返回 None，调用方安全退回 ``extract_text`` 的原文。
    """
    if not fragments:
        return None

    ordered = sorted(fragments, key=lambda item: (-item.y, item.x))
    rows: list[dict] = []
    for fragment in ordered:
        if rows and abs(rows[-1]["y"] - fragment.y) <= _ROW_Y_TOLERANCE:
            rows[-1]["items"].append(fragment)
        else:
            rows.append({"y": fragment.y, "items": [fragment]})

    rebuilt: list[str] = []
    table_like_rows = 0
    for row in rows:
        items = sorted(row["items"], key=lambda item: item.x)
        cells: list[list[str]] = [[]]
        previous_end: float | None = None
        previous_size = items[0].font_size if items else 10.0
        for item in items:
            text = item.text.strip()
            if not text:
                continue
            gap = item.x - previous_end if previous_end is not None else 0.0
            threshold = max(8.0, min(previous_size, item.font_size or previous_size) * 1.2)
            if previous_end is not None and gap > threshold:
                cells.append([])
            cells[-1].append(text)
            previous_end = item.x + _text_width(text, item.font_size)
            previous_size = item.font_size
        cells = [cell for cell in cells if cell]
        if len(cells) >= 2:
            table_like_rows += 1
        rebuilt.append("\t".join("".join(cell) for cell in cells))

    # 少于两行具备多列结构：按普通正文处理，不改变原提取结果
    if table_like_rows < 2:
        return None
    return "\n".join(rebuilt)


def extract_page_text_and_geometry(pdf_page) -> tuple[str, PageGeometry | None]:
    """返回（页面正文, 几何信息）。坐标系不常规时几何信息为 None。

    只调用一次 ``extract_text``，正文与几何信息同源，避免重复解析。
    """
    try:
        height = float(pdf_page.mediabox.height)
    except Exception:
        height = 0.0
    # 旋转 90/270 的页面里文字坐标轴与「上下」不对应，宁可不做几何判定
    try:
        rotate = int(pdf_page.get("/Rotate", 0) or 0) % 360
    except Exception:
        rotate = 0
    if height <= 0 or rotate in (90, 270):
        return pdf_page.extract_text() or "", None

    collected: list[tuple[str, LineGeometry | None]] = []
    fragments: list[TextFragment] = []
    buffer: list[str] = []
    anchor: LineGeometry | None = None

    def visitor(text, cm, tm, font_dict, font_size):  # noqa: ANN001 - pypdf 回调签名
        nonlocal buffer, anchor
        if not text:
            return
        geometry = _fragment_geometry(cm, tm, font_size) if text.strip() else None
        if geometry is not None:
            for offset, segment in enumerate(text.split("\n")):
                if segment.strip():
                    fragments.append(
                        TextFragment(
                            text=segment,
                            x=geometry.x,
                            # 多行文字片的后继行按行高下移，保证同一行仍能聚在一起
                            y=geometry.y - offset * geometry.font_size * 1.2,
                            font_size=geometry.font_size,
                        )
                    )
        if text.strip() and anchor is None:
            anchor = geometry
        segments = text.split("\n")
        buffer.append(segments[0])
        for segment in segments[1:]:
            collected.append(("".join(buffer).strip(), anchor))
            buffer = [segment]
            anchor = None
    text = pdf_page.extract_text(visitor_text=visitor) or ""
    if buffer and "".join(buffer).strip():
        collected.append(("".join(buffer).strip(), anchor))

    # 回调拼出的行序必须与 extract_text 的分行完全一致；不一致说明该字体
    # 编码让两者不同步，此时放弃几何信息、退回纯文本规则（宁可不删也不误删）。
    reconstructed = [line for line, _ in collected if line]
    extracted = text.splitlines()
    original = [line.strip() for line in extracted if line.strip()]
    if reconstructed != original:
        return text, None

    # PDF 表格行重建：同一 Y 上的多个水平分离列按 X 排序，用制表符拼接，
    # 避免 pypdf 纯文本流把「项目名称 / 单位 / 数量 / 单价」串成一行难以切分。
    table_text = _reconstruct_table_rows(fragments)
    if table_text is not None and table_text != "\n".join(original):
        rebuilt_lines = table_text.splitlines()
        if len(rebuilt_lines) == len(original):
            text = table_text
            # 行数不变时几何信息仍逐行对应；原文有空白行被重建省略时放弃几何，
            # 避免页眉页脚的位置判定错位。
            if len(extracted) != len(rebuilt_lines):
                return text, None

    # 按 splitlines 的空行位置回填，使 lines 与 splitlines() 逐行对应
    pending = iter([geometry for line, geometry in collected if line])
    lines: list[LineGeometry | None] = []
    for line in extracted:
        lines.append(next(pending, None) if line.strip() else None)
    return text, PageGeometry(height=height, lines=lines)
