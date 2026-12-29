from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import hashlib
import json
import threading
import time
from typing import Any


@dataclass(frozen=True)
class RequestPolicy:
    limit: int
    window_seconds: int
    daily_budget: int


@dataclass(frozen=True)
class RequestDecision:
    allowed: bool
    remaining: int
    retry_after_seconds: int = 0
    duplicate: bool = False
    reason: str = ""


POLICIES = {
    "ai_chat": RequestPolicy(10, 60, 100),
    "ai_match": RequestPolicy(10, 60, 100),
    "web_research": RequestPolicy(5, 60, 50),
    "provider_call": RequestPolicy(12, 60, 150),
    "search": RequestPolicy(60, 60, 1000),
    "import": RequestPolicy(5, 600, 50),
    "export": RequestPolicy(10, 600, 100),
    "authentication": RequestPolicy(8, 300, 100),
    "signup": RequestPolicy(5, 900, 20),
    "password_reset": RequestPolicy(3, 900, 10),
    "invitation": RequestPolicy(8, 900, 50),
}


def request_fingerprint(*parts: Any) -> str:
    serialized = json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class InMemoryRequestGovernor:
    def __init__(self, *, clock=time.time) -> None:
        self._clock = clock
        self._events: dict[tuple[str, str, str], deque[float]] = defaultdict(deque)
        self._daily: dict[tuple[str, str, str, int], int] = defaultdict(int)
        self._dedup: dict[tuple[str, str, str, str], float] = {}
        self._cache: dict[tuple[str, str, str, str], tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def consume(self, company_id: str, user_id: str, action: str, request_hash: str = "") -> RequestDecision:
        policy = POLICIES.get(action)
        if policy is None:
            raise ValueError("Unsupported request action.")
        company_key = str(company_id or "").strip()
        user_key = str(user_id or "anonymous").strip()
        if not company_key:
            raise ValueError("Workspace is required for request accounting.")
        now = float(self._clock())
        key = (company_key, user_key, action)
        dedup_key = (*key, request_hash)
        with self._lock:
            duplicate_until = self._dedup.get(dedup_key, 0) if request_hash else 0
            if duplicate_until > now:
                return RequestDecision(True, policy.limit, duplicate=True, reason="duplicate")
            events = self._events[key]
            cutoff = now - policy.window_seconds
            while events and events[0] <= cutoff:
                events.popleft()
            day = int(now // 86400)
            daily_key = (*key, day)
            if len(events) >= policy.limit:
                retry_after = max(1, int(events[0] + policy.window_seconds - now) + 1)
                return RequestDecision(False, 0, retry_after, reason="rate_limit")
            if self._daily[daily_key] >= policy.daily_budget:
                return RequestDecision(False, 0, max(1, int((day + 1) * 86400 - now)), reason="daily_budget")
            events.append(now)
            self._daily[daily_key] += 1
            if request_hash:
                self._dedup[dedup_key] = now + min(policy.window_seconds, 300)
            return RequestDecision(True, max(0, policy.limit - len(events)))

    def get_cached(self, company_id: str, user_id: str, action: str, request_hash: str) -> Any | None:
        key = (company_id, user_id or "anonymous", action, request_hash)
        with self._lock:
            item = self._cache.get(key)
            if item is None:
                return None
            expires_at, value = item
            if expires_at <= self._clock():
                self._cache.pop(key, None)
                return None
            return value

    def set_cached(self, company_id: str, user_id: str, action: str, request_hash: str, value: Any, *, ttl_seconds: int = 300) -> None:
        key = (company_id, user_id or "anonymous", action, request_hash)
        with self._lock:
            self._cache[key] = (self._clock() + max(1, ttl_seconds), value)


governor = InMemoryRequestGovernor()
