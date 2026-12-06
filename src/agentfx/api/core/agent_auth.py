"""Authentication scoped to the read-only evidence API."""

from secrets import compare_digest
from typing import Literal

from fastapi import HTTPException, Request

from .config import settings
from .rate_limiter import RateLimiter

EvidenceAgent = Literal["pe", "devin", "claude-laptop"]
EVIDENCE_KEY_HEADER = "X-AFX-Evidence-Key"
_limiter = RateLimiter()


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
        raise HTTPException(status_code=401, detail="Invalid evidence key.")
    if not await _limiter.is_allowed(agent, 60, 60):
        raise HTTPException(
            status_code=429,
            detail="Evidence rate limit exceeded.",
            headers={"Retry-After": "60"},
        )
    return agent
