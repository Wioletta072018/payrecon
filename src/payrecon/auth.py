from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32
    )
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{_b64(salt)}:{_b64(digest)}"


def is_hashed(stored: str) -> bool:
    return stored.startswith("scrypt:")


def verify_password(password: str, stored: str) -> bool:
    if not is_hashed(stored):
        return hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))
    try:
        _, n, r, p, salt, expected = stored.split(":")
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(base64.b64decode(expected)),
        )
    except ValueError:
        return False
    return hmac.compare_digest(digest, base64.b64decode(expected))


DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


class Verifier:
    """HTTP Basic sends the password with every request; scrypt is slow on purpose, so
    successful checks are remembered by a keyed hash for a few minutes."""

    def __init__(self, ttl_s: float = 300.0, size: int = 256) -> None:
        self._key = secrets.token_bytes(32)
        self._ttl = ttl_s
        self._size = size
        self._ok: OrderedDict[bytes, float] = OrderedDict()
        self._lock = threading.Lock()

    def check(self, password: str, stored: str | None, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if stored is None:
            verify_password(password, DUMMY_HASH)
            return False
        token = hmac.new(self._key, f"{stored}\0{password}".encode(), hashlib.sha256).digest()
        with self._lock:
            seen = self._ok.get(token)
            if seen is not None and now - seen < self._ttl:
                return True
        if not verify_password(password, stored):
            return False
        with self._lock:
            self._ok[token] = now
            self._ok.move_to_end(token)
            while len(self._ok) > self._size:
                self._ok.popitem(last=False)
        return True


class FailureLimiter:
    """At most ``limit`` failed sign-ins per client address within ``window_s`` seconds."""

    def __init__(
        self,
        limit: int = 10,
        window_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_s = window_s
        self.clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, address: str) -> deque[float]:
        failures = self._failures.setdefault(address, deque())
        cutoff = self.clock() - self.window_s
        while failures and failures[0] < cutoff:
            failures.popleft()
        return failures

    def blocked(self, address: str) -> bool:
        with self._lock:
            return len(self._recent(address)) >= self.limit

    def failed(self, address: str) -> None:
        with self._lock:
            self._recent(address).append(self.clock())
            if len(self._failures) > 10_000:
                self._failures = {a: f for a, f in self._failures.items() if f}
