"""页眉、页脚、页码过滤。

PDF 提取会把每页顶端的页眉、底端的页脚和页码一起抽进正文。这些行进入分块后
有两个害处：本身会被当成正文参与比对，两家用同一套模板时还会凭空制造「雷同
证据」。这里在切块前按行剔除：

1. 明确是页码的行（``第 1 页 共 10 页``、``Page 1 of 10``），任意位置都删；
2. 页面顶端 / 底端、在多数页面重复出现的行删掉；
3. 顶端 / 底端带修饰的页码（``- 1 -``、``1/10``、``iv``）删掉。

判定细节是为了不误删正文：

- 「重复」按去掉数字后的文本比较（页码、文档编号每页不同），但只认页面最外侧
  的一两行，正文里反复出现的句子不会被当成页眉；
- 需要多数页面（≥60%，且至少 3 页）都出现，两页文档里顶端行更像章节标题；
- 「第 1 章 …」「一、 …」「1.1 …」这类章节标题直接放行，不参与判定；
- 裸数字（``1000000``、``13800138000``）不当页码：金额、电话太常见；
- 只有两三行的页面（如章节分隔页）不做位置推断，否则会把整页删空。

4. 有 PDF 坐标时（见 app/pdfgeom.py），再看第 4 条：落在上下边距内、字号又
   小于正文主体的行删掉。这条能补上文本规则的漏洞——每页只有一个裸数字
   ``1`` ``2`` ``3`` 的页脚，文本规则为了不误删金额/电话不敢删，但它在页面
   最底部、字号也偏小，几何上一眼就能判定。

DOCX 的页眉页脚不在正文 XML 里，解析时本就不会读到；DOCX / TXT 也没有 PDF 那种
逐页渲染，因此只做第 1 条，不做位置推断——否则「报价表最后一行是 1000000」这
类正文容易被误当成页码。
"""

from __future__ import annotations

import math
import re

# 与具体页码无关、只表达「这是第几页」的写法：出现在哪里都可以删
_UNAMBIGUOUS_PAGE_LINE = re.compile(
    r"""^
    (?:
        第\s*\d{1,4}\s*页(?:\s*[,，/／]?\s*共\s*\d{1,4}\s*页)?
      | 共\s*\d{1,4}\s*页\s*[,，/／]?\s*第\s*\d{1,4}\s*页
      | page\s*\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?
    )
    $""",
    re.IGNORECASE | re.VERBOSE,
)

# 只有出现在页面顶端 / 底端时才算页码：``- 1 -``、``1/10``、``· 3 ·``、``iv``。
# 不加任何修饰的裸数字 ``12345`` 太容易是正文（金额、电话），不在这里删。
_POSITIONAL_PAGE_LINE = re.compile(
    r"""^
    (?:
        [-–—－~·]+\s*\d{1,4}\s*[-–—－~·]*            # - 1 -、· 3 ·
      | \d{1,4}\s*[/／]\s*\d{1,4}                  # 1/10
      | [-–—－~·]+\s*[ivxlcdm]{1,7}\s*[-–—－~·]*    # - iv -
      | [ivxlcdm]{1,7}                             # iv（正文里几乎不出现）
    )
    $""",
    re.IGNORECASE | re.VERBOSE,
)

# 仅用于几何判定：1~4 位纯数字（页码最常见，金额/电话远长于 4 位）。单独的
# 纯数字在文本规则里不安全（见上），但「落在页边距带内 + 字号小于正文」时已
# 足够可信，可补上文本规则不敢删的裸数字页脚。
_BARE_PAGE_NUMBER = re.compile(r"^\d{1,4}$")

# 章节标题一律不当页眉页脚删：各页首行恰好是「第 N 章 …」时它满足「多数页
# 重复（去数字后）」的全部条件，却是实打实的正文
_HEADING_LINE = re.compile(
    r"""^\s*
    (?:
        第\s*[\d一二三四五六七八九十百零]+\s*[章节条篇部]
      | \d{1,2}(?:\.\d{1,2})*\s+\S
      | [一二三四五六七八九十]+\s*[、.．]
    )
    """,
    re.VERBOSE,
)

