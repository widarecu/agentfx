"""Apply the evolution child's address-space cap.

The worker uses a separate wall-clock backstop; aggregate process CPU
time is not comparable to elapsed time, especially with native threads.
"""

from __future__ import annotations

import logging
import os
import resource
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


def _default_max_ram_bytes() -> int:
    """Resolve the RLIMIT_AS cap, env-configurable via
    ``EVOLUTION_CHILD_MAX_RAM_GB`` (whole gigabytes).

    Default raised to 6 GiB in 2026-05 after Railway staging hit
    MemoryError at *module import time* with the previous 2 GiB cap:
    glibc malloc reserves ~128 MiB of virtual address space per arena,
    one set of arenas per CPU core. Local Docker Desktop with 2–4 vCPUs
    stayed under 2 GiB; Railway containers with 8+ vCPUs blew past it
    just importing numpy + pandas + scipy + sklearn + anthropic before
    any orchestrator logic ran.

    The cap is on RLIMIT_AS (virtual address space), NOT resident set
    size, so 6 GiB is well below Railway's 24 GiB plan and still gives
    a sane backstop for runaway pandas merges.
    """
    raw = os.environ.get("EVOLUTION_CHILD_MAX_RAM_GB", "6")
    try:
        gb = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "invalid EVOLUTION_CHILD_MAX_RAM_GB=%r; falling back to 6 GiB", raw
        )
        gb = 6.0
    return int(gb * 1024 * 1024 * 1024)


@dataclass(frozen=True)
class ResourceLimits:
    """Per-run resource caps applied inside the child process."""

    # Cap on the child's virtual address space. Default 6 GiB,
    # configurable via EVOLUTION_CHILD_MAX_RAM_GB. See the helper's
    # docstring for why 2 GiB (the previous default) was insufficient
    # on Railway-class boxes.
    max_ram_bytes: int = field(default_factory=_default_max_ram_bytes)


def apply_resource_limits(limits: ResourceLimits) -> None:
    """Apply the address-space cap to the current process.

    Idempotent (calling twice with the same limits is fine). Lowering an
    existing limit is allowed; raising a hard limit requires root, so we
    only set the soft limit and leave the hard limit alone.

    Args:
        limits: The cap to apply.

    Raises:
        ValueError: if the cap is non-positive.
    """
    if limits.max_ram_bytes <= 0:
        raise ValueError(f"max_ram_bytes must be > 0 (got {limits.max_ram_bytes})")
    # Address space (mostly equivalent to virtual memory on Linux). On
    # macOS RLIMIT_AS is honoured; some BSDs ignore it.
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        new_soft = (
            min(limits.max_ram_bytes, hard)
            if hard != resource.RLIM_INFINITY
            else limits.max_ram_bytes
        )
        resource.setrlimit(resource.RLIMIT_AS, (new_soft, hard))
        logger.info("set RLIMIT_AS soft=%d hard=%d", new_soft, hard)
    except (ValueError, OSError) as e:  # noqa: PERF203
        # On some platforms RLIMIT_AS isn't enforceable — log and continue.
        logger.warning("failed to set RLIMIT_AS: %s", e)


__all__ = ["ResourceLimits", "apply_resource_limits"]
