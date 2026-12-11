"""ZIP / 7Z 压缩包安全展开。

压缩包是用户上传的任意二进制，不能当作可信输入：

- 拒绝绝对路径、``..`` 穿越与符号链接；解压后的文件只写进服务分配的临时文件；
- 先看声明的解压后大小，再在写入时二次计数，兜住压缩炸弹；
- 加密包直接拒绝——本系统不处理密码；
- 只收解析器支持的文档，其余条目跳过并如实回报，不算整包失败；
- 损坏、加密或解压后总量超限时整包拒绝，调用方据此拒绝该条目。

结果只落到临时文件，由调用方搬到存储并入库；调用方负责清理未使用的临时文件。
"""

from __future__ import annotations

import hashlib
import stat
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath


class ArchiveError(Exception):
    """整个压缩包不可用（损坏、加密、超限等），调用方据此拒绝该条目。"""


@dataclass
class StagedArchiveFile:
    file_name: str
    suffix: str
    temp_path: Path
    size: int
    sha256: str


@dataclass
class ArchiveResult:
    documents: list[StagedArchiveFile] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)


def _display_name(raw: str) -> str:
    """压缩包内的条目名 → 可入库的展示名（保留目录层级，便于用户辨认）。"""
    text = raw.replace("\\", "/").strip("/")
    text = "".join(ch for ch in text if ch >= " " and ch != "\x7f")
    return text[:255]


def _entry_problem(raw: str) -> str | None:
    """条目名不安全时返回原因，安全时返回 None。"""
    text = raw.replace("\\", "/")
    if not text or text.endswith("/"):
        return "目录项"
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        return "使用绝对路径"
    parts = PurePosixPath(text).parts
    if any(part == ".." for part in parts):
        return "包含 .. 路径穿越"
    return None


def _decode_zip_name(info: zipfile.ZipInfo) -> str:
    """Windows 打的 ZIP 常用 GBK 存中文名且不置 UTF-8 标志，需按其原始编码还原。"""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        return info.filename.encode("cp437").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return info.filename


def _suffix_of(name: str) -> str:
    return PurePosixPath(name).suffix.lower().lstrip(".")


def _write_stream(
    source,
    limit: int,
    consumed: int,
    total_limit: int,
) -> tuple[Path, int, str]:
    """把文件对象写到临时文件，返回 (路径, 字节数, sha256)。

    超限时删除半截文件并抛 ArchiveError；空文件同样删除。
    """
    digest = hashlib.sha256()
    size = 0
    temp = tempfile.NamedTemporaryFile(delete=False)
    target = Path(temp.name)
    try:
        with temp:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise ArchiveError(f"解压后单个文件超过 {limit // (1024 * 1024)}MB 上限")
                if consumed + size > total_limit:
                    raise ArchiveError(
                        f"解压后总大小超过 {total_limit // (1024 * 1024)}MB 上限，疑似压缩炸弹"
                    )
                digest.update(chunk)
                temp.write(chunk)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    if size == 0:
        target.unlink(missing_ok=True)
    return target, size, digest.hexdigest()


def _expand_zip(
    path: Path,
    *,
    allowed: set[str],
    max_file_bytes: int,
    max_total_bytes: int,
    max_entries: int,
) -> ArchiveResult:
    result = ArchiveResult()
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError(f"无法读取 ZIP 压缩包：{exc}") from exc
    with archive as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if len(infos) > max_entries:
            raise ArchiveError(f"压缩包内文件过多（{len(infos)} 个，上限 {max_entries} 个）")

        selected: list[tuple[zipfile.ZipInfo, str]] = []
        for info in infos:
            name = _decode_zip_name(info)
            problem = _entry_problem(name)
            if problem:
                if problem == "目录项":
                    continue
                result.skipped.append({"file_name": _display_name(name), "reason": problem})
                continue
            mode = info.external_attr >> 16
            if mode and stat.S_ISLNK(mode):
                result.skipped.append({"file_name": _display_name(name), "reason": "是符号链接"})
                continue
            if info.flag_bits & 0x1:
                raise ArchiveError("压缩包已加密，请先解压并去掉密码后再打包上传")
            if _suffix_of(name) not in allowed:
                result.skipped.append(
                    {"file_name": _display_name(name), "reason": "格式不支持（仅支持可解析的文档）"}
                )
                continue
            selected.append((info, name))

        if not selected:
            raise ArchiveError("压缩包里没有支持的文档")
        declared = sum(info.file_size for info, _ in selected)
        if declared > max_total_bytes:
            raise ArchiveError(
                f"解压后总大小约 {declared // (1024 * 1024)}MB，超过 "
                f"{max_total_bytes // (1024 * 1024)}MB 上限"
            )

        consumed = 0
        for info, name in selected:
            display = _display_name(name)
            try:
                with zf.open(info) as source:
                    target, size, digest = _write_stream(
                        source, max_file_bytes, consumed, max_total_bytes
                    )
            except ArchiveError as exc:
                result.skipped.append({"file_name": display, "reason": str(exc)})
                continue
            except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                result.skipped.append({"file_name": display, "reason": f"解压失败：{exc}"})
                continue
            if size == 0:
                result.skipped.append({"file_name": display, "reason": "是空文件"})
                continue
            consumed += size
            result.documents.append(
                StagedArchiveFile(display, _suffix_of(name), target, size, digest)
            )
    return result


