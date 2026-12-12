"""上传文件的文件头（魔数）校验。

扩展名由客户端提供、可以任意伪造，不能作为「文件真实类型」的依据。这里只做
轻量、零依赖的文件头检查：

- PDF：前 1024 字节内出现 ``%PDF-``（兼容带 BOM / 少量前缀的文件）；
- ZIP / DOCX / XLSX：标准 ZIP 魔数，DOCX / XLSX 再检查包内目录结构；
- 7Z：``7z\\xbc\\xaf\\x27\\x1c``；
- TXT / MD：不得包含 NUL 字节，拦截明显的二进制伪装。

校验只读取文件头或流式扫描，不会把大文件整体读入内存。
"""

from __future__ import annotations

import zipfile
from pathlib import Path

PDF_MAGIC = b"%PDF-"
PDF_HEADER_SCAN_BYTES = 1024
ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
SEVEN_Z_MAGIC = b"7z\xbc\xaf\x27\x1c"
TEXT_SCAN_CHUNK = 1024 * 1024


class FileSignatureError(ValueError):
    """文件内容与扩展名不符。"""


def _read_head(path: Path, size: int) -> bytes | None:
    try:
        with path.open("rb") as source:
            return source.read(size)
    except OSError:
        return None


def _has_nul_byte(path: Path) -> bool:
    try:
        with path.open("rb") as source:
            while chunk := source.read(TEXT_SCAN_CHUNK):
                if b"\x00" in chunk:
                    return True
    except OSError:
        return True
    return False


def _zip_entry_names(path: Path) -> list[str] | None:
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.namelist()
    except (zipfile.BadZipFile, OSError):
        return None


def check_file_signature(path: Path, suffix: str) -> str | None:
    """返回中文错误原因；通过校验时返回 ``None``。"""
    path = Path(path)
    suffix = (suffix or "").lower().lstrip(".")

    if suffix == "pdf":
        head = _read_head(path, PDF_HEADER_SCAN_BYTES)
        if head is None:
            return "无法读取文件内容"
        if PDF_MAGIC not in head:
            return "文件内容不是有效的 PDF（缺少 %PDF- 文件头）"
        return None

    if suffix in {"zip", "docx", "xlsx"}:
        head = _read_head(path, len(max(ZIP_MAGICS, key=len)))
        if head is None:
            return "无法读取文件内容"
        if not any(head.startswith(magic) for magic in ZIP_MAGICS):
            label = suffix.upper()
            return f"文件内容不是有效的 {label}（缺少 ZIP 文件头）"
        if suffix == "zip":
            return None

        names = _zip_entry_names(path)
        if names is None:
            return f"文件内容不是有效的 {suffix.upper()}（压缩结构损坏）"
        if suffix == "docx":
            if "[Content_Types].xml" in names or any(
                name.startswith("word/") for name in names
            ):
                return None
            return "文件内容不是有效的 DOCX（缺少 word/ 或 [Content_Types].xml）"
        if "[Content_Types].xml" in names or any(
            name.startswith("xl/") for name in names
        ):
            return None
        return "文件内容不是有效的 XLSX（缺少 xl/ 或 [Content_Types].xml）"

    if suffix == "7z":
        head = _read_head(path, len(SEVEN_Z_MAGIC))
        if head is None:
            return "无法读取文件内容"
        if not head.startswith(SEVEN_Z_MAGIC):
            return "文件内容不是有效的 7Z（缺少 7z 文件头）"
        return None

    if suffix in {"txt", "md"}:
        if _has_nul_byte(path):
            return "文件内容疑似二进制数据，不是有效的纯文本"
        return None

    # 其他允许的扩展名（例如 wps）暂不做文件头约束。
    return None


def validate_file_signature(path: Path, suffix: str) -> None:
    problem = check_file_signature(path, suffix)
    if problem is not None:
        raise FileSignatureError(problem)
