from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives.kdf.scrypt import Scrypt


@dataclass
class JoinAttemptLimiter:
    max_attempts: int = 8
    window: timedelta = timedelta(minutes=15)
    _attempts: dict[tuple[str, str], list[datetime]] = field(default_factory=dict)

    def allowed(self, user_id: str, company_id: str, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        key = (user_id, company_id)
        recent = [stamp for stamp in self._attempts.get(key, []) if now - stamp <= self.window]
        self._attempts[key] = recent
        return len(recent) < self.max_attempts

    def record_failure(self, user_id: str, company_id: str, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        self._attempts.setdefault((user_id, company_id), []).append(now)


def hash_join_code(code: str, salt: bytes | None = None) -> str:
    if not code:
        raise ValueError("join code is required")
    salt = salt or secrets.token_bytes(16)
    digest = hmac.new(salt, code.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"hmac-sha256:v1:{salt.hex()}:{digest}"


def hash_join_code_scrypt(code: str, salt: bytes | None = None) -> str:
    if not code:
        raise ValueError("join code is required")
    salt = salt or secrets.token_bytes(16)
    kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
    digest = kdf.derive(code.encode("utf-8"))
    return f"scrypt:v1:{salt.hex()}:{digest.hex()}"


def verify_join_code(code: str, stored_hash: str) -> bool:
    if not code or not stored_hash:
        return False
    try:
        scheme, version, salt_hex, digest_hex = stored_hash.split(":", 3)
    except ValueError:
        return False
    if scheme == "hmac-sha256" and version == "v1":
        salt = bytes.fromhex(salt_hex)
        expected = digest_hex
        actual = hmac.new(salt, code.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(actual, expected)
    if scheme != "scrypt" or version != "v1":
        return False
    salt = bytes.fromhex(salt_hex)
    expected = bytes.fromhex(digest_hex)
    kdf = Scrypt(salt=salt, length=len(expected), n=2**14, r=8, p=1)
    actual = kdf.derive(code.encode("utf-8"))
    return hmac.compare_digest(actual, expected)

def generate_join_code() -> str:
    return secrets.token_urlsafe(18)
