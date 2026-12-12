"""存储后端工厂。

通过 ``STORAGE_BACKEND`` 选择本地卷或 S3 兼容对象存储。业务层只依赖
``StorageBackend`` 抽象，不直接引用具体实现。
"""

from functools import lru_cache

from app.core.config import settings
from app.storage.base import StorageBackend
from app.storage.local import LocalStorage
from app.storage.s3 import S3Storage


@lru_cache
def get_storage() -> StorageBackend:
    backend = (settings.storage_backend or "local").strip().lower()
    if backend == "local":
        return LocalStorage(settings.storage_root)
    if backend == "s3":
        return S3Storage(
            bucket=settings.s3_bucket,
            endpoint_url=settings.s3_endpoint_url,
            region=settings.s3_region,
            access_key_id=settings.s3_access_key_id,
            secret_access_key=settings.s3_secret_access_key,
            prefix=settings.s3_prefix,
            force_path_style=settings.s3_force_path_style,
        )
    raise ValueError(f"不支持的存储后端: {settings.storage_backend}")


__all__ = ["get_storage", "StorageBackend", "LocalStorage", "S3Storage"]