def _expand_7z(
    path: Path,
    *,
    allowed: set[str],
    max_file_bytes: int,
    max_total_bytes: int,
    max_entries: int,
) -> ArchiveResult:
    import py7zr

    result = ArchiveResult()
    try:
        archive = py7zr.SevenZipFile(path)
    except Exception as exc:  # noqa: BLE001  损坏的包会抛各种底层异常
        raise ArchiveError(f"无法读取 7z 压缩包：{exc}") from exc

    with archive:
        if archive.needs_password():
            raise ArchiveError("压缩包已加密，请先解压并去掉密码后再打包上传")
        infos = [info for info in archive.list() if not info.is_directory]
        if len(infos) > max_entries:
            raise ArchiveError(f"压缩包内文件过多（{len(infos)} 个，上限 {max_entries} 个）")

        selected: list[tuple[str, int]] = []
        for info in infos:
            name = info.filename
            problem = _entry_problem(name)
            if problem:
                result.skipped.append({"file_name": _display_name(name), "reason": problem})
                continue
            if _suffix_of(name) not in allowed:
                result.skipped.append(
                    {"file_name": _display_name(name), "reason": "格式不支持（仅支持可解析的文档）"}
                )
                continue
            selected.append((name, info.uncompressed or 0))

        if not selected:
            raise ArchiveError("压缩包里没有支持的文档")
        declared = sum(size for _, size in selected)
        if declared > max_total_bytes:
            raise ArchiveError(
                f"解压后总大小约 {declared // (1024 * 1024)}MB，超过 "
                f"{max_total_bytes // (1024 * 1024)}MB 上限"
            )

        with tempfile.TemporaryDirectory(prefix="bid-7z-") as tmp:
            tmp_root = Path(tmp).resolve()
            try:
                archive.extract(path=tmp, targets=[name for name, _ in selected])
            except py7zr.exceptions.PasswordRequired as exc:
                raise ArchiveError("压缩包已加密，请先解压并去掉密码后再打包上传") from exc
            except Exception as exc:  # noqa: BLE001
                raise ArchiveError(f"解压 7z 失败：{exc}") from exc

            consumed = 0
            for name, _declared in selected:
                display = _display_name(name)
                extracted = (tmp_root / name).resolve()
                if not extracted.is_relative_to(tmp_root) or not extracted.is_file():
                    result.skipped.append({"file_name": display, "reason": "解压结果异常，已跳过"})
                    continue
                if extracted.is_symlink():
                    result.skipped.append({"file_name": display, "reason": "是符号链接"})
                    continue
                try:
                    with extracted.open("rb") as source:
                        target, size, digest = _write_stream(
                            source, max_file_bytes, consumed, max_total_bytes
                        )
                except ArchiveError as exc:
                    result.skipped.append({"file_name": display, "reason": str(exc)})
                    continue
                if size == 0:
                    result.skipped.append({"file_name": display, "reason": "是空文件"})
                    continue
                consumed += size
                result.documents.append(
                    StagedArchiveFile(display, _suffix_of(name), target, size, digest)
                )
    return result


def expand_archive(
    path: Path,
    suffix: str,
    *,
    allowed: set[str],
    max_file_bytes: int,
    max_total_bytes: int,
    max_entries: int,
) -> ArchiveResult:
    """把压缩包展开成待入库文件；整个包不可用时抛 ArchiveError。"""
    if suffix == "zip":
        return _expand_zip(
            path,
            allowed=allowed,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
            max_entries=max_entries,
        )
    if suffix == "7z":
        return _expand_7z(
            path,
            allowed=allowed,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
            max_entries=max_entries,
        )
    raise ArchiveError(f"不支持的压缩格式 .{suffix}")
