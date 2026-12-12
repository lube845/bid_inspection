from abc import ABC, abstractmethod
from pathlib import Path


class StorageBackend(ABC):
    """文件存储抽象。

    V1 使用本地卷；后续可替换为 MinIO / 对象存储实现，业务层无需变动。
    原始文件只允许写入，不允许算法修改。
    """

    @abstractmethod
    def save_from_path(self, temp_path: str, key: str) -> str:
        raise NotImplementedError

    @abstractmethod
    def local_path(self, key: str) -> Path:
        raise NotImplementedError

    @abstractmethod
    def delete(self, key: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def exists(self, key: str) -> bool:
        raise NotImplementedError
