from __future__ import annotations

import re
from typing import Any


SECRET_KEYS = {
    "apikey", "key", "password", "token", "joincode", "code", "secret",
    "authorization", "cookie", "servicerole", "refreshtoken", "accesstoken",
    "email", "phone", "ssn", "socialsecuritynumber",
}


def _is_secret_key(key: Any) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
    return normalized in SECRET_KEYS or any(
        marker in normalized
        for marker in ("password", "secret", "token", "authorization", "cookie", "joincode", "servicerole", "apikey")
    )


def redact_secret_text(value: str) -> str:
    text = str(value or "")
    text = re.sub(r"sk-[A-Za-z0-9_-]+", "[secret redacted]", text)
    text = re.sub(r"AIza[0-9A-Za-z_-]+", "[secret redacted]", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*)(bearer|basic)\s+[A-Za-z0-9._~+/\-]+=*", r"\1[secret redacted]", text)
    text = re.sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/\-]+=*", "[secret redacted]", text)
    text = re.sub(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b", "[secret redacted]", text)
    text = re.sub(r"([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s:@]+)@", r"\1[secret redacted]@", text, flags=re.IGNORECASE)
    text = re.sub(r"(?i)(api[_ -]?key|password|token|join[_ -]?code)\s*[:=]\s*\S+", r"\1=[secret redacted]", text)
    return text


def scrub_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        safe = {}
        for key, item in value.items():
            if _is_secret_key(key):
                safe[key] = "[secret redacted]"
            else:
                safe[key] = scrub_metadata(item)
        return safe
    if isinstance(value, list):
        return [scrub_metadata(item) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_metadata(item) for item in value)
    if isinstance(value, str):
        return redact_secret_text(value)
    return value
