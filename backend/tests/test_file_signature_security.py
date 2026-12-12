"""S1：上传文件头魔数校验与 ZIP / 7Z 安全加固。"""

from __future__ import annotations

import io
import stat
import zipfile

import pytest

from app.services.archive import _safe_extracted_path, expand_archive
from app.services.file_signature import (
    FileSignatureError,
    check_file_signature,
    validate_file_signature,
)


def _zip_bytes(entries: dict[str, bytes], *, symlink: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, b"target")
    return buffer.getvalue()


def _write_7z(path, entries: dict[str, bytes], *, extra_arcnames: dict[str, str] | None = None):
    py7zr = pytest.importorskip("py7zr")
    source = path.parent / f"{path.stem}-source"
    source.mkdir()
    with py7zr.SevenZipFile(path, "w") as archive:
        for name, data in entries.items():
            file_path = source / name
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(data)
            archive.write(file_path, arcname=name)
        for arcname, local_name in (extra_arcnames or {}).items():
            archive.write(source / local_name, arcname=arcname)
    return source


# --- 单文件魔数 -------------------------------------------------------------


def test_pdf_accepts_magic_within_first_1024_bytes(tmp_path):
    path = tmp_path / "prefixed.pdf"
    path.write_bytes(b"\xef\xbb\xbf" + b"x" * 100 + b"%PDF-1.7\nrest")

    assert check_file_signature(path, "pdf") is None
    validate_file_signature(path, "pdf")


def test_rejects_elf_disguised_as_pdf(tmp_path):
    path = tmp_path / "fake.pdf"
    path.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)

    reason = check_file_signature(path, "pdf")

    assert reason is not None
    assert "PDF" in reason
    with pytest.raises(FileSignatureError, match="PDF"):
        validate_file_signature(path, "pdf")


def test_rejects_script_disguised_as_pdf(tmp_path):
    path = tmp_path / "fake.pdf"
    path.write_bytes(b"#!/bin/sh\necho not a pdf\n")

    assert check_file_signature(path, "pdf") is not None


def test_docx_requires_zip_magic_and_word_structure(tmp_path):
    fake = tmp_path / "fake.docx"
    fake.write_bytes("这是一份伪装成 docx 的文本".encode())
    assert check_file_signature(fake, "docx") is not None

    plain_zip = tmp_path / "plain.docx"
    plain_zip.write_bytes(_zip_bytes({"readme.txt": b"hello"}))
    assert check_file_signature(plain_zip, "docx") is not None

    valid = tmp_path / "valid.docx"
    valid.write_bytes(
        _zip_bytes(
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b"<w:document/>",
            }
        )
    )
    assert check_file_signature(valid, "docx") is None


def test_xlsx_requires_zip_magic_and_xl_structure(tmp_path):
    fake = tmp_path / "fake.xlsx"
    fake.write_bytes(b"name,amount\nalpha,1\n")
    assert check_file_signature(fake, "xlsx") is not None

    valid = tmp_path / "valid.xlsx"
    valid.write_bytes(_zip_bytes({"xl/workbook.xml": b"<workbook/>"}))
    assert check_file_signature(valid, "xlsx") is None


def test_zip_and_7z_require_their_magic(tmp_path):
    zip_path = tmp_path / "fake.zip"
    zip_path.write_bytes(b"not a zip at all")
    assert check_file_signature(zip_path, "zip") is not None

    zip_path.write_bytes(_zip_bytes({"a.txt": b"a"}))
    assert check_file_signature(zip_path, "zip") is None

    seven = tmp_path / "fake.7z"
    seven.write_bytes(b"7z fake")
    assert check_file_signature(seven, "7z") is not None

    seven.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32)
    assert check_file_signature(seven, "7z") is None


def test_text_extension_rejects_nul_bytes(tmp_path):
    binary = tmp_path / "fake.txt"
    binary.write_bytes(b"normal text\x00binary payload")
    assert check_file_signature(binary, "txt") is not None

    text = tmp_path / "ok.md"
    text.write_text("# 标题\n\n中文正文", encoding="utf-8")
    assert check_file_signature(text, "md") is None


# --- 压缩包内逐条校验 -------------------------------------------------------


