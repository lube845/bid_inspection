"""S3 兼容对象存储后端。

默认部署仍使用本地卷（``STORAGE_BACKEND=local``），本模块不会在导入时依赖
``boto3``。只有显式选择 ``STORAGE_BACKEND=s3`` 时才会尝试加载 boto3，并在
缺少依赖或配置不完整时给出清晰错误，避免把庞大的 boto3/botocore 打进默认镜像。

兼容 AWS S3、MinIO、腾讯云 COS、阿里云 OSS：endpoint、region、凭证、
path-style 寻址均可配置；所有对象可统一写入 ``S3_PREFIX`` 前缀下。
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import tempfile
from pathlib import Path

from app.storage.base import StorageBackend

_NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}
_SAFE_SUFFIX = re.compile(r"^\.[A-Za-z0-9]{1,10}$")
_BOTO3_MISSING_MESSAGE = (
    "STORAGE_BACKEND=s3 需要 boto3/botocore，但当前镜像未安装。"
    "请安装 boto3（例如加入 requirements.txt 后重建镜像）再启用 S3 存储。"
)


def _is_not_found_error(exc: BaseException) -> bool:
    """不依赖 botocore 类型判断对象是否存在。

    真实 boto3 抛 ``ClientError``，测试里的 mock 只需提供同样的 ``response``
    结构即可；这样 S3 后端可以在未安装 botocore 的镜像里被测试。
    """
    if isinstance(exc, FileNotFoundError):
        return True
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    code = str((response.get("Error") or {}).get("Code", ""))
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return code in _NOT_FOUND_CODES or status == 404


def _connection_error_message(exc: BaseException) -> str:
    """把 S3 / 兼容服务的错误转成运维能直接看懂的中文原因。"""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str((response.get("Error") or {}).get("Code", ""))
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if code in _NOT_FOUND_CODES or status == 404:
            return "Bucket 不存在（请检查 S3_BUCKET 或先在对象存储中创建该桶）"
        if code in {
            "AccessDenied",
            "InvalidAccessKeyId",
            "SignatureDoesNotMatch",
            "403",
        } or status == 403:
            return (
                "凭据无效或无权访问该 Bucket（请检查 S3_ACCESS_KEY_ID / "
                "S3_SECRET_ACCESS_KEY 与桶策略）"
            )
    text = str(exc).strip()
    return text or exc.__class__.__name__


def _build_client(
    *,
    endpoint_url: str | None,
    region: str | None,
    access_key_id: str | None,
    secret_access_key: str | None,
    force_path_style: bool,
):
    """延迟导入并构造 boto3 客户端；缺少依赖时抛出可读错误。"""
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:  # pragma: no cover - 由缺少依赖的环境触发
        raise RuntimeError(_BOTO3_MISSING_MESSAGE) from exc

    config = Config(
        signature_version="s3v4",
        s3={"addressing_style": "path" if force_path_style else "auto"},
    )
    kwargs: dict = {"config": config}
    if endpoint_url:
        kwargs["endpoint_url"] = endpoint_url
    if region:
        kwargs["region_name"] = region
    if access_key_id and secret_access_key:
        kwargs["aws_access_key_id"] = access_key_id
        kwargs["aws_secret_access_key"] = secret_access_key
    return boto3.client("s3", **kwargs)


class S3Storage(StorageBackend):
    """把原始文件保存到 S3 兼容对象存储。

    业务层只通过 ``save_from_path`` / ``local_path`` 等抽象方法访问存储，
    因此在 local 与 s3 之间切换无需修改业务代码。``local_path`` 会把对象
    下载到本地缓存目录并返回路径，供解析器与 ``FileResponse`` 使用。
    """

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None = None,
        region: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        prefix: str = "",
        force_path_style: bool = False,
        client=None,
        cache_root: str | Path | None = None,
    ) -> None:
        bucket = (bucket or "").strip()
        if not bucket:
            raise ValueError(
                "STORAGE_BACKEND=s3 时必须配置 S3_BUCKET（对象存储桶名）"
            )
        if bool(access_key_id) != bool(secret_access_key):
            raise ValueError(
                "S3_ACCESS_KEY_ID 与 S3_SECRET_ACCESS_KEY 必须同时配置或同时留空"
            )

        self.bucket = bucket
        self.prefix = (prefix or "").strip().strip("/")
        self.endpoint_url = (endpoint_url or "").strip()
        self.force_path_style = bool(force_path_style)
        self._client = client or _build_client(
            endpoint_url=(endpoint_url or "").strip() or None,
            region=(region or "").strip() or None,
            access_key_id=(access_key_id or "").strip() or None,
            secret_access_key=(secret_access_key or "").strip() or None,
            force_path_style=self.force_path_style,
        )
        self.cache_root = Path(
            cache_root or Path(tempfile.gettempdir()) / "bid-inspection-s3-cache"
        )
        self.cache_root.mkdir(parents=True, exist_ok=True)

    # -- connectivity --------------------------------------------------------
    def check_connection(self) -> None:
        """校验 Endpoint / 凭据 / Bucket 是否可用（只读探测）。

        ``head_bucket`` 最轻量；部分 S3 兼容实现不支持该方法时退化为
        ``list_objects_v2(MaxKeys=1)``。两者都失败时抛出带清晰原因的错误。
        """
        last_error: Exception | None = None
        for probe in (
            lambda: self._client.head_bucket(Bucket=self.bucket),
            lambda: self._client.list_objects_v2(Bucket=self.bucket, MaxKeys=1),
        ):
            try:
                probe()
                return
            except Exception as exc:  # 记录最后一次失败原因（boto3 / mock 均适用）
                last_error = exc
        assert last_error is not None
        raise RuntimeError(_connection_error_message(last_error)) from last_error

    # -- key / cache helpers -------------------------------------------------
    def _object_key(self, key: str) -> str:
        raw = (key or "").strip().replace("\\", "/").lstrip("/")
        if not raw:
            raise ValueError("存储 key 不能为空")
        normalized = posixpath.normpath(raw)
        if normalized in {".", ".."} or normalized.startswith("../"):
            raise ValueError("非法存储路径")
        return f"{self.prefix}/{normalized}" if self.prefix else normalized

    def _cache_path(self, object_key: str) -> Path:
        digest = hashlib.sha256(object_key.encode("utf-8")).hexdigest()
        suffix = Path(object_key).suffix
        if not _SAFE_SUFFIX.match(suffix):
            suffix = ""
        return self.cache_root / f"{digest}{suffix}"

    # -- StorageBackend ------------------------------------------------------
    def save_from_path(self, temp_path: str, key: str) -> str:
        """上传临时文件后删除本地临时文件（与 LocalStorage 的 move 语义一致）。"""
        source = Path(temp_path)
        if not source.is_file():
            raise FileNotFoundError(f"待上传文件不存在: {temp_path}")
        self._client.upload_file(str(source), self.bucket, self._object_key(key))
        source.unlink(missing_ok=True)
        return key

    def local_path(self, key: str) -> Path:
        """下载对象到本地缓存并返回路径；对象不存在时抛 FileNotFoundError。"""
        object_key = self._object_key(key)
        cached = self._cache_path(object_key)
        if cached.exists():
            return cached

        cached.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            dir=str(cached.parent), prefix=".download-", delete=False
        )
        temp_name = handle.name
        handle.close()
        try:
            self._client.download_file(self.bucket, object_key, temp_name)
            os.replace(temp_name, cached)
        except Exception as exc:
            Path(temp_name).unlink(missing_ok=True)
            if _is_not_found_error(exc):
                raise FileNotFoundError(f"文件不存在: {key}") from exc
            raise
        return cached

    def delete(self, key: str) -> None:
        # S3 的 DeleteObject 本身是幂等的，不存在的对象也返回成功。
        object_key = self._object_key(key)
        self._client.delete_object(Bucket=self.bucket, Key=object_key)
        # 同步清掉本地下载缓存，避免 key 复用时读到旧内容。
        self._cache_path(object_key).unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self.bucket, Key=self._object_key(key))
            return True
        except Exception as exc:
            if _is_not_found_error(exc):
                return False
            raise

    # -- 便捷读取（非抽象接口） ---------------------------------------------
    def read(self, key: str) -> bytes:
        object_key = self._object_key(key)
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=object_key)
        except Exception as exc:
            if _is_not_found_error(exc):
                raise FileNotFoundError(f"文件不存在: {key}") from exc
            raise
        body = response["Body"]
        try:
            return body.read()
        finally:
            close = getattr(body, "close", None)
            if close:
                close()

    def open(self, key: str, mode: str = "rb"):
        return self.local_path(key).open(mode)
