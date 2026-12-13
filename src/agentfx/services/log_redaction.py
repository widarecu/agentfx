"""Sanitize text before storing or serving platform evidence."""

import re
from functools import lru_cache
from urllib.parse import quote

from pydantic import SecretStr

from agentfx.api.core.config import settings

REDACTED = "[redacted]"
MAX_LOG_TEXT = 2048
_MAX_INPUT = 16384
_CREDENTIAL = re.compile(
    r"""(?ix)\b(?:[\w.-]*[_-])?(?:authorization|[\w-]*api[_-]?key|"""
    r"""[\w-]*token|[\w-]*password|passwd|pwd|secret(?:[_-]key)?|"""
    r"""private[_-]?key|credential[s]?|connection[_-]?string|dsn|database[_-]?url|"""
    r"""cookie|set-cookie|x-afx-evidence-key)\b['"]?\s*[:=]"""
)
_HEADER = re.compile(r"(?i)\b(?:bearer|basic)\s+[^\s,;]+")
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s<>\x22\x27]+")
_EMAIL = re.compile(r"[^\s<>()\[\]{},;:\x22\x27/@]+@[^\s<>()\[\]{},;:\x22\x27/@]+")
_ACCOUNT = re.compile(
    r"(?i)(?<!\d)(?:\d{3}-\d{3}-\d{6,}-\d{3}|\d{12,})(?!\d)"
    r"|\b(?:oanda[_. -])?account(?:[_. -]?(?:id|number|no))?['\"]?\s*[:=]\s*[^\s,;]+"
)
_USER_ID = re.compile(
    r"""(?i)(\buser(?:[_. -]id)?\b(?:['"]?\s*[:=]\s*|\s+)['"]?)\d+\b"""
)
_TOKEN = re.compile(
    r"(?i)\b(?:eyJ[\w-]+\.[\w-]+\.[\w-]+|gh[pousr]_[\w-]+|github_pat_[\w-]+|"
    r"sk-[\w-]+|lin_(?:api|oauth)_[\w-]+|(?:a3t|akia|asia)[a-z0-9]{16}|"
    r"[a-z0-9+/=_-]{24,})\b"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


@lru_cache(maxsize=1)
def _configured_secrets() -> re.Pattern | None:
    values = set()
    for name in type(settings).model_fields:
        value = getattr(settings, name)
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        elif not name.endswith(
            ("_KEY", "_TOKEN", "_PASSWORD", "_SECRET", "_ACCOUNT_ID", "_DATABASE_URL")
        ):
            continue
        if isinstance(value, str) and value:
            values.update((value, quote(value, safe="")))
    return (
        re.compile("|".join(map(re.escape, sorted(values, key=lambda v: (-len(v), v)))))
        if values
        else None
    )


def redact(text: str) -> str:
    if len(text) > _MAX_INPUT:
        return REDACTED
    secrets = _configured_secrets()
    if secrets is not None:
        text = secrets.sub(REDACTED, text)
    # Treat the remainder of a credential-bearing message as sensitive: values
    # can contain spaces, escaped JSON, or continuations on following lines.
    match = _CREDENTIAL.search(text)
    if match:
        text = text[: match.start()] + REDACTED
    if re.search(r"(?i)-----begin [^-]*private key-----", text):
        return REDACTED
    for pattern in (_HEADER, _URL, _EMAIL, _ACCOUNT, _TOKEN):
        text = pattern.sub(REDACTED, text)
    text = _USER_ID.sub(r"\g<1>" + REDACTED, text)
    return _CONTROL.sub(" ", text)[:MAX_LOG_TEXT]
