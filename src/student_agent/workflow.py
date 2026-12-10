"""Student multi-agent workflow entry point for Day 24."""

from __future__ import annotations

from typing import Any

from .agents import CoordinatorAgent
from .resilience import ResilientGateway
from .trace import TraceWriter

_COORDINATOR = CoordinatorAgent()


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Solve one customer complaint case using coordinated specialists and MCP evidence."""
    return await _COORDINATOR.solve(case, gateway, trace)
