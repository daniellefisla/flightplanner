"""Active PII and secret redaction engine for logs, traces, tool payloads, and LLM prompts.

Design principles (defense-in-depth):
1. **Unstructured text redaction (`redact_text`)**: Detects and scrubs emails, US SSNs,
   Luhn-validated payment card numbers, phone numbers, IPv4 addresses, API keys / Bearer
   tokens, and sensitive URL query parameters (`api_key`, `token`, `password`, `userid`).
2. **Aviation-safe patterns**: Explicitly avoids false positives on ICAO airport codes
   (`KJFK`), VHF radio frequencies (`128.075`), METAR timestamps (`221851Z`), flight
   levels (`FL360`), altitudes (`36000`), and SimBrief OFP IDs.
3. **Structured payload redaction (`redact_data`)**: Recursively scrubs dictionaries and
   lists by sensitive key names while deterministically pseudonymizing pilot/user IDs
   (`pseudonymize_identifier`) so logs and traces remain correlatable without exposing
   raw user identifiers.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

# Pattern order matters: check high-specificity credentials/URLs before generic digits.
_BEARER_TOKEN_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/-]{12,}=*", re.IGNORECASE)
_API_KEY_RE = re.compile(
    r"\b(?:AIza[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}|"
    r"sk-[0-9A-Za-z]{20,}|ya29\.[0-9A-Za-z_-]{20,})\b"
)
_SENSITIVE_URL_PARAM_RE = re.compile(
    r"([?&](?:api_key|apikey|key|token|access_token|secret|password|passwd|userid|username)=)([^&#\s]+)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CREDIT_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
# Matches formatted phone numbers like +1-555-234-5678, (555) 234-5678, 555-234-5678, 555.234.5678
# while avoiding plain aviation numbers (altitudes, METAR codes, frequencies like 128.075).
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?1[-.\s]?)?(?:\(\d{3}\)[-.\s]?|\d{3}[-.\s])\d{3}[-.\s]\d{4}(?!\w)"
)
_IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
)

# Sensitive keys redacted in structured dicts (substring match, lowercased)
_SECRET_KEY_TOKENS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "token",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "ssn",
    "credit_card",
    "card_number",
    "email",
    "phone",
)

# User identifier keys that are deterministically pseudonymized for safe log/trace correlation
_PSEUDONYM_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "simbrief_id",
        "simbrief_user_id",
        "userid",
        "user_id",
        "username",
    }
)


@dataclass
class RedactionResult:
    """Outcome of redacting a text string, including which PII categories matched."""

    text: str
    redacted: bool = False
    categories: list[str] = field(default_factory=list)


def _passes_luhn(digits: str) -> bool:
    """Validate candidate credit card numbers using the Luhn checksum algorithm."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def pseudonymize_identifier(value: str, *, prefix: str = "PILOT") -> str:
    """Return a short deterministic SHA-256 pseudonym safe for logs and OTel spans."""
    cleaned = value.strip()
    if not cleaned:
        return ""
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:10]
    return f"[REDACTED_{prefix}:{digest}]"


def redact_text(text: str) -> RedactionResult:
    """Actively scrub PII and credentials from unstructured text."""
    if not text:
        return RedactionResult(text=text, redacted=False, categories=[])

    categories: set[str] = set()
    result = text

    def _sub_category(pattern: re.Pattern[str], repl: Any, category: str, src: str) -> str:
        new_src, count = pattern.subn(repl, src)
        if count > 0:
            categories.add(category)
        return new_src

    result = _sub_category(_BEARER_TOKEN_RE, r"\1[REDACTED_SECRET]", "secret", result)
    result = _sub_category(_API_KEY_RE, "[REDACTED_API_KEY]", "api_key", result)
    result = _sub_category(_SENSITIVE_URL_PARAM_RE, r"\1[REDACTED]", "url_credential", result)
    result = _sub_category(_EMAIL_RE, "[REDACTED_EMAIL]", "email", result)
    result = _sub_category(_SSN_RE, "[REDACTED_SSN]", "ssn", result)

    # Credit cards require Luhn validation to prevent false positives on IDs/timestamps.
    def _replace_cc(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = re.sub(r"[^0-9]", "", raw)
        if _passes_luhn(digits):
            categories.add("credit_card")
            return "[REDACTED_CREDIT_CARD]"
        return raw

    result = _CREDIT_CARD_CANDIDATE_RE.sub(_replace_cc, result)
    result = _sub_category(_PHONE_RE, "[REDACTED_PHONE]", "phone", result)
    result = _sub_category(_IPV4_RE, "[REDACTED_IP]", "ip_address", result)

    return RedactionResult(
        text=result,
        redacted=bool(categories),
        categories=sorted(categories),
    )


def redact_data(value: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub PII and credentials from nested dicts, lists, and strings."""
    if _depth > 10:
        return "[TRUNCATED]"

    if isinstance(value, str):
        return redact_text(value).text

    if isinstance(value, dict):
        scrubbed: dict[str, Any] = {}
        for key, val in value.items():
            key_str = str(key)
            key_lower = key_str.lower()
            if key_lower in _PSEUDONYM_KEY_TOKENS:
                scrubbed[key_str] = (
                    pseudonymize_identifier(str(val)) if val not in (None, "") else ""
                )
            elif any(tok in key_lower for tok in _SECRET_KEY_TOKENS):
                scrubbed[key_str] = "[REDACTED]" if val not in (None, "") else ""
            else:
                scrubbed[key_str] = redact_data(val, _depth=_depth + 1)
        return scrubbed

    if isinstance(value, (list, tuple)):
        return [redact_data(item, _depth=_depth + 1) for item in value]

    if isinstance(value, (int, float, bool)) or value is None:
        return value

    return redact_text(str(value)).text
