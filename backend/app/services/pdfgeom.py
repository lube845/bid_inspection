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


@dataclass(frozen=True)
class PageGeometry:
    height: float
    # 与 page.text.splitlines() 一一对应；空行/无法定位的行为 None
    lines: list[LineGeometry | None]


def _fragment_geometry(cm, tm, font_size) -> LineGeometry | None:
    """把一个文字片的变换矩阵换算成（基线纵坐标, 实际字号）。"""
    scale_y = math.hypot(float(tm[2]), float(tm[3]))
    cm_scale = math.hypot(float(cm[0]), float(cm[1]))
    if cm_scale <= 0:
        return None
    # 文字片基线在页面坐标系里的位置：先经 Tm，再经 Cm 平移
    y = float(tm[4]) * float(cm[1]) + float(tm[5]) * float(cm[3]) + float(cm[5])
    size = (font_size or 0.0) * scale_y * cm_scale
    if size <= 0:
        return None
    return LineGeometry(y=round(y, _ROUND), font_size=round(size, 2))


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
    buffer: list[str] = []
    anchor: LineGeometry | None = None

    def visitor(text, cm, tm, font_dict, font_size):  # noqa: ANN001 - pypdf 回调签名
        nonlocal buffer, anchor
        if not text:
            return
        if text.strip() and anchor is None:
            anchor = _fragment_geometry(cm, tm, font_size)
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

    # 按 splitlines 的空行位置回填，使 lines 与 splitlines() 逐行对应
    pending = iter([geometry for line, geometry in collected if line])
    lines: list[LineGeometry | None] = []
    for line in extracted:
        lines.append(next(pending, None) if line.strip() else None)
    return text, PageGeometry(height=height, lines=lines)