def test_zip_skips_disguised_entries_and_reports_reason(tmp_path):
    path = tmp_path / "bundle.zip"
    path.write_bytes(
        _zip_bytes(
            {
                "甲公司/真实.pdf": b"%PDF-1.4 real",
                "甲公司/伪装.pdf": b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32,
                "甲公司/伪装.xlsx": b"not an excel file",
                "甲公司/说明.txt": "正常文本".encode(),
            }
        )
    )

    result = expand_archive(
        path,
        "zip",
        allowed={"pdf", "xlsx", "txt"},
        max_file_bytes=10 * 1024 * 1024,
        max_total_bytes=50 * 1024 * 1024,
        max_entries=100,
    )

    names = {item.file_name for item in result.documents}
    assert names == {"甲公司/真实.pdf", "甲公司/说明.txt"}
    skipped = {item["file_name"]: item["reason"] for item in result.skipped}
    assert "PDF" in skipped["甲公司/伪装.pdf"]
    assert "XLSX" in skipped["甲公司/伪装.xlsx"]
    for item in result.documents:
        item.temp_path.unlink(missing_ok=True)


def test_zip_still_rejects_path_traversal_and_symlink(tmp_path):
    path = tmp_path / "bundle.zip"
    path.write_bytes(
        _zip_bytes(
            {"ok.pdf": b"%PDF-1.4 ok", "../escape.pdf": b"%PDF-1.4 escape"},
            symlink="link.pdf",
        )
    )

    result = expand_archive(
        path,
        "zip",
        allowed={"pdf"},
        max_file_bytes=10 * 1024 * 1024,
        max_total_bytes=50 * 1024 * 1024,
        max_entries=100,
    )

    assert [item.file_name for item in result.documents] == ["ok.pdf"]
    reasons = {item["file_name"]: item["reason"] for item in result.skipped}
    assert reasons["../escape.pdf"] == "包含 .. 路径穿越"
    assert reasons["link.pdf"] == "是符号链接"
    for item in result.documents:
        item.temp_path.unlink(missing_ok=True)


def test_7z_skips_path_traversal_entry(tmp_path):
    archive_path = tmp_path / "bundle.7z"
    _write_7z(
        archive_path,
        {"ok.txt": "正常内容".encode()},
        extra_arcnames={"../escape.txt": "ok.txt"},
    )

    result = expand_archive(
        archive_path,
        "7z",
        allowed={"txt"},
        max_file_bytes=1024 * 1024,
        max_total_bytes=10 * 1024 * 1024,
        max_entries=20,
    )

    assert any(item.file_name.endswith("ok.txt") for item in result.documents)
    assert any(item["reason"] == "包含 .. 路径穿越" for item in result.skipped)
    for item in result.documents:
        item.temp_path.unlink(missing_ok=True)


def test_7z_skips_symlink_entry(tmp_path):
    py7zr = pytest.importorskip("py7zr")
    source = tmp_path / "symlink-source"
    source.mkdir()
    (source / "real.txt").write_text("真实内容", encoding="utf-8")
    (source / "link.txt").symlink_to("real.txt")

    archive_path = tmp_path / "symlink.7z"
    with py7zr.SevenZipFile(archive_path, "w") as archive:
        archive.write(source / "real.txt", arcname="real.txt")
        archive.write(source / "link.txt", arcname="link.txt")

    result = expand_archive(
        archive_path,
        "7z",
        allowed={"txt"},
        max_file_bytes=1024 * 1024,
        max_total_bytes=10 * 1024 * 1024,
        max_entries=20,
    )

    assert [item.file_name for item in result.documents] == ["real.txt"]
    assert any(item["reason"] == "是符号链接" for item in result.skipped)
    for item in result.documents:
        item.temp_path.unlink(missing_ok=True)


def test_safe_extracted_path_rejects_symlink_and_outside_path(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4 outside")
    (root / "link.pdf").symlink_to(outside)

    target, reason = _safe_extracted_path(root, "link.pdf")
    assert target is None
    assert reason == "是符号链接"

    target, reason = _safe_extracted_path(root, "../outside.pdf")
    assert target is None
    assert reason is not None

    inside = root / "inside.pdf"
    inside.write_bytes(b"%PDF-1.4 inside")
    target, reason = _safe_extracted_path(root, "inside.pdf")
    assert target == inside.resolve()
    assert reason is None
