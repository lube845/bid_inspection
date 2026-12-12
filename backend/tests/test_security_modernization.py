"""S4：PyJWT + bcrypt 替换 python-jose / passlib 后的兼容性回归。"""

from __future__ import annotations

import bcrypt
import jwt as pyjwt

from app.core.config import settings
from app.core.security import (
    ALGORITHM,
    create_access_token,
    create_scoped_ticket,
    decode_access_token,
    decode_scoped_ticket,
    hash_password,
    verify_password,
)


def test_password_hash_roundtrip():
    stored = hash_password("s3cret-password")
    assert isinstance(stored, str)
    assert stored.startswith("$2b$")
    assert verify_password("s3cret-password", stored) is True
    assert verify_password("wrong-password", stored) is False


def test_verify_legacy_bcrypt_prefixes():
    """数据库中已有的 $2a$ / $2b$ 哈希都必须能继续验证。"""
    digest = bcrypt.hashpw(b"legacy-pass", bcrypt.gensalt())
    for prefix in (b"$2a$", b"$2b$"):
        stored = (prefix + digest[4:]).decode("ascii")
        assert verify_password("legacy-pass", stored) is True
        assert verify_password("other-pass", stored) is False


def test_verify_password_is_safe_for_bad_hashes():
    assert verify_password("x", None) is False
    assert verify_password("x", "") is False
    assert verify_password("x", "not-a-bcrypt-hash") is False
    assert verify_password("x", "$2b$") is False


def test_long_password_does_not_raise_and_keeps_bcrypt_semantics():
    # passlib 默认静默截断到 72 字节；这里保持同样行为，不抛异常。
    stored = hash_password("a" * 200)
    assert verify_password("a" * 200, stored) is True
    assert verify_password("a" * 72, stored) is True
    assert verify_password("a" * 71 + "b", stored) is False


def test_access_token_payload_and_algorithm_are_backward_compatible():
    token = create_access_token("user-1", {"role": "admin"}, token_version=7)
    header = pyjwt.get_unverified_header(token)
    assert header["alg"] == ALGORITHM

    # 用 PyJWT 直接解码，验证载荷字段与原 python-jose 签发格式一致。
    payload = pyjwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
    assert payload["sub"] == "user-1"
    assert payload["typ"] == "access"
    assert payload["tv"] == 7
    assert payload["role"] == "admin"
    assert isinstance(payload["exp"], int)
    assert decode_access_token(token) == payload


def test_invalid_access_token_returns_none():
    assert decode_access_token("not-a-token") is None
    foreign = pyjwt.encode({"sub": "x"}, "another-secret", algorithm="HS256")
    assert decode_access_token(foreign) is None


def test_scoped_ticket_roundtrip_and_binding():
    token = create_scoped_ticket(
        "user-1", "file", "file-9", ttl_seconds=60, token_version=3
    )
    payload = decode_scoped_ticket(token, "file", "file-9")
    assert payload is not None
    assert payload["sub"] == "user-1"
    assert payload["tv"] == 3
    assert payload["typ"] == "scope_ticket"
    assert decode_scoped_ticket(token, "file", "other-file") is None
    assert decode_scoped_ticket(token, "preview", "file-9") is None
    assert decode_scoped_ticket(None, "file", "file-9") is None
