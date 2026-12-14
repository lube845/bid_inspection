#!/usr/bin/env python3
"""把本地存储中的冷数据迁移到 S3 兼容对象存储（MinIO / 腾讯云 COS 等）。

用法（默认只预览，不移动任何数据）::

    python3 scripts/migrate-storage.py                 # dry-run 预览
    python3 scripts/migrate-storage.py --execute       # 真正上传
    python3 scripts/migrate-storage.py --project-id <uuid>
    python3 scripts/migrate-storage.py --archived-only

要求 ``STORAGE_BACKEND=s3`` 且 S3_* 配置可用（镜像内需已安装 boto3）。
本地原文件不会被删除；是否切换业务读取到 S3 仍由 ``STORAGE_BACKEND`` 决定。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services.storage_migration import migrate_storage  # noqa: E402
from app.storage import get_storage  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="本地存储 -> S3 / MinIO / COS 冷数据迁移（默认 dry-run）"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="只校验并预览将要上传的文件（默认）",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="执行迁移（上传到配置好的对象存储）",
    )
    parser.add_argument("--project-id", default=None, help="只迁移指定项目 ID")
    parser.add_argument(
        "--archived-only",
        action="store_true",
        help="只迁移状态为 archived 的项目",
    )
    return parser


def _print_summary(summary: dict) -> None:
    mode = "预览（dry-run）" if summary["dry_run"] else "执行"
    print(f"迁移模式：{mode}")
    print(f"本地存储根目录：{summary['source_root']}")
    print(
        "扫描记录：{scanned_records} 条，去重文件：{unique_files} 个".format(**summary)
    )
    print(
        "SHA-256 校验通过：{verified}，无历史哈希：{unverified_hash}，"
        "哈希不一致：{hash_mismatch}".format(**summary)
    )
    print(
        "远端已存在跳过：{skipped_existing}，本地缺失：{missing_local}，"
        "失败：{failed}".format(**summary)
    )
    print(
        "待上传：{planned} 个（{bytes_total} 字节），"
        "已上传：{uploaded} 个（{bytes_uploaded} 字节）".format(**summary)
    )
    if summary["details"]:
        print("\n明细预览（最多 200 条）：")
        for item in summary["details"]:
            extra = f" size={item['size']}" if "size" in item else ""
            error = f" error={item['error']}" if "error" in item else ""
            print(f"  - [{item['action']}] {item['storage_key']}{extra}{error}")
    if summary["errors"]:
        print("\n错误：")
        for item in summary["errors"]:
            print(f"  - {item['storage_key']}: {item['error']}")
    print("\n完整统计（JSON）：")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dry_run = not args.execute

    backend = (settings.storage_backend or "local").strip().lower()
    if backend != "s3":
        print(
            "当前 STORAGE_BACKEND 不是 s3；请先在环境变量中配置对象存储"
            "（MinIO / 腾讯云 COS）再执行迁移。",
            file=sys.stderr,
        )
        return 2

    try:
        storage = get_storage()
    except Exception as exc:  # 配置缺失 / 未安装 boto3 等
        print(f"无法初始化对象存储后端：{exc}", file=sys.stderr)
        return 2

    with SessionLocal() as db:
        summary = migrate_storage(
            db,
            storage,
            root=settings.storage_root,
            project_id=args.project_id,
            archived_only=args.archived_only,
            dry_run=dry_run,
        )

    _print_summary(summary)
    has_problem = bool(
        summary["failed"] or summary["hash_mismatch"] or summary["missing_local"]
    )
    return 1 if has_problem else 0


if __name__ == "__main__":
    raise SystemExit(main())
