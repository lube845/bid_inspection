"""报价清单逐项比对（商务标 / 工程量清单）.

投标总报价只能回答「报了多少」；围标串标最有说服力的报价证据在**清单明细**里：

- 两家企业的逐项单价大片相同（甚至保留同样的两位小数），而市场价格本不该如此集中；
- 两家在不同分项上出现**同一个算术错误**（错，且错得一样）——这几乎只可能来自
  同一份底稿。

数据来源：DOCX 与 PDF 解析出的文本块。表格已被解析器转成「一行一条、单元格用
制表符分隔」的形式，这里按行识别「项目名称 → 单价」的配对，用项目名称做跨企业
对齐键（规范化后匹配，允许少量差异）。

限制（写进证据说明，避免被当成定论）：只处理能稳定识别的行式清单；嵌套合并单元格、
纯图片清单、`工程量清单` 的专业计价文件（GBQ 等）不在覆盖范围内。
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field

from app.analysis.base import EvidenceDraft
from app.analysis.sources import BlockRef, BlockSpan
from app.models.enums import EvidenceType, RiskLevel
from app.utils.text import fold_for_match, normalize_item_name

# 行内单价识别：形如「1  土方开挖  1200  12.50」或「土方开挖\t12.50元」
# 小数优先。整数也接受（工程量清单里「钢筋制安 4200」很常见），但只有在
# 整行没有小数时才启用——否则「序号 1 / 数量 100」会被误当成单价。
_PRICE_TOKEN = re.compile(r"(?:^|[\t\s|])(\d{1,9}(?:\.\d{1,4})?)(?=$|[\t\s|元])")
_ROW_SPLIT = re.compile(r"[\t|]+|\s{2,}")
# 这些词出现在行里说明是表头或合计行，不做单品比价
_HEADER_WORDS = (
    "序号",
    "项目名称",
    "分项名称",
    "清单项目",
    "单位",
    "数量",
    "单价",
    "合价",
    "合计",
    "小计",
    "备注",
    "规格",
    "型号",
)


@dataclass
class LineItem(BlockSpan):
    """清单里的一行：项目名称 + 单价。"""

    company_id: str
    company_name: str
    key: str  # 规范化后的项目名称，用作跨企业对齐键
    raw_name: str
    unit_price: float
    block: BlockRef
    start: int
    end: int
    quantity: float | None = None
    line_total: float | None = None
    unit: str | None = None


@dataclass
class ItemComparison:
    """两家企业在同一项目上的单价对照。"""

    key: str
    name: str
    item_a: LineItem
    item_b: LineItem
    same_price: bool
    relative_diff: float


@dataclass
class LineItemReport:
    comparisons: list[ItemComparison] = field(default_factory=list)

    @property
    def shared_count(self) -> int:
        return len(self.comparisons)

    @property
    def identical_count(self) -> int:
        return sum(1 for item in self.comparisons if item.same_price)

    @property
    def identical_ratio(self) -> float:
        return self.identical_count / self.shared_count if self.shared_count else 0.0


@dataclass
class ProportionalComparison:
    """两家企业在同一分项上的单价比值。"""

    key: str
    name: str
    item_a: LineItem
    item_b: LineItem
    ratio: float
    matched: bool


@dataclass
class ProportionalReport:
    """逐项单价「等比例系数浮动」的比对结果。

    ``ratio_median`` 是两家共同分项单价比值（乙 / 甲）的中位数；``matched``
    是比值落在中位数相对容差内的分项。占比与条数在证据构建时再设门槛。
    """

    comparisons: list[ProportionalComparison] = field(default_factory=list)
    ratio_median: float = 0.0
    tolerance: float = 0.01

    @property
    def shared_count(self) -> int:
        return len(self.comparisons)

    @property
    def matched_count(self) -> int:
        return sum(1 for item in self.comparisons if item.matched)

    @property
    def matched_ratio(self) -> float:
        return self.matched_count / self.shared_count if self.shared_count else 0.0


def _optional_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def price_rows_to_line_items(
    company_id: str, company_name: str, rows: list[dict]
) -> dict[str, LineItem]:
    """把导入的价格 Excel 分项（``PriceItem``）转成统一的清单行。

    逐项单价雷同 / 等比例浮动与正文提取共用同一份 ``LineItem`` 结构，避免两套
    对齐与证据逻辑。价格 Excel 没有文本块，这里合成一个最小 ``BlockRef``，
    并尽量沿用 ``source_ref`` 里的文件与页码，让证据仍可回溯到原件。
    """
    items: dict[str, LineItem] = {}
    for row in rows:
        name = str(row.get("name") or "").strip()
        try:
            unit_price = float(row.get("unit_price"))
        except (TypeError, ValueError):
            continue
        if not name or unit_price <= 0:
            continue
        key = str(row.get("key") or normalize_item_name(name))
        if len(key) < 2 or key in items:
            continue
        ref = row.get("source_ref") or {}
        file_name = str(ref.get("filename") or ref.get("file_name") or "价格清单.xlsx")
        suffix = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else "xlsx"
        quantity = _optional_float(row.get("quantity"))
        line_total = _optional_float(row.get("line_total"))
        if line_total is None:
            line_total = _optional_float(ref.get("line_total"))
        block = BlockRef(
            company_id=company_id,
            company_name=company_name,
            file_id=str(ref.get("file_id") or ""),
            file_name=file_name,
            file_type=str(ref.get("file_type") or suffix),
            file_version=_as_int(ref.get("file_version"), 1),
            page_index=_as_int(ref.get("page_index"), 1),
            printed_page_number=ref.get("printed_page_number"),
            block_id=str(ref.get("block_id") or row.get("block_id") or row.get("id") or f"price-item-{key}"),
            block_index=_as_int(ref.get("block_index"), 0),
            content=name,
            normalized=name,
            block_type=str(ref.get("block_type") or "table"),
            section_path=ref.get("section_path"),
            sheet_name=ref.get("sheet_name"),
            extraction_method=str(ref.get("extraction_method") or "native"),
        )
        items[key] = LineItem(
            company_id=company_id,
            company_name=company_name,
            key=key,
            raw_name=name,
            unit_price=unit_price,
            block=block,
            start=_as_int(row.get("start"), 0),
            end=_as_int(row.get("end"), len(name)),
            quantity=quantity,
            line_total=line_total,
            unit=str(row.get("unit") or "").strip() or None,
        )
    return items


def _strip_header_noise(cells: list[str]) -> list[str]:
    return [cell for cell in cells if cell and not any(word in cell for word in _HEADER_WORDS)]


def _row_cells(line: str) -> list[str]:
    return [cell.strip() for cell in _ROW_SPLIT.split(line) if cell.strip()]


def _parse_row(
    line: str,
    company_id: str,
    company_name: str,
    block: BlockRef,
    *,
    line_start: int = 0,
    offsets: list[int] | None = None,
) -> LineItem | None:
    """从一行里拆出「项目名称 + 单价」。

    规则：行内至少有一个小数形式的数字，取**最后一个**小数作为单价
    （清单列序通常是 名称 / 单位 / 数量 / 单价 / 合价，单价之后可能还有合价，
    所以优先取倒数第二个若其也是小数，否则取最后一个）。名称为单价左侧、
    去掉纯数字单元格后的最长中文片段。
    """
    if "\t" not in line and "  " not in line:
        return None
    cells = _strip_header_noise(_row_cells(line))
    if len(cells) < 2:
        return None

    tokens = [
        (index, match.group(1))
        for index, cell in enumerate(cells)
        for match in [_PRICE_TOKEN.fullmatch(f" {cell}")]
        if match
    ]
    if not tokens:
        return None
    # 小数优先：只要行内出现小数，就只在小数里挑，序号/数量/整额合价都被排除
    decimals = [(index, value) for index, value in tokens if "." in value]
    price_positions = [
        (index, float(value)) for index, value in (decimals or tokens)
    ]

    # 优先取「倒数第二个小数」：倒数第一个往往是合价
    position, unit_price = price_positions[-2] if len(price_positions) >= 2 else price_positions[-1]
    if unit_price <= 0:
        return None

    name_cells = [
        (index, cell)
        for index, cell in enumerate(cells)
        if index < position and re.search(r"[一-鿿]{2,}", cell)
    ]
    if not name_cells:
        return None
    name_index, raw_name = max(name_cells, key=lambda pair: len(pair[1]))
    # 对齐键剥离「1. / （一）/ A1.」等序号前缀；展示名仍保留原文。
    key = normalize_item_name(raw_name)
    # 名称太短（如「其他」）无法可靠对齐，跳过
    if len(key) < 2:
        return None

    # raw_name 来自「折叠兼容字符」后的文本，必须用同一份文本定位，
    # 再映射回原文偏移；直接在原文里 find 会因为康熙部首而找不到。
    position_in_line = line.find(raw_name)
    if position_in_line < 0:
        position_in_line = 0
    if offsets:
        folded_start = line_start + position_in_line
        folded_end = folded_start + len(raw_name)
        folded_start = max(0, min(folded_start, len(offsets) - 1))
        folded_end = max(folded_start + 1, min(folded_end, len(offsets)))
        start = offsets[folded_start]
        end = offsets[folded_end - 1] + 1
    else:  # pragma: no cover - 仅在调用方未提供映射时兜底
        start = block.content.find(raw_name)
        start = 0 if start < 0 else start
        end = start + len(raw_name)
    # 数量：名称与单价之间的数字（多个时取最后一个，跳过序号在名称前的情况）
    quantity = None
    quantity_index = None
    between = [
        (index, value)
        for index, value in tokens
        if name_index < index < position
    ]
    if between:
        quantity_index, quantity_raw = between[-1]
        quantity = _optional_float(quantity_raw)
    # 合价：单价之后的第一个数字
    after = [(index, value) for index, value in tokens if index > position]
    line_total = _optional_float(after[0][1]) if after else None
    # 单位：名称与数量/单价之间的短文本单元格
    unit = None
    unit_end = quantity_index if quantity_index is not None else position
    for index in range(name_index + 1, unit_end):
        cell = cells[index]
        if any(index == token_index for token_index, _ in tokens):
            continue
        if 0 < len(cell) <= 12:
            unit = cell
            break
    return LineItem(
        company_id=company_id,
        company_name=company_name,
        key=key,
        raw_name=raw_name,
        unit_price=unit_price,
        block=block,
        start=start,
        end=end,
        quantity=quantity,
        line_total=line_total,
        unit=unit,
    )


def extract_line_items(blocks: list[BlockRef]) -> dict[str, LineItem]:
    """抽取一家企业的清单行，同一项目名称保留第一条。"""
    items: dict[str, LineItem] = {}
    for block in blocks:
        # 折叠兼容字符后再按行解析（PDF 常把汉字映射成康熙部首）。折叠是逐字符
        # 1:1 的，因此行内偏移可以映射回原文偏移。
        text, offsets = fold_for_match(block.content)
        cursor = 0
        # 用 keepends=True 取得含换行符的原始行，游标才与文本下标一致
        # （\r\n 会被普通 splitlines 当成一个分隔符，长度不能靠 +1 推算）。
        for raw_line in text.splitlines(keepends=True):
            line = raw_line.rstrip("\r\n")
            item = _parse_row(
                line,
                block.company_id,
                block.company_name,
                block,
                line_start=cursor,
                offsets=offsets,
            )
            if item and item.key not in items:
                items[item.key] = item
            cursor += len(raw_line)
    return items


def compare_line_items(
    items_a: dict[str, LineItem],
    items_b: dict[str, LineItem],
    *,
    tolerance: float = 0.0001,
) -> LineItemReport:
    """按项目名称对齐两家企业的单价，统计完全相同/近乎相同的条数。"""
    report = LineItemReport()
    for key in items_a.keys() & items_b.keys():
        item_a, item_b = items_a[key], items_b[key]
        if item_a.unit_price <= 0 or item_b.unit_price <= 0:
            continue
        diff = abs(item_a.unit_price - item_b.unit_price) / max(
            abs(item_a.unit_price), abs(item_b.unit_price)
        )
        report.comparisons.append(
            ItemComparison(
                key=key,
                name=item_a.raw_name,
                item_a=item_a,
                item_b=item_b,
                same_price=diff <= tolerance,
                relative_diff=round(diff, 6),
            )
        )
    report.comparisons.sort(key=lambda item: (not item.same_price, item.name))
    return report


def build_line_item_evidence(
    report: LineItemReport,
    *,
    min_shared: int,
    min_identical: int,
    min_ratio: float,
) -> EvidenceDraft | None:
    """逐项单价雷同达到门槛时生成一条证据。

    门槛三项同时满足才算异常：足够多的共同分项（避免只有 1-2 项的小表）、
    足够多的完全相同条数、足够高的相同比例。只比「比例」会被只有两三行的
    小表刷成 100%，所以条数是必须的。
    """
    if report.shared_count < min_shared or report.identical_count < min_identical:
        return None
    if report.identical_ratio < min_ratio:
        return None

    identical = [item for item in report.comparisons if item.same_price]
    names = "、".join(item.name for item in identical[:5])
    more = " 等" if len(identical) > 5 else ""
    severity = (
        RiskLevel.HIGH.value
        if report.identical_ratio >= 0.8 and report.identical_count >= min_identical + 2
        else RiskLevel.MEDIUM.value
    )
    first = identical[0]
    return EvidenceDraft(
        evidence_type=EvidenceType.PRICE.value,
        subtype="line_item_duplicate",
        severity=severity,
        summary=(
            f"{first.item_a.company_name} 与 {first.item_b.company_name} 的报价清单中，"
            f"{report.shared_count} 个共同分项里有 {report.identical_count} 项单价完全相同"
            f"（{report.identical_ratio:.0%}）：{names}{more}"
        ),
        evidence_data={
            "rule": "line_item_duplicate",
            "rule_label": RULE_LABEL,
            "shared_count": report.shared_count,
            "identical_count": report.identical_count,
            "identical_ratio": round(report.identical_ratio, 4),
            "items": [
                {
                    "name": item.name,
                    "same_price": item.same_price,
                    "unit_price_a": item.item_a.unit_price,
                    "unit_price_b": item.item_b.unit_price,
                    "relative_diff": item.relative_diff,
                    "source_a": item.item_a.source,
                    "source_b": item.item_b.source,
                }
                for item in report.comparisons[:50]
            ],
            "note": (
                "逐项单价由正文/表格行自动识别，只覆盖可稳定解析的行式清单；"
                "单价相同也可能源于同一套市场定额，需结合清单来源与工程量核实。"
            ),
        },
        source_a=first.item_a.source,
        source_b=first.item_b.source,
    )


def compare_proportional(
    items_a: dict[str, LineItem],
    items_b: dict[str, LineItem],
    *,
    tolerance: float = 0.01,
) -> ProportionalReport:
    """按项目名称对齐后，统计两家单价比值的中位数与围绕中位数的命中情况。

    比值 ``r_i = price_b / price_a``。只有双方单价均大于 0 的分项参与，
    避免「未报价 / 0 元」把中位数带偏。
    """
    ratios: list[tuple[str, LineItem, LineItem, float]] = []
    for key in items_a.keys() & items_b.keys():
        item_a, item_b = items_a[key], items_b[key]
        if item_a.unit_price <= 0 or item_b.unit_price <= 0:
            continue
        ratios.append((key, item_a, item_b, item_b.unit_price / item_a.unit_price))

    report = ProportionalReport(tolerance=tolerance)
    if not ratios:
        return report

    median = statistics.median(ratio for _, _, _, ratio in ratios)
    report.ratio_median = round(median, 6)
    for key, item_a, item_b, ratio in ratios:
        # 中位数必然 > 0（所有单价 > 0），无需额外兜底
        matched = abs(ratio - median) / median <= tolerance
        report.comparisons.append(
            ProportionalComparison(
                key=key,
                name=item_a.raw_name,
                item_a=item_a,
                item_b=item_b,
                ratio=round(ratio, 6),
                matched=matched,
            )
        )
    report.comparisons.sort(key=lambda item: (not item.matched, item.name))
    return report


def build_proportional_evidence(
    report: ProportionalReport,
    *,
    min_shared: int,
    min_ratio_diff: float,
    min_count: int,
    min_ratio: float,
) -> EvidenceDraft | None:
    """逐项单价「等比例系数浮动」达到门槛时生成一条高风险证据。

    命中条件（全部满足）：
    - 共同分项数 >= ``min_shared``；
    - 比值中位数偏离 1.0 至少 ``min_ratio_diff``（排除单纯「价格相近」）；
    - 围绕中位数的命中条数 >= ``min_count`` 且占比 >= ``min_ratio``。

    这表示两家在不同分项上并非逐项相同，而是整份单价表被同一个系数缩放，
    常见于套用同一份底稿后统一调价。
    """
    if report.shared_count < min_shared:
        return None
    median = report.ratio_median
    if median <= 0 or abs(median - 1.0) < min_ratio_diff:
        return None
    if report.matched_count < min_count or report.matched_ratio < min_ratio:
        return None

    matched = [item for item in report.comparisons if item.matched]
    # 代表性对照样本：命中项优先，按名称取前 20 条；未命中项最多补 5 条，
    # 方便复核人看到「哪些没有跟随同一系数」。
    samples = matched[:20]
    if len(samples) < 20:
        samples += [item for item in report.comparisons if not item.matched][: 20 - len(samples)]
    first = matched[0]
    return EvidenceDraft(
        evidence_type=EvidenceType.PRICE.value,
        subtype="line_item_proportional",
        severity=RiskLevel.HIGH.value,
        summary=(
            f"{first.item_a.company_name} 与 {first.item_b.company_name} 的 "
            f"{report.shared_count} 个共同分项中，{report.matched_count} 项单价"
            f"围绕 {median:.4f} 倍系数浮动（占 {report.matched_ratio:.0%}）："
            f"例如 {first.name} 由 {first.item_a.unit_price:,.4f} 元变为 "
            f"{first.item_b.unit_price:,.4f} 元"
        ),
        evidence_data={
            "rule": "line_item_proportional",
            "rule_label": PROPORTIONAL_RULE_LABEL,
            "ratio_median": median,
            "matched_count": report.matched_count,
            "shared_count": report.shared_count,
            "matched_ratio": round(report.matched_ratio, 4),
            "tolerance": report.tolerance,
            "items": [
                {
                    "name": item.name,
                    "ratio": item.ratio,
                    "matched": item.matched,
                    "unit_price_a": item.item_a.unit_price,
                    "unit_price_b": item.item_b.unit_price,
                    "source_a": item.item_a.source,
                    "source_b": item.item_b.source,
                }
                for item in samples
            ],
            "note": (
                "比值 = 乙企业单价 / 甲企业单价。整表单价呈同一系数缩放可能源于"
                "套用同一份报价底稿；也可能来自统一调价，需结合清单来源与工程量核实。"
            ),
        },
        source_a=first.item_a.source,
        source_b=first.item_b.source,
    )


RULE_LABEL = "逐项单价雷同"
PROPORTIONAL_RULE_LABEL = "逐项单价等比例浮动"
