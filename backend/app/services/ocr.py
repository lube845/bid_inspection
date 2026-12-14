"""OCR 提供方。

V1 接入百度智能云 OCR「通用文字识别（标准含位置版）」：

    识别接口：POST https://aip.baidubce.com/rest/2.0/ocr/v1/general
    鉴权接口：GET  https://aip.baidubce.com/oauth/2.0/token
               ?grant_type=client_credentials
               &client_id=<API Key>&client_secret=<Secret Key>
    接口文档：https://cloud.baidu.com/doc/OCR/s/vk3h7y58v

调用约定：

- 扫描版 PDF：使用 ``pdf_file``（base64）+ ``pdf_file_num`` 指定页码；
- 图片文件：使用 ``image``（base64）；
- 请求体为 ``application/x-www-form-urlencoded``，base64 之后必须再 urlencode；
- 单次请求的 base64 + urlencode 体积不能超过 8MB。

体积控制：base64 会把原始文件放大约 4/3，因此「单次 OCR 文件大小上限」按原始
文件计算（默认 6MB，最大 6MB），对应百度接口编码后的 8MB 硬限制。超过上限的
PDF 会先被拆成单页文件，再逐份上传识别，避免整份大文件被接口拒绝。

识别失败时返回 None（页面被标记为未识别），不伪造文本，也不中断整个文件的解析。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

BAIDU_OCR_ENDPOINT = "https://aip.baidubce.com/rest/2.0/ocr/v1/general"
BAIDU_TOKEN_ENDPOINT = "https://aip.baidubce.com/oauth/2.0/token"

# 百度通用文字识别支持的语言
BAIDU_LANGUAGE_TYPES = [
    "CHN_ENG",
    "ENG",
    "JAP",
    "KOR",
    "FRE",
    "SPA",
    "POR",
    "GER",
    "ITA",
    "RUS",
]

# 原始文件体积上限：base64 之后约放大 4/3，再留一点 urlencode 的余量
MAX_RAW_FILE_MB = 6


class OCRError(Exception):
    """OCR 调用或配置错误。"""


class OCRProvider(ABC):
    """OCR 提供方接口。

    未启用 OCR 或识别失败时返回 None，扫描页会被标记为「空白/需 OCR」，
    文件状态为部分成功，不会伪造识别文本。
    """

    #: 供界面展示的提供方名称
    name: str = "OCR"

    @abstractmethod
    def extract_text(self, file_path: Path, page_index: int) -> str | None:
        raise NotImplementedError

    def extract_pages(
        self, file_path: Path, page_indexes: list[int]
    ) -> dict[int, str | None]:
        """批量识别多个页面。

        默认逐页调用 :meth:`extract_text`；支持批量上传的提供方可以重写，
        一次读取文件、拆分后再逐份上传，减少重复的磁盘与网络开销。
        """
        return {index: self.extract_text(file_path, index) for index in page_indexes}

    def describe(self) -> str:
        """当前识别器的状态说明，用于写入页面备注。"""
        return self.name


class NoopOCRProvider(OCRProvider):
    name = "OCR 未启用"

    def extract_text(self, file_path: Path, page_index: int) -> str | None:
        return None


# access_token 缓存：键为 (api_key, secret_key)，值为 (token, 过期时间戳)
_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}


def clear_token_cache() -> None:
    """清空 access_token 缓存（更换凭据或测试连接时调用）。"""
    _TOKEN_CACHE.clear()


def fetch_access_token(
    api_key: str, secret_key: str, timeout: int = 30, force: bool = False
) -> str:
    """获取百度 OCR 的 access_token，并按有效期缓存。"""
    api_key = (api_key or "").strip()
    secret_key = (secret_key or "").strip()
    if not api_key or not secret_key:
        raise OCRError("百度 OCR 需要同时配置 API Key 与 Secret Key")
    cache_key = (api_key, secret_key)
    cached = _TOKEN_CACHE.get(cache_key)
    if cached and not force and cached[1] > time.time() + 60:
        return cached[0]
    query = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": api_key,
            "client_secret": secret_key,
        }
    )
    request = urllib.request.Request(
        f"{BAIDU_TOKEN_ENDPOINT}?{query}", method="GET"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:300]
        raise OCRError(f"获取 access_token 失败（HTTP {exc.code}）：{detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OCRError(f"获取 access_token 网络请求失败：{exc}") from exc
    token = payload.get("access_token")
    if not token:
        message = payload.get("error_description") or payload.get("error") or "未知错误"
        raise OCRError(f"获取 access_token 失败：{message}")
    expires_in = int(payload.get("expires_in") or 3600)
    _TOKEN_CACHE[cache_key] = (token, time.time() + expires_in)
    return token


@dataclass
class PdfPart:
    """拆分出来的一个待识别文件。

    ``pages`` 是「原始页码 → 该文件内的页码」的映射；拆分后的文件通常只含
    一页，因此映射值固定为 1。
    """

    data: bytes
    pages: dict[int, int] = field(default_factory=dict)
    #: 该文件是从哪一页拆出来的（用于日志）
    origin: str = ""


def split_pdf_pages(path: Path, page_indexes: list[int], budget: int) -> list[PdfPart]:
    """把 PDF 中指定的页拆成单页文件，每个文件不超过 ``budget`` 字节。

    整份 PDF 直接上传时只需一次请求，但体积超过上限就会被接口拒绝；拆成单页
    文件后每页单独上传，既满足体积限制，也避免同一份数据被重复发送多次。
    """
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as exc:  # pragma: no cover - dependency is pinned
        raise OCRError("缺少 PDF 解析依赖 pypdf") from exc

    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise OCRError(f"PDF 无法打开: {exc}") from exc

    parts: list[PdfPart] = []
    total = len(reader.pages)
    for index in page_indexes:
        if index < 1 or index > total:
            continue
        try:
            writer = PdfWriter()
            writer.add_page(reader.pages[index - 1])
            buffer = io.BytesIO()
            writer.write(buffer)
            data = buffer.getvalue()
        except Exception as exc:
            logger.warning("拆分 PDF 第 %s 页失败：%s", index, exc)
            continue
        parts.append(PdfPart(data=data, pages={index: 1}, origin=f"第 {index} 页"))
    return parts


def fit_image(data: bytes, budget: int) -> bytes | None:
    """把图片压缩到不超过 ``budget`` 字节。

    扫描件的单页图片可能远超接口上限，这里按「先降质量、再等比缩小」的顺序
    压到限制以内；压不进去（例如尺寸极小但色彩极多）时返回 None，由调用方跳过。
    """
    if len(data) <= budget:
        return data
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - pillow 是运行依赖
        logger.warning("缺少 Pillow，超大图片无法压缩")
        return None
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:
        logger.info("图片解码失败：%s", exc)
        return None
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    quality = 85
    for _ in range(6):
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality)
        encoded = buffer.getvalue()
        if len(encoded) <= budget:
            return encoded
        quality = max(35, int(quality * 0.75))
    width, height = image.size
    for _ in range(6):
        width = max(64, int(width * 0.75))
        height = max(64, int(height * 0.75))
        buffer = io.BytesIO()
        image.resize((width, height)).save(buffer, format="JPEG", quality=60)
        encoded = buffer.getvalue()
        if len(encoded) <= budget:
            return encoded
    return None


def extract_page_images(path: Path, page_index: int) -> list[bytes]:
    """取出 PDF 某一页里内嵌的图片原始字节。

    扫描件的正文通常就是一整张图片；当单页 PDF 仍然超过体积上限时，可以把这些
    图片拆出来单独上传（必要时先压缩，见 :func:`fit_image`）。
    """
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - dependency is pinned
        raise OCRError("缺少 PDF 解析依赖 pypdf") from exc
    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise OCRError(f"PDF 无法打开: {exc}") from exc
    if page_index < 1 or page_index > len(reader.pages):
        return []
    page = reader.pages[page_index - 1]
    images: list[bytes] = []
    try:
        for image in page.images:
            data = image.data
            if data:
                images.append(bytes(data))
    except Exception as exc:  # 部分图片格式需要 Pillow 才能解码
        logger.info("读取第 %s 页内嵌图片失败：%s", page_index, exc)
    return images


# ---------------------------------------------------------------- 表格重建
# OCR 各家返回的坐标格式不同（bbox / 多边形 / location），但都可以归一到
# 「(text, x0, y0, x1, y1)」的统一矩形。这里用与 ``pdfgeom`` 相同的几何思路：
# 先按 y 聚成行，再按 x 排序，列间距超过阈值时插 ``\t``。

_ROW_Y_TOLERANCE = 3.0
_MIN_COLUMN_GAP = 8.0


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _box_from_value(value) -> tuple[float, float, float, float] | None:
    """从 bbox / box 多边形 / location / 显式 x0,y0,x1,y1 提取统一矩形。"""
    if isinstance(value, (list, tuple)):
        if len(value) >= 5:
            # 已经是 (text, x0, y0, x1, y1) 无标签元组：由调用方处理
            return None
        if len(value) == 4:
            numbers = [_num(item, float("nan")) for item in value]
            if all(item == item for item in numbers):
                return numbers[0], numbers[1], numbers[2], numbers[3]
        if len(value) >= 4 and all(
            isinstance(item, (list, tuple)) and len(item) >= 2 for item in value[:4]
        ):
            xs = [_num(item[0], float("nan")) for item in value]
            ys = [_num(item[1], float("nan")) for item in value]
            if all(item == item for item in xs + ys):
                return min(xs), min(ys), max(xs), max(ys)
        return None
    if isinstance(value, dict):
        box = value.get("bbox") or value.get("bounding_box") or value.get("box")
        if box is not None:
            parsed = _box_from_value(box)
            if parsed is not None:
                return parsed
        location = value.get("location") or value.get("rect")
        if isinstance(location, dict):
            left = _num(location.get("left"), float("nan"))
            top = _num(location.get("top"), float("nan"))
            width = _num(location.get("width"), 0.0)
            height = _num(location.get("height"), 0.0)
            if left == left and top == top:
                return left, top, left + width, top + height
        if all(key in value for key in ("x0", "y0", "x1", "y1")):
            return (
                _num(value.get("x0")),
                _num(value.get("y0")),
                _num(value.get("x1")),
                _num(value.get("y1")),
            )
    return None


def _coerce_block(block) -> tuple[str, float, float, float, float] | None:
    """把任意一条 OCR 文本块归一为 (text, x0, y0, x1, y1)。"""
    if isinstance(block, (list, tuple)) and len(block) >= 5:
        text = str(block[0] or "").strip()
        box = _box_from_value(list(block[1:5]))
        if text and box is not None:
            return text, *box
        return None
    if isinstance(block, dict):
        text = block.get("text") or block.get("words") or block.get("content")
        if not isinstance(text, str) or not text.strip():
            return None
        box = _box_from_value(block)
        if box is None:
            return None
        return text.strip(), *box
    return None


def reconstruct_ocr_tables(blocks) -> str:
    """把带坐标的 OCR 文本块重建为「制表符分隔」的表格文本。

    ``blocks`` 中每一项可以是 ``(text, x0, y0, x1, y1)``，或含
    ``text/words`` 与 ``bbox`` / ``box`` / ``location`` 的字典，与具体 OCR
    厂商无关。该函数的行为约定：

    - 至少两行存在多列结构：按行按列用 ``\t`` 拼接；
    - 否则视为普通正文：按阅读顺序（先上后下、先左后右）用换行拼接；
    - 空输入返回空字符串。
    """
    parsed = [item for item in (_coerce_block(block) for block in blocks or []) if item]
    if not parsed:
        return ""

    ordered = sorted(parsed, key=lambda item: (item[2], item[1]))
    rows: list[dict] = []
    for text, x0, y0, x1, y1 in ordered:
        height = y1 - y0
        tolerance = max(_ROW_Y_TOLERANCE, height * 0.5)
        if rows and abs(rows[-1]["y"] - y0) <= tolerance:
            rows[-1]["items"].append((text, x0, y0, x1, y1))
        else:
            rows.append({"y": y0, "items": [(text, x0, y0, x1, y1)]})

    rebuilt: list[str] = []
    table_like_rows = 0
    for row in rows:
        items = sorted(row["items"], key=lambda item: item[1])
        cells: list[list[str]] = [[]]
        previous_end: float | None = None
        previous_height = max(1.0, items[0][4] - items[0][2]) if items else 10.0
        for text, x0, y0, x1, y1 in items:
            height = max(1.0, y1 - y0)
            threshold = max(_MIN_COLUMN_GAP, min(previous_height, height) * 1.2)
            gap = x0 - previous_end if previous_end is not None else 0.0
            if previous_end is not None and gap > threshold:
                cells.append([])
            cells[-1].append(text)
            previous_end = x1
            previous_height = height
        cells = [cell for cell in cells if cell]
        if len(cells) >= 2:
            table_like_rows += 1
        rebuilt.append("\t".join("".join(cell) for cell in cells))

    # 少于两行具备多列结构：按普通正文处理，不插入制表符
    if table_like_rows < 2:
        return "\n".join(text for text, *_ in ordered)
    return "\n".join(rebuilt)


def _item_text(item: dict) -> str | None:
    for key in ("text", "words", "content", "word"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    words = item.get("words")
    if isinstance(words, list):
        parts = [
            str(word.get("words") if isinstance(word, dict) else word or "").strip()
            for word in words
        ]
        joined = "".join(part for part in parts if part)
        return joined or None
    return None


def _collect_text_and_blocks(value, texts: list[str], blocks: list[tuple]) -> None:
    """递归收集结构化响应里的文本与带坐标块。"""
    if isinstance(value, str):
        if value.strip():
            texts.append(value.strip())
        return
    if isinstance(value, dict):
        # 行对象里嵌套 word 列表时，word 的坐标比整行更细，优先使用
        nested = value.get("words")
        if (
            isinstance(nested, list)
            and nested
            and all(isinstance(word, dict) for word in nested)
            and all(_item_text(word) for word in nested)
        ):
            for word in nested:
                _collect_text_and_blocks(word, texts, blocks)
            return
        text = _item_text(value)
        if text:
            texts.append(text)
            box = _box_from_value(value)
            if box is not None:
                blocks.append((text, *box))
            return
        for key in ("blocks", "lines", "words_result", "items", "result", "pages"):
            if key in value:
                _collect_text_and_blocks(value[key], texts, blocks)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _collect_text_and_blocks(item, texts, blocks)


def _structured_text(value) -> str | None:
    """把结构化 OCR 响应片段统一成文本。

    所有文本块都有坐标时走表格重建；否则退化为按阅读顺序的换行文本。
    """
    texts: list[str] = []
    blocks: list[tuple] = []
    _collect_text_and_blocks(value, texts, blocks)
    if not texts:
        return None
    if len(blocks) == len(texts):
        text = reconstruct_ocr_tables(blocks)
    else:
        text = "\n".join(texts)
    return _normalize_structured_text(text).strip() or None


class _HTMLTableParser(HTMLParser):
    """把 HTML ``<table>`` 解析成制表符分隔的文本行。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._in_cell = False

    def handle_starttag(self, tag, attrs):  # noqa: ANN001 - HTMLParser 回调
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"}:
            if self._row is None:
                self._row = []
            self._cell = []
            self._in_cell = True
        elif tag == "br" and self._in_cell and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):  # noqa: ANN001 - HTMLParser 回调
        if tag in {"td", "th"} and self._row is not None:
            text = "".join(self._cell or []).strip()
            self._row.append(text)
            self._cell = None
            self._in_cell = False
        elif tag == "tr" and self._row is not None:
            if any(cell for cell in self._row):
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):  # noqa: ANN001 - HTMLParser 回调
        if self._in_cell and self._cell is not None:
            self._cell.append(data)

    def text(self) -> str:
        return "\n".join("\t".join(row) for row in self.rows)


