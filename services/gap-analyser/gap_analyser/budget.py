"""Hard spend-cap guard for Phase 2 LLM calls.

The local gateway already enforces the global USD cap. This guard adds a
Phase 2 sub-cap, persists its own ledger, and fails closed when the gateway
cannot be reached. It is deliberately checked before every model call.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx


class SpendCapReached(RuntimeError):
    """Raised before a call that would exceed the configured spend cap."""

    def __init__(self, message: str, state: "BudgetState | None" = None) -> None:
        super().__init__(message)
        self.state = state


class BudgetUnavailable(RuntimeError):
    """Raised when the gateway budget cannot be read; we fail closed."""


@dataclass
class BudgetState:
    gateway_cap_usd: float
    gateway_spent_usd: float
    gateway_remaining_usd: float
    phase_cap_usd: float
    phase_spent_usd: float
    phase_remaining_usd: float
    last_gateway_spent_usd: float = 0.0
    calls: int = 0
    checked_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BudgetGuard:
    def __init__(
        self,
        gateway_url: str,
        phase_cap_usd: float,
        ledger_path: Path | None = None,
        fetch_budget: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        client: httpx.AsyncClient | None = None,
        cache_ttl_seconds: float = 15.0,
        input_rate_per_million: float = 0.07,
        output_rate_per_million: float = 0.49,
    ) -> None:
        self.gateway_url = gateway_url.rstrip("/")
        self.phase_cap_usd = float(phase_cap_usd)
        self.ledger_path = ledger_path
        self._fetch_budget = fetch_budget
        self._client = client
        self._owns_client = client is None
        self.cache_ttl_seconds = cache_ttl_seconds
        self.input_rate_per_million = input_rate_per_million
        self.output_rate_per_million = output_rate_per_million
        self._state: BudgetState | None = None
        self._last_fetch = 0.0
        self._lock = asyncio.Lock()
        self._ledger = self._read_ledger()

    def _read_ledger(self) -> dict[str, Any]:
        if not self.ledger_path or not self.ledger_path.exists():
            return {"phase_spent_usd": 0.0, "last_gateway_spent_usd": None, "calls": 0}
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"phase_spent_usd": 0.0, "last_gateway_spent_usd": None, "calls": 0}
        return {
            "phase_spent_usd": float(raw.get("phase_spent_usd") or 0.0),
            "last_gateway_spent_usd": raw.get("last_gateway_spent_usd"),
            "calls": int(raw.get("calls") or 0),
        }

    def _write_ledger(self) -> None:
        if not self.ledger_path:
            return
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ledger_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._ledger, indent=2), encoding="utf-8")
        tmp.replace(self.ledger_path)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=10.0)
        return self._client

    async def _default_fetch(self) -> dict[str, Any]:
        client = await self._get_client()
        response = await client.get(f"{self.gateway_url}/budget")
        response.raise_for_status()
        return response.json()

    async def refresh(self, force: bool = False) -> BudgetState:
        async with self._lock:
            now = time.monotonic()
            if (
                not force
                and self._state is not None
                and (now - self._last_fetch) < self.cache_ttl_seconds
            ):
                return self._state

            fetcher = self._fetch_budget or self._default_fetch
            try:
                raw = await fetcher()
            except Exception as exc:  # fail closed
                raise BudgetUnavailable(f"Could not read gateway budget: {exc}") from exc

            gateway_cap = float(raw.get("cap_usd") or 0.0)
            gateway_spent = float(raw.get("spent_usd") or 0.0)
            gateway_remaining = max(0.0, gateway_cap - gateway_spent)

            last_gateway = self._ledger.get("last_gateway_spent_usd")
            if last_gateway is None:
                # First observation: do not charge earlier Phase 1 spend to Phase 2.
                self._ledger["last_gateway_spent_usd"] = gateway_spent
                last_gateway = gateway_spent
            delta = max(0.0, gateway_spent - float(last_gateway))
            if delta > 0:
                self._ledger["phase_spent_usd"] = round(
                    float(self._ledger.get("phase_spent_usd") or 0.0) + delta, 10
                )
                self._ledger["last_gateway_spent_usd"] = gateway_spent
                self._write_ledger()

            phase_spent = float(self._ledger.get("phase_spent_usd") or 0.0)
            state = BudgetState(
                gateway_cap_usd=gateway_cap,
                gateway_spent_usd=gateway_spent,
                gateway_remaining_usd=gateway_remaining,
                phase_cap_usd=self.phase_cap_usd,
                phase_spent_usd=phase_spent,
                phase_remaining_usd=max(0.0, self.phase_cap_usd - phase_spent),
                last_gateway_spent_usd=float(last_gateway),
                calls=int(self._ledger.get("calls") or 0),
                checked_at=time.time(),
            )
            self._state = state
            self._last_fetch = now
            return state

    async def ensure_can_spend(self, estimated_usd: float = 0.0) -> BudgetState:
        state = await self.refresh()
        if state.gateway_remaining_usd <= 0:
            raise SpendCapReached(
                f"Global gateway cap reached (spent ${state.gateway_spent_usd:.6f} of ${state.gateway_cap_usd:.2f}).",
                state,
            )
        if state.phase_spent_usd >= state.phase_cap_usd:
            raise SpendCapReached(
                f"Phase 2 cap reached (spent ${state.phase_spent_usd:.6f} of ${state.phase_cap_usd:.2f}).",
                state,
            )
        if estimated_usd > 0 and state.phase_spent_usd + estimated_usd > state.phase_cap_usd:
            raise SpendCapReached(
                f"Next call would exceed the Phase 2 cap "
                f"(${state.phase_spent_usd:.6f} + ~${estimated_usd:.6f} > ${state.phase_cap_usd:.2f}).",
                state,
            )
        return state

    async def record_call(self) -> BudgetState:
        """Record one completed model call against the ledger."""
        self._ledger["calls"] = int(self._ledger.get("calls") or 0) + 1
        self._write_ledger()
        # Force a refresh so the delta from the just-completed call is captured.
        return await self.refresh(force=True)

    def estimate_cost(self, input_chars: int, max_output_tokens: int) -> float:
        input_tokens = max(1.0, input_chars / 4.0)
        return round(
            (input_tokens / 1_000_000.0) * self.input_rate_per_million
            + (max_output_tokens / 1_000_000.0) * self.output_rate_per_million,
            8,
        )

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None


def budget_summary(state: BudgetState | None) -> dict[str, Any]:
    if state is None:
        return {}
    return {
        "gateway_cap_usd": round(state.gateway_cap_usd, 6),
        "gateway_spent_usd": round(state.gateway_spent_usd, 6),
        "gateway_remaining_usd": round(state.gateway_remaining_usd, 6),
        "phase_cap_usd": round(state.phase_cap_usd, 6),
        "phase_spent_usd": round(state.phase_spent_usd, 6),
        "phase_remaining_usd": round(state.phase_remaining_usd, 6),
        "calls": state.calls,
    }
