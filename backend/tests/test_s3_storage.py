"""O2：S3 兼容对象存储后端（使用 mock client，不访问外网）。"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

import app.api.routes.system as system_routes
import app.storage as storage_pkg
from app.core.config import settings
from app.storage import get_storage
from app.storage.local import LocalStorage
from app.storage.s3 import S3Storage


class FakeClientError(Exception):
    """模拟 botocore ClientError 的 response 结构，避免测试依赖 boto3。"""

    def __init__(self, code: str = "404", status: int = 404):
        super().__init__(code)
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class FakeS3Client:
    def __init__(self, buckets: set[str] | None = None):
        self.objects: dict[tuple[str, str], bytes] = {}
        self.calls: list[tuple] = []
        self.buckets = buckets or {"bucket"}

    def head_bucket(self, Bucket):
        self.calls.append(("head_bucket", Bucket))
        if Bucket not in self.buckets:
            raise FakeClientError("NoSuchBucket", 404)
        return {}

    def list_objects_v2(self, Bucket, MaxKeys=1000):
        self.calls.append(("list_objects_v2", Bucket))
        if Bucket not in self.buckets:
            raise FakeClientError("NoSuchBucket", 404)
        return {"KeyCount": 0, "Contents": []}

    def upload_file(self, Filename, Bucket, Key, **kwargs):
        self.objects[(Bucket, Key)] = Path(Filename).read_bytes()
        self.calls.append(("upload_file", Bucket, Key))

    def download_file(self, Bucket, Key, Filename, **kwargs):
        if (Bucket, Key) not in self.objects:
            raise FakeClientError("NoSuchKey", 404)
        Path(Filename).parent.mkdir(parents=True, exist_ok=True)
        Path(Filename).write_bytes(self.objects[(Bucket, Key)])
        self.calls.append(("download_file", Bucket, Key))

    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise FakeClientError("404", 404)
        self.calls.append(("head_object", Bucket, Key))
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def delete_object(self, Bucket, Key):
        self.objects.pop((Bucket, Key), None)
        self.calls.append(("delete_object", Bucket, Key))
        return {}

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise FakeClientError("NoSuchKey", 404)
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


def _temp_file(tmp_path: Path, content: bytes = b"bid-content") -> Path:
    path = tmp_path / "upload.tmp"
    path.write_bytes(content)
    return path


def _storage(tmp_path: Path, *, prefix: str = "", bucket: str = "bucket") -> S3Storage:
    return S3Storage(
        bucket=bucket,
        prefix=prefix,
        client=FakeS3Client(),
        cache_root=tmp_path / "cache",
    )


def test_save_read_exists_delete_roundtrip(tmp_path):
    storage = _storage(tmp_path)
    source = _temp_file(tmp_path)

    assert storage.save_from_path(str(source), "proj/file.pdf") == "proj/file.pdf"
    # 与 LocalStorage 的 move 语义一致：上传成功后本地临时文件被清理。
    assert source.exists() is False

    assert storage.exists("proj/file.pdf") is True
    assert storage.read("proj/file.pdf") == b"bid-content"

    cached = storage.local_path("proj/file.pdf")
    assert cached.read_bytes() == b"bid-content"
    with storage.open("proj/file.pdf") as handle:
        assert handle.read() == b"bid-content"

    storage.delete("proj/file.pdf")
    assert storage.exists("proj/file.pdf") is False
    assert cached.exists() is False


def test_prefix_and_key_normalization(tmp_path):
    storage = _storage(tmp_path, prefix="/tenant-a/bid/")
    source = _temp_file(tmp_path, b"x")
    storage.save_from_path(str(source), "/proj/1/a.pdf")

    assert ("bucket", "tenant-a/bid/proj/1/a.pdf") in storage._client.objects
    assert storage.exists("proj/1/a.pdf") is True
    assert storage._object_key("proj/1/a.pdf") == "tenant-a/bid/proj/1/a.pdf"

    no_prefix = S3Storage(bucket="bucket", client=FakeS3Client(), cache_root=tmp_path)
    assert no_prefix._object_key("/proj/1/a.pdf") == "proj/1/a.pdf"


def test_missing_object_errors(tmp_path):
    storage = _storage(tmp_path)
    assert storage.exists("missing.pdf") is False
    with pytest.raises(FileNotFoundError):
        storage.read("missing.pdf")
    with pytest.raises(FileNotFoundError):
        storage.local_path("missing.pdf")


def test_invalid_key_rejected(tmp_path):
    storage = _storage(tmp_path)
    for key in ("", "   ", "../escape.pdf", "a/../../escape.pdf"):
        with pytest.raises(ValueError):
            storage._object_key(key)


def test_require_bucket_and_credential_pair(tmp_path):
    with pytest.raises(ValueError, match="S3_BUCKET"):
        S3Storage(bucket="", client=FakeS3Client())
    with pytest.raises(ValueError, match="S3_ACCESS_KEY_ID"):
        S3Storage(
            bucket="bucket",
            access_key_id="only-key",
            client=FakeS3Client(),
        )


def test_missing_boto3_has_clear_error(monkeypatch):
    # sys.modules[name] = None 会让 import 抛 ImportError，模拟未安装 boto3。
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(RuntimeError, match="boto3"):
        S3Storage(bucket="bucket")


def test_factory_returns_local_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_backend", "local")
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "local"))
    get_storage.cache_clear()
    try:
        backend = get_storage()
        assert isinstance(backend, LocalStorage)
        source = _temp_file(tmp_path, b"local")
        backend.save_from_path(str(source), "proj/local.pdf")
        assert backend.local_path("proj/local.pdf").read_bytes() == b"local"
        backend.delete("proj/local.pdf")
        assert backend.exists("proj/local.pdf") is False
    finally:
        get_storage.cache_clear()


def test_factory_passes_s3_settings(monkeypatch, tmp_path):
    captured = {}

    class FakeStorage:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(storage_pkg, "S3Storage", FakeStorage)
    monkeypatch.setattr(settings, "storage_backend", "s3")
    monkeypatch.setattr(settings, "s3_bucket", "bid-bucket")
    monkeypatch.setattr(settings, "s3_endpoint_url", "https://minio.local:9000")
    monkeypatch.setattr(settings, "s3_region", "cn-east-1")
    monkeypatch.setattr(settings, "s3_access_key_id", "ak")
    monkeypatch.setattr(settings, "s3_secret_access_key", "sk")
    monkeypatch.setattr(settings, "s3_prefix", "bid/")
    monkeypatch.setattr(settings, "s3_force_path_style", True)
    get_storage.cache_clear()
    try:
        assert isinstance(get_storage(), FakeStorage)
    finally:
        get_storage.cache_clear()

    assert captured == {
        "bucket": "bid-bucket",
        "endpoint_url": "https://minio.local:9000",
        "region": "cn-east-1",
        "access_key_id": "ak",
        "secret_access_key": "sk",
        "prefix": "bid/",
        "force_path_style": True,
    }


# --------------------------------------------------------------------------- 连通性检测接口


def _login(client, username="admin", password="admin123"):
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_check_connection_uses_head_bucket(tmp_path):
    storage = _storage(tmp_path)
    storage.check_connection()
    assert ("head_bucket", "bucket") in storage._client.calls


def test_check_connection_falls_back_to_list_objects(tmp_path):
    class HeadUnsupportedClient(FakeS3Client):
        def head_bucket(self, Bucket):
            raise NotImplementedError("HeadBucket not supported")

    client = HeadUnsupportedClient()
    storage = S3Storage(bucket="bucket", client=client, cache_root=tmp_path)
    storage.check_connection()
    assert ("list_objects_v2", "bucket") in client.calls


def test_check_connection_reports_missing_bucket(tmp_path):
    storage = S3Storage(
        bucket="missing-bucket", client=FakeS3Client(), cache_root=tmp_path
    )
    with pytest.raises(RuntimeError, match="Bucket 不存在"):
        storage.check_connection()


def test_storage_test_endpoint_local(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.main import app

    root = tmp_path / "storage"
    monkeypatch.setattr(settings, "storage_backend", "local")
    monkeypatch.setattr(settings, "storage_root", str(root))

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post("/api/v1/system/storage/test", headers=headers)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["backend"] == "local"
    assert payload["target"] == str(root.resolve())
    assert "读写正常" in payload["message"]
    assert root.is_dir()
    # 探针文件必须被清理
    assert list(root.glob(".storage-probe-*")) == []


class _FakeS3Storage:
    bucket = "bid-bucket"
    endpoint_url = "https://minio.local:9000"

    def __init__(self, error: str | None = None):
        self.error = error
        self.checked = 0

    def check_connection(self):
        self.checked += 1
        if self.error:
            raise RuntimeError(self.error)


def test_storage_test_endpoint_s3_success(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    fake = _FakeS3Storage()
    monkeypatch.setattr(settings, "storage_backend", "s3")
    monkeypatch.setattr(settings, "s3_bucket", fake.bucket)
    monkeypatch.setattr(settings, "s3_endpoint_url", fake.endpoint_url)
    monkeypatch.setattr(system_routes, "get_storage", lambda: fake)

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post("/api/v1/system/storage/test", headers=headers)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": True,
        "backend": "s3",
        "target": "bid-bucket",
        "endpoint": "https://minio.local:9000",
        "message": "对象存储连接正常（Bucket：bid-bucket）",
    }
    assert fake.checked == 1


def test_storage_test_endpoint_s3_failure(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    fake = _FakeS3Storage("凭据无效或无权访问该 Bucket")
    monkeypatch.setattr(settings, "storage_backend", "s3")
    monkeypatch.setattr(system_routes, "get_storage", lambda: fake)

    with TestClient(app) as client:
        headers = _login(client)
        response = client.post("/api/v1/system/storage/test", headers=headers)

    assert response.status_code == 400
    assert "凭据无效" in response.json()["detail"]
    assert fake.checked == 1


def test_storage_overview_exposes_backend_and_masks_credentials(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr(settings, "storage_backend", "s3")
    monkeypatch.setattr(settings, "s3_bucket", "bid-bucket")
    monkeypatch.setattr(
        settings, "s3_endpoint_url", "https://user:password@minio.local:9000"
    )
    monkeypatch.setattr(settings, "s3_region", "cn-east-1")
    monkeypatch.setattr(settings, "s3_prefix", "bid/")
    monkeypatch.setattr(settings, "s3_access_key_id", "AKIA-TEST")
    monkeypatch.setattr(settings, "s3_secret_access_key", "SECRET-VALUE-XYZ")

    with TestClient(app) as client:
        headers = _login(client)
        response = client.get("/api/v1/system/storage", headers=headers)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["backend"] == "s3"
    assert payload["s3"]["bucket"] == "bid-bucket"
    assert payload["s3"]["endpoint"] == "https://minio.local:9000"
    assert payload["s3"]["region"] == "cn-east-1"
    assert payload["s3"]["prefix"] == "bid/"
    assert payload["s3"]["credentials_configured"] is True

    serialized = json.dumps(payload, ensure_ascii=False)
    for secret in ("AKIA-TEST", "SECRET-VALUE-XYZ", "user:password"):
        assert secret not in serialized