_MARKDOWN_SEPARATOR = re.compile(r"^:?-{3,}:?$")
_MARKDOWN_CELL_SPLIT = re.compile(r"(?<!\\)\|")


def _split_markdown_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in _MARKDOWN_CELL_SPLIT.split(stripped)]


def _is_markdown_separator(cells: list[str]) -> bool:
    return bool(cells) and all(
        _MARKDOWN_SEPARATOR.match(cell.replace(" ", "")) for cell in cells if cell
    )


def _normalize_markdown_table(text: str) -> str | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2 or not all("|" in line for line in lines):
        return None
    # 只有「每行都以 | 开头」或存在 |---| 分隔行时才当作 Markdown 表格，
    # 避免把正文里偶然出现的竖线拆成表格。
    separated = any(_is_markdown_separator(_split_markdown_row(line)) for line in lines)
    if not separated and not all(line.startswith("|") for line in lines):
        return None
    rows: list[str] = []
    for line in lines:
        cells = _split_markdown_row(line)
        if _is_markdown_separator(cells):
            continue
        rows.append("\t".join(cells))
    return "\n".join(rows) if rows else None


def _normalize_structured_text(text) -> str:
    """HTML 表格 / Markdown 表格归一为 ``\t`` 行；普通文本原样返回。"""
    value = str(text or "")
    if "<table" in value.lower():
        parser = _HTMLTableParser()
        try:
            parser.feed(value)
            parser.close()
        except Exception:  # pragma: no cover - HTMLParser 极少抛错
            return value
        table = parser.text()
        if table:
            return table
    markdown = _normalize_markdown_table(value)
    if markdown is not None:
        return markdown
    return value