# 页眉页脚的行数上限：更长的行多半是正文，不参与「重复行」判定
_MAX_FURNITURE_LINE_CHARS = 80
# 一页至少 4 行才按位置删：只有两三行时首尾就是全部内容（章节分隔页）
_MIN_LINES_FOR_STATS = 4
# 两页也做重复判定：页眉页脚通常逐页重复；章节标题由 _HEADING_LINE 放行，
# 不会因为「第一行恰好都是第 N 章」被误删
_MIN_PAGES_FOR_REPEAT = 2
# 重复判定看每页最外侧几行（页眉页脚不一定正好是第一行）
_EDGE_DEPTH = 2
# 去掉数字后比较时只看最外侧一行：否则「第 1 章 项目概况」这类编号标题
# 若各章标题相同，会被误判成页眉
_FOLDED_DEPTH = 1

# 几何判定（仅 PDF，且能拿到坐标时）：页面上下边距各占页高的比例。页眉页脚
# 通常落在这两个带状区域内；带状区域之外的行即使字号小也不删，避免误删正文里的
# 小字注释。10% 对 A4 约 2.5cm，覆盖常见版心设置。
_MARGIN_RATIO = 0.10
# 字号比正文中位字号小于这个比例时，倾向判为页眉页脚（页码/页脚常比正文小）
_SMALL_FONT_RATIO = 0.92


def _fold(line: str) -> str:
    """空白折叠 + 小写，用于「原文完全相同」的比较。

    超过 ``_MAX_FURNITURE_LINE_CHARS`` 的行多半是正文段落，返回空串即不参与
    重复判定。
    """
    text = re.sub(r"\s+", " ", line).strip()
    if not text or len(text) > _MAX_FURNITURE_LINE_CHARS:
        return ""
    return text.casefold()


def _fold_digits(line: str) -> str:
    """在 ``_fold`` 基础上把数字统一成 ``#``：页码、文档编号每页不同，靠它才比得出来。

    只对页面最外侧一行生效（见 ``_FOLDED_DEPTH``），整行只有数字时不做替换——
    否则两页末尾各自的「1000000」「13800138000」都会变成 ``#``，被当成同一行
    页脚删掉。
    """
    text = _fold(line)
    if not text or not re.search(r"[^\W\d_]", text):
        return text
    return re.sub(r"\d+", "#", text)


