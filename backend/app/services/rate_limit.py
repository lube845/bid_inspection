"""登录失败计数与临时锁定。

同时按 ``(client_ip, username)`` 与 ``client_ip`` 两个维度统计失败次数：

- 有 Redis 时使用 ``INCR`` + ``EXPIRE`` 做原子计数，多进程 / 多副本共享；
- 无 Redis（例如测试环境或 Redis 暂时不可用）时自动退回进程内线程安全字典；
- 达到上限后返回 ``Retry-After`` 秒数，由登录路由转成 429；
- 登录成功后清除该账号与来源 IP 的失败计数。
"""

from __future__ import annotations

import hashlib
import math
import threading
import time

from fastapi import Request

from app.core.config import settings

PAIR_KEY_PREFIX = "login:fail:pair:"
IP_KEY_PREFIX = "login:fail:ip:"


def client_ip(request: Request) -> str:
    """取真实客户端 IP；部署在 Nginx 后面时优先使用代理写入的转发头。"""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    return request.client.host if request.client else "unknown"


class LoginRateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}
        self._redis = None
        self._redis_checked = False

    @property
    def enabled(self) -> bool:
        return bool(settings.login_rate_limit_enabled)

    @property
    def max_attempts(self) -> int:
        return max(1, int(settings.login_max_attempts))

    @property
    def lockout_seconds(self) -> int:
        return max(1, int(settings.login_lockout_seconds))

    def _redis_client(self):
        if self._redis_checked:
            return self._redis
        self._redis_checked = True
        if settings.environment.strip().lower() == "test":
            return None
        try:
            import redis

            client = redis.Redis.from_url(
                settings.redis_url,
                socket_connect_timeout=0.2,
                socket_timeout=0.2,
                decode_responses=True,
            )
            client.ping()
            self._redis = client
        except Exception:  # Redis 未启动 / 网络不可达时退回进程内计数
            self._redis = None
        return self._redis

    def _forget_redis(self) -> None:
        self._redis = None
        self._redis_checked = True

    @staticmethod
    def _username_digest(username: str) -> str:
        normalized = (username or "").strip().lower().encode("utf-8")
        return hashlib.sha256(normalized).hexdigest()[:32]

    def _keys(self, ip: str, username: str) -> tuple[str, str]:
        return (
            f"{PAIR_KEY_PREFIX}{ip}:{self._username_digest(username)}",
            f"{IP_KEY_PREFIX}{ip}",
        )

    def _state(self, key: str) -> tuple[int, int]:
        client = self._redis_client()
        if client is not None:
            try:
                pipe = client.pipeline()
                pipe.get(key)
                pipe.ttl(key)
                value, ttl = pipe.execute()
                return int(value or 0), max(0, int(ttl or 0))
            except Exception:
                self._forget_redis()

        now = time.monotonic()
        with self._lock:
            count, expires = self._failures.get(key, (0, 0.0))
            if expires <= now:
                self._failures.pop(key, None)
                return 0, 0
            return count, max(0, math.ceil(expires - now))

    def _increment(self, key: str) -> int:
        client = self._redis_client()
        if client is not None:
            try:
                pipe = client.pipeline()
                pipe.incr(key)
                pipe.expire(key, self.lockout_seconds)
                count, _ = pipe.execute()
                return int(count)
            except Exception:
                self._forget_redis()

        now = time.monotonic()
        with self._lock:
            count, expires = self._failures.get(key, (0, 0.0))
            if expires <= now:
                count = 0
            count += 1
            self._failures[key] = (count, now + self.lockout_seconds)
            return count

    def _delete(self, key: str) -> None:
        client = self._redis_client()
        if client is not None:
            try:
                client.delete(key)
                return
            except Exception:
                self._forget_redis()
        with self._lock:
            self._failures.pop(key, None)

    def check(self, ip: str, username: str) -> int | None:
        """已锁定时返回建议的 ``Retry-After`` 秒数，否则返回 ``None``。"""
        if not self.enabled:
            return None
        retry_after = 0
        for key in self._keys(ip, username):
            count, ttl = self._state(key)
            if count >= self.max_attempts:
                retry_after = max(retry_after, ttl or self.lockout_seconds)
        return retry_after or None

    def record_failure(self, ip: str, username: str) -> int | None:
        """记录一次失败；本次失败达到上限时返回锁定秒数。"""
        if not self.enabled:
            return None
        counts = [self._increment(key) for key in self._keys(ip, username)]
        if max(counts) >= self.max_attempts:
            return self.lockout_seconds
        return None

    def reset(self, ip: str, username: str) -> None:
        """登录成功后清除该账号与来源 IP 的失败计数。"""
        for key in self._keys(ip, username):
            self._delete(key)

    def clear(self) -> None:
        """清空全部计数（测试 / 运维手动解封用）。"""
        with self._lock:
            self._failures.clear()
        client = self._redis_client()
        if client is not None:
            try:
                for key in client.scan_iter(match="login:fail:*", count=100):
                    client.delete(key)
            except Exception:
                self._forget_redis()


login_limiter = LoginRateLimiter()
