import shutil
from pathlib import Path

from app.storage.base import StorageBackend


class LocalStorage(StorageBackend):
    def __init__(self, root: str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _safe_path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not str(path).startswith(str(self.root) + "/") and path != self.root:
            raise ValueError("非法存储路径")
        return path

    def save_from_path(self, temp_path: str, key: str) -> str:
        destination = self._safe_path(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(temp_path, destination)
        return key

    def local_path(self, key: str) -> Path:
        path = self._safe_path(key)
        if not path.exists():
            raise FileNotFoundError(f"文件不存在: {key}")
        return path

    def delete(self, key: str) -> None:
        try:
            self._safe_path(key).unlink(missing_ok=True)
        except ValueError:
            return

    def exists(self, key: str) -> bool:
        try:
            return self._safe_path(key).exists()
        except ValueError:
            return False


def get_storage() -> StorageBackend:
    """兼容旧的 ``from app.storage.local import get_storage`` 导入路径。

    实际后端选择在 ``app.storage`` 包工厂中完成；这里延迟导入以避免循环依赖。
    """
    from app.storage import get_storage as _get_storage

    return _get_storage()
