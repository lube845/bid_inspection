"""ZIP / 7Z 安全展开与上传配置接口。"""

from __future__ import annotations

import io
import stat
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.archive import ArchiveError, expand_archive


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


def test_zip_expands_safe_documents_and_reports_skipped(tmp_path):
    path = tmp_path / "bundle.zip"
    path.write_bytes(
        _zip_bytes(
            {
                "甲公司/投标文件.pdf": b"%PDF-1.4 test",
                "甲公司/说明.txt": "项目说明".encode(),
                "甲公司/病毒.exe": b"MZ",
                "../逃逸.pdf": b"%PDF-1.4 escape",
                "甲公司/链接.pdf": b"%PDF-1.4 target",
            },
            symlink="甲公司/链接.pdf",
        )
    )
    result = expand_archive(
        path,
        "zip",
        allowed={"pdf", "txt"},
        max_file_bytes=10 * 1024 * 1024,
        max_total_bytes=50 * 1024 * 1024,
        max_entries=100,
    )
    names = {item.file_name for item in result.documents}
    assert "甲公司/投标文件.pdf" in names
    assert "甲公司/说明.txt" in names
    assert any(item["reason"] == "包含 .. 路径穿越" for item in result.skipped)
    assert any("格式不支持" in item["reason"] for item in result.skipped)
    assert any(item["reason"] == "是符号链接" for item in result.skipped)
    for item in result.documents:
        item.temp_path.unlink(missing_ok=True)


def test_zip_total_size_limit_rejects_whole_archive(tmp_path):
    path = tmp_path / "bomb.zip"
    path.write_bytes(_zip_bytes({"a.txt": b"x" * 4096}))
    with pytest.raises(ArchiveError, match="总大小"):
        expand_archive(
            path,
            "zip",
            allowed={"txt"},
            max_file_bytes=1024 * 1024,
            max_total_bytes=1024,
            max_entries=10,
        )


def test_zip_entry_count_limit_rejects_whole_archive(tmp_path):
    path = tmp_path / "many.zip"
    path.write_bytes(_zip_bytes({f"{i}.txt": b"x" for i in range(5)}))
    with pytest.raises(ArchiveError, match="文件过多"):
        expand_archive(
            path,
            "zip",
            allowed={"txt"},
            max_file_bytes=1024,
            max_total_bytes=1024,
            max_entries=3,
        )


def test_7z_expands_safe_documents(tmp_path):
    py7zr = pytest.importorskip("py7zr")
    source = tmp_path / "source"
    source.mkdir()
    (source / "投标.txt").write_text("项目内容", encoding="utf-8")
    archive_path = tmp_path / "bundle.7z"
    with py7zr.SevenZipFile(archive_path, "w") as archive:
        archive.writeall(source, arcname="甲公司")

    result = expand_archive(
        archive_path,
        "7z",
        allowed={"txt"},
        max_file_bytes=1024 * 1024,
        max_total_bytes=10 * 1024 * 1024,
        max_entries=20,
    )
    assert any(item.file_name.endswith("投标.txt") for item in result.documents)
    for item in result.documents:
        item.temp_path.unlink(missing_ok=True)


def test_upload_config_route_reports_three_level_limits():
    with TestClient(app) as client:
        response = client.get("/api/v1/upload-config")
    assert response.status_code == 200
    data = response.json()
    assert data["max_file_mb"] > 0
    assert data["max_archive_mb"] > 0
    assert data["max_archive_unpacked_mb"] > 0
    assert data["max_batch_mb"] >= data["max_file_mb"]
    assert "zip" in data["archive_extensions"]
    assert "pdf" in data["allowed_extensions"]