def _edge_indexes(lines: list[str], depth: int) -> set[int]:
    indexes = [index for index, line in enumerate(lines) if line.strip()]
    if not indexes:
        return set()
    # 短页面（如 4 行）里「前 2 行 + 后 2 行」会覆盖整页，正文也会被当成
    # 重复页眉页脚删掉。页数不足以留出中间行时，边缘只取 1 行。
    depth = min(depth, max(1, (len(indexes) - 1) // 2))
    return set(indexes[:depth]) | set(indexes[-depth:])


def _count_pages(lines_list: list[list[str]], key_fn, depth: int) -> dict[str, int]:
    counts: dict[str, int] = {}
    for lines in lines_list:
        if sum(1 for line in lines if line.strip()) < _MIN_LINES_FOR_STATS:
            continue
        for index in _edge_indexes(lines, depth):
            key = key_fn(lines[index])
            if key:
                counts[key] = counts.get(key, 0) + 1
    return counts


def _repeated_edge_keys(lines_list: list[list[str]]) -> tuple[set[str], set[str]]:
    """返回（原文重复的键, 去数字后重复的键）。"""
    pages = len(lines_list)
    threshold = max(2, math.ceil(pages * 0.6))
    exact = {k for k, c in _count_pages(lines_list, _fold, _EDGE_DEPTH).items() if c >= threshold}
    folded = {
        k for k, c in _count_pages(lines_list, _fold_digits, _FOLDED_DEPTH).items()
        if c >= threshold
    }
    return exact, folded


def _filter_lines(
    lines: list[str],
    exact: set[str],
    folded: set[str],
    *,
    positional: bool,
) -> list[str]:
    enough_lines = sum(1 for line in lines if line.strip()) >= _MIN_LINES_FOR_STATS
    edges = _edge_indexes(lines, _EDGE_DEPTH) if positional else set()
    first_last = _edge_indexes(lines, _FOLDED_DEPTH) if positional else set()
    kept: list[str] = []
    for index, line in enumerate(lines):
        text = line.strip()
        dropped = False
        if text and _HEADING_LINE.match(text):
            kept.append(line)
            continue
        if text and _UNAMBIGUOUS_PAGE_LINE.match(text):
            dropped = True
        elif text and positional and enough_lines:
            if index in edges and (
                _POSITIONAL_PAGE_LINE.match(text) or _fold(text) in exact
            ):
                dropped = True
            elif index in first_last and _fold_digits(text) in folded:
                dropped = True
        # 删掉的行留空行：空行是分段的依据，直接去掉会把前后两段粘在一起
        kept.append("" if dropped else line)
    return kept


def strip_page_numbers(pages: list[str]) -> list[str]:
    """只删写明的页码行（``第 1 页 共 10 页``）；适用于任何格式。"""
    return [
        "\n".join(_filter_lines(page.splitlines(), set(), set(), positional=False))
        for page in pages
    ]


def _body_font_size(lines_list: list[list[str]], geometry_list) -> float | None:
    """估计正文字号：各页落在页面中部（边距带之外）的行的字号中位数。

    返回 None 表示没有可用的几何信息。
    """
    samples: list[float] = []
    for lines, geometry in zip(lines_list, geometry_list):
        if geometry is None:
            continue
        upper = geometry.height * (1 - _MARGIN_RATIO)
        lower = geometry.height * _MARGIN_RATIO
        for line, link in zip(lines, geometry.lines):
            if not line.strip() or link is None:
                continue
            if lower <= link.y <= upper and link.font_size > 0:
                samples.append(link.font_size)
    if not samples:
        return None
    samples.sort()
    return samples[len(samples) // 2]


def _is_geometric_furniture(
    text: str,
    link,
    geometry,
    body_size: float | None,
    exact: set[str],
    folded: set[str],
) -> bool:
    """几何 + 佐证判定：行是否该按页眉页脚删掉。

    位置/字号只是必要条件（在上下边距带内、字号小于正文），还要有一条佐证，
    否则「页脚位置恰好有一行独立的小字正文（如表格小计）」会被误删：

    - 行本身是页码样式（``1``、``- 1 -``、``1/10``、``iv``）；
    - 或该行在多页重复（文本规则给出的 exact / folded 键）。

    正文里的小字注释若恰好落在边距带内、又不重复，则不满足佐证，予以保留。
    """
    if link is None or geometry is None or not text.strip():
        return False
    lower = geometry.height * _MARGIN_RATIO
    upper = geometry.height * (1 - _MARGIN_RATIO)
    if lower < link.y < upper:
        return False  # 不在页边距带内，是正文
    if body_size and link.font_size >= body_size * _SMALL_FONT_RATIO:
        return False  # 字号与正文相当，多半是压满版心的正文，不删
    return bool(
        _BARE_PAGE_NUMBER.match(text)
        or _POSITIONAL_PAGE_LINE.match(text)
        or _fold(text) in exact
        or _fold_digits(text) in folded
    )


def strip_page_furniture(
    pages: list[str],
    geometry: list | None = None,
) -> list[str]:
    """删页眉、页脚与页码（含位置推断），用于逐页提取的 PDF。

    ``geometry`` 为与 ``pages`` 等长的 ``PageGeometry`` 列表（见 app/pdfgeom.py），
    提供时额外启用字号 + 纵向坐标判定。页数不变；返回的页面文本可直接切块。
    """
    if not pages:
        return list(pages)
    pages_lines = [page.splitlines() for page in pages]
    if len(pages) >= _MIN_PAGES_FOR_REPEAT:
        exact, folded = _repeated_edge_keys(pages_lines)
    else:
        exact, folded = set(), set()

    geometry_list = list(geometry) if geometry else [None] * len(pages)
    if len(geometry_list) < len(pages):
        geometry_list += [None] * (len(pages) - len(geometry_list))
    body_size = _body_font_size(pages_lines, geometry_list) if geometry else None

    cleaned: list[str] = []
    for lines, geom in zip(pages_lines, geometry_list):
        kept = _filter_lines(lines, exact, folded, positional=True)
        if geom is not None:
            for index, line in enumerate(kept):
                if not line.strip() or _HEADING_LINE.match(line.strip()):
                    continue
                link = geom.lines[index] if index < len(geom.lines) else None
                if _is_geometric_furniture(line, link, geom, body_size, exact, folded):
                    kept[index] = ""
        cleaned.append("\n".join(kept))
    return cleaned