class BaiduOCRProvider(OCRProvider):
    """百度智能云 OCR 提供方。"""

    name = "百度 OCR"

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        *,
        language_type: str = "CHN_ENG",
        detect_direction: bool = True,
        probability: bool = False,
        timeout: int = 60,
        max_file_mb: int = MAX_RAW_FILE_MB,
        endpoint: str = BAIDU_OCR_ENDPOINT,
    ):
        self.api_key = (api_key or "").strip()
        self.secret_key = (secret_key or "").strip()
        if not self.api_key or not self.secret_key:
            raise OCRError("百度 OCR 需要同时配置 API Key 与 Secret Key")
        self.language_type = (
            language_type if language_type in BAIDU_LANGUAGE_TYPES else "CHN_ENG"
        )
        self.detect_direction = bool(detect_direction)
        self.probability = bool(probability)
        self.timeout = max(5, int(timeout or 60))
        # 单次上传的原始文件体积上限：base64 之后不能超过百度接口的 8MB
        self.max_file_mb = max(
            1, min(int(max_file_mb or MAX_RAW_FILE_MB), MAX_RAW_FILE_MB)
        )
        self.endpoint = endpoint
        #: 最近一次识别是否按页拆分上传（PDF 恒为 True）
        self.last_split = False

    @property
    def budget_bytes(self) -> int:
        """单次上传允许的原始文件字节数。"""
        return self.max_file_mb * 1024 * 1024

    def extract_text(self, file_path: Path, page_index: int) -> str | None:
        return self.extract_pages(Path(file_path), [page_index]).get(page_index)

    def extract_pages(
        self, file_path: Path, page_indexes: list[int]
    ) -> dict[int, str | None]:
        """批量识别：PDF 按页拆成单页文件逐份上传，图片整张上传。

        百度的接口一次只识别一页（``pdf_file_num``），如果每次都上传整份 PDF，
        N 页就要传输 N 份完整文件；拆成单页文件后总传输量约等于原文件大小，
        而且每份文件都天然满足单次体积上限。
        """
        path = Path(file_path)
        results: dict[int, str | None] = {}
        if not page_indexes:
            return results
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise OCRError(f"读取文件失败：{exc}") from exc

        if path.suffix.lower() != ".pdf":
            for index in page_indexes:
                results[index] = self._recognize_image(raw)
            return results

        self.last_split = True
        try:
            parts = split_pdf_pages(path, page_indexes, self.budget_bytes)
        except OCRError as exc:
            # 文件本身无法拆分（例如格式损坏）：该文件所有页标记为未识别
            logger.warning("拆分 PDF 失败：%s", exc)
            parts = []
        for part in parts:
            for origin_index, part_index in part.pages.items():
                if len(part.data) <= self.budget_bytes:
                    results[origin_index] = self._recognize_pdf(part.data, part_index)
                    continue
                # 单页仍然过大：把这页内嵌的扫描图片拆出来单独上传
                results[origin_index] = self._recognize_page_images(path, origin_index)
        for index in page_indexes:
            results.setdefault(index, None)
        return results

    def _recognize_page_images(self, path: Path, page_index: int) -> str | None:
        """把整页里的扫描图片逐张识别后拼接。"""
        images = extract_page_images(path, page_index)
        if not images:
            # 没有可拆的图片时仍然尝试整页上传，让接口给出明确错误
            try:
                parts = split_pdf_pages(path, [page_index], self.budget_bytes)
                if parts:
                    return self._recognize_pdf(parts[0].data, 1)
            except OCRError:
                pass
            return None
        texts: list[str] = []
        for data in images:
            fitted = fit_image(data, self.budget_bytes)
            if fitted is None:
                logger.warning(
                    "第 %s 页的图片压缩后仍超过 %sMB，已跳过",
                    page_index,
                    self.max_file_mb,
                )
                continue
            text = self._recognize_image(fitted)
            if text:
                texts.append(text)
        return "\n".join(texts).strip() or None

    def _recognize_pdf(self, raw: bytes, page_index: int) -> str | None:
        try:
            payload = self._request(
                {
                    "pdf_file": base64.b64encode(raw).decode("ascii"),
                    "pdf_file_num": str(max(1, int(page_index))),
                }
            )
        except OCRError as exc:
            logger.warning("百度 OCR 识别 PDF 第 %s 页失败：%s", page_index, exc)
            return None
        return self._words_to_text(payload)

    def _recognize_image(self, raw: bytes) -> str | None:
        try:
            payload = self._request({"image": base64.b64encode(raw).decode("ascii")})
        except OCRError as exc:
            logger.warning("百度 OCR 识别图片失败：%s", exc)
            return None
        return self._words_to_text(payload)

    @staticmethod
    def _words_to_text(payload: dict) -> str | None:
        items = [
            item
            for item in (payload.get("words_result") or [])
            if isinstance(item, dict) and item.get("words")
        ]
        # 标准含位置版会返回 location；有坐标时按行/列重建表格，否则维持
        # 原来的逐行拼接，兼容只返回文字的接口变体。
        blocks = []
        located = 0
        for item in items:
            text = str(item.get("words") or "").strip()
            location = item.get("location")
            if isinstance(location, dict):
                box = _box_from_value({"location": location})
                if box is not None:
                    located += 1
                    blocks.append((text, *box))
                    continue
            blocks.append((text, 0.0, 0.0, 0.0, 0.0))
        if items and located == len(items):
            text = reconstruct_ocr_tables(blocks).strip()
        else:
            text = "\n".join(str(item.get("words") or "").strip() for item in items).strip()
        return text or None

    def _request(self, extra: dict) -> dict:
        form = {
            "language_type": self.language_type,
            "detect_direction": "true" if self.detect_direction else "false",
            "probability": "true" if self.probability else "false",
        }
        form.update(extra)
        body = urllib.parse.urlencode(form).encode("utf-8")
        token = fetch_access_token(self.api_key, self.secret_key, timeout=self.timeout)
        url = f"{self.endpoint}?access_token={urllib.parse.quote(token)}"
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            raise OCRError(f"百度 OCR 返回 HTTP {exc.code}：{detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OCRError(f"百度 OCR 网络请求失败：{exc}") from exc
        except json.JSONDecodeError as exc:
            raise OCRError(f"百度 OCR 返回内容不是合法 JSON：{exc}") from exc
        if payload.get("error_code"):
            raise OCRError(
                f"百度 OCR 错误 {payload.get('error_code')}：{payload.get('error_msg')}"
            )
        return payload


class HttpOCRProvider(OCRProvider):
    """通用外部 OCR 容器协议。

    本服务不加载任何本地 OCR 模型，只通过标准 HTTP POST 把文件交给独立容器：

    请求（``application/json``）::

        POST <OCR_ENDPOINT>
        Authorization: Bearer <OCR_API_TOKEN>        # 配置了 token 时
        {
          "file_name": "投标文件.pdf",
          "file_type": "pdf",
          "page_indexes": [1, 2, 3],
          "file_base64": "..."
        }

    响应支持以下任一形态（按顺序兼容）::

        {"text": "整份文件文字"}
        {"pages": {"1": "第一页", "2": "第二页"}}
        {"pages": [{"page_index": 1, "text": "第一页"}]}
        {"words_result": [{"words": "第一行"}, ...]}   # 兼容百度风格
        {"result": {"text": "..."}}

    单个页面识别失败时该页返回 None，不伪造文本；网络/协议错误记录日志后
    同样按“未识别”返回，不中断整份文件解析。
    """

    name = "外部 OCR"

    def __init__(
        self,
        endpoint: str,
        *,
        api_token: str = "",
        timeout: int = 60,
        extra_headers: dict | None = None,
    ):
        endpoint = (endpoint or "").strip()
        if not endpoint:
            raise OCRError("外部 OCR 需要配置 OCR_ENDPOINT")
        if not endpoint.lower().startswith(("http://", "https://")):
            raise OCRError("外部 OCR 的 OCR_ENDPOINT 必须是 http(s) 地址")
        self.endpoint = endpoint
        self.api_token = (api_token or "").strip()
        self.timeout = max(5, int(timeout or 60))
        self.extra_headers = dict(extra_headers or {})

    def extract_text(self, file_path: Path, page_index: int) -> str | None:
        return self.extract_pages(Path(file_path), [page_index]).get(page_index)

    def extract_pages(
        self, file_path: Path, page_indexes: list[int]
    ) -> dict[int, str | None]:
        path = Path(file_path)
        if not page_indexes:
            return {}
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise OCRError(f"读取文件失败：{exc}") from exc

        body = {
            "file_name": path.name,
            "file_type": path.suffix.lower().lstrip("."),
            "page_indexes": list(page_indexes),
            "file_base64": base64.b64encode(raw).decode("ascii"),
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            **self.extra_headers,
        }
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            logger.warning("外部 OCR 返回 HTTP %s：%s", exc.code, detail)
            return {index: None for index in page_indexes}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.warning("外部 OCR 网络请求失败：%s", exc)
            return {index: None for index in page_indexes}
        except json.JSONDecodeError as exc:
            logger.warning("外部 OCR 返回内容不是合法 JSON：%s", exc)
            return {index: None for index in page_indexes}
        return self._parse_payload(payload, page_indexes)

    @staticmethod
    def _parse_payload(payload: dict, page_indexes: list[int]) -> dict[int, str | None]:
        results: dict[int, str | None] = {index: None for index in page_indexes}

        pages = payload.get("pages")
        if isinstance(pages, dict):
            for key, value in pages.items():
                try:
                    index = int(key)
                except (TypeError, ValueError):
                    continue
                if index in results:
                    results[index] = _structured_text(value)
            return results
        if isinstance(pages, list):
            for position, item in enumerate(pages, start=1):
                if not isinstance(item, dict):
                    continue
                raw_index = item.get("page_index", position)
                try:
                    index = int(raw_index)
                except (TypeError, ValueError):
                    continue
                if index in results:
                    results[index] = _structured_text(item)
            return results

        # 顶层形态：words_result / blocks / lines / text / content / result.text。
        # 带坐标的块会重建为制表符表格；Markdown/HTML 表格归一；普通文本原样。
        text = _structured_text(payload)
        if text:
            # 单次请求包含多页时，统一把同一份文本回填到每一页由上层按需使用；
            # 外部服务若需要按页区分，应返回上面的 pages 结构。
            for index in page_indexes:
                results[index] = text
        return results


def _clean_text(value) -> str | None:
    text = str(value or "").strip()
    return text or None


OCRFactory = Callable[[dict], OCRProvider]
_OCR_PROVIDERS: dict[str, OCRFactory] = {}


def register_ocr_provider(name: str, factory: OCRFactory) -> None:
    """注册 OCR 提供方（``baidu`` / ``http`` 或部署方自定义名称）。"""
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("OCR 提供方名称不能为空")
    if not callable(factory):
        raise TypeError("OCR 提供方工厂必须可调用")
    _OCR_PROVIDERS[key] = factory


def registered_ocr_providers() -> list[str]:
    return sorted(_OCR_PROVIDERS)


def _build_baidu(config: dict) -> OCRProvider:
    return BaiduOCRProvider(
        api_key=config.get("baidu_api_key"),
        secret_key=config.get("baidu_secret_key"),
        language_type=config.get("baidu_language_type") or "CHN_ENG",
        detect_direction=bool(config.get("baidu_detect_direction", True)),
        probability=bool(config.get("baidu_probability", False)),
        timeout=int(config.get("ocr_timeout_seconds") or 60),
        max_file_mb=int(config.get("ocr_max_file_mb") or MAX_RAW_FILE_MB),
    )


def _build_http(config: dict) -> OCRProvider:
    from app.core.config import settings

    return HttpOCRProvider(
        endpoint=str(config.get("ocr_endpoint") or settings.ocr_endpoint or ""),
        api_token=str(config.get("ocr_api_token") or settings.ocr_api_token or ""),
        timeout=int(config.get("ocr_timeout_seconds") or 60),
    )


register_ocr_provider("baidu", _build_baidu)
register_ocr_provider("http", _build_http)


def build_ocr_provider(config: dict | None) -> OCRProvider:
    """按当前 OCR 配置构造识别器。

    未启用或配置不完整时返回空实现，解析流程照常进行（扫描页标记为未识别）。
    ``baidu`` 与 ``http``（外部独立容器）通过注册表分派，新增实现无需改这里。
    """
    config = config or {}
    if not config.get("ocr_enabled"):
        return NoopOCRProvider()
    provider = str(config.get("ocr_provider") or "").strip().lower()
    factory = _OCR_PROVIDERS.get(provider)
    if factory is None:
        logger.warning("未知 OCR 提供方 %s，已退回未启用", provider or "(空)")
        return NoopOCRProvider()
    try:
        return factory(config)
    except OCRError as exc:
        logger.warning("OCR 未启用：%s", exc)
        return NoopOCRProvider()
