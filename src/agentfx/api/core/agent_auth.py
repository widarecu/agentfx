"""Authentication scoped to the read-only evidence API."""

from secrets import compare_digest
from typing import Literal

from fastapi import HTTPException, Request

from .config import settings
from .rate_limiter import RateLimiter

EvidenceAgent = Literal["pe", "devin", "claude-laptop"]
EVIDENCE_KEY_HEADER = "X-AFX-Evidence-Key"
_limiter = RateLimiter()
_CALLS_PER_MINUTE = 60
_WINDOW_SECONDS = 60


class EvidenceAuthRefusal(HTTPException):
    def __init__(self, *, audit: bool, invalid_key: bool):
        self.audit = audit
        if invalid_key and audit:
            super().__init__(status_code=401, detail="Invalid evidence key.")
        else:
            super().__init__(
                status_code=429,
                detail="Evidence rate limit exceeded.",
                headers={"Retry-After": str(_WINDOW_SECONDS)},
            )


async def _auth_refusal(agent: EvidenceAgent | None) -> EvidenceAuthRefusal:
    # A single anonymous bucket caps writes even when callers rotate keys or IPs.
    audit = await _limiter.is_allowed(
        f"refusal:{agent or 'unknown'}", _CALLS_PER_MINUTE, _WINDOW_SECONDS
    )
    return EvidenceAuthRefusal(audit=audit, invalid_key=agent is None)


def _match_key(key: str) -> EvidenceAgent | None:
    keys: tuple[tuple[EvidenceAgent, str], ...] = (
        ("pe", settings.EVIDENCE_KEY_PE.get_secret_value()),
        ("devin", settings.EVIDENCE_KEY_DEVIN.get_secret_value()),
        ("claude-laptop", settings.EVIDENCE_KEY_CLAUDE_LAPTOP.get_secret_value()),
    )
    supplied = key.encode()
    matches = [
        agent
        for agent, configured in keys
        if compare_digest(configured.encode(), supplied) and configured
    ]
    return matches[0] if len(matches) == 1 else None


async def authenticate_evidence_agent(request: Request) -> EvidenceAgent:
    keys = request.headers.getlist(EVIDENCE_KEY_HEADER)
    agent = _match_key(keys[0]) if len(keys) == 1 and keys[0] else None
    if agent is None:
        raise await _auth_refusal(None)
    if not await _limiter.is_allowed(
        f"read:{agent}", _CALLS_PER_MINUTE, _WINDOW_SECONDS
    ):
        raise await _auth_refusal(agent)
    return agent
