"""Tests for the Phase 2 spend-cap guard."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gap_analyser.budget import (  # noqa: E402
    BudgetGuard,
    BudgetUnavailable,
    SpendCapReached,
)


def test_refuses_when_phase_cap_reached(settings, tmp_path):
    ledger = tmp_path / "phase-cap-ledger.json"
    ledger.write_text(
        json.dumps(
            {
                "phase_spent_usd": settings.max_usd,
                "last_gateway_spent_usd": 1.0,
                "calls": 2,
            }
        ),
        encoding="utf-8",
    )

    async def fetch_budget():
        return {"cap_usd": 50.0, "spent_usd": 1.0}

    guard = BudgetGuard(
        settings.gateway_url,
        settings.max_usd,
        ledger_path=ledger,
        fetch_budget=fetch_budget,
    )

    with pytest.raises(SpendCapReached) as excinfo:
        asyncio.run(guard.ensure_can_spend())

    assert "Phase 2 cap" in str(excinfo.value)
    state = excinfo.value.state
    assert state is not None
    assert state.phase_spent_usd == pytest.approx(settings.max_usd)
    assert state.phase_remaining_usd == pytest.approx(0.0)
    assert state.gateway_remaining_usd > 0


def test_refuses_when_gateway_remaining_is_zero(settings, tmp_path):
    async def fetch_budget():
        return {"cap_usd": 5.0, "spent_usd": 5.0}

    guard = BudgetGuard(
        settings.gateway_url,
        settings.max_usd,
        ledger_path=tmp_path / "gateway-ledger.json",
        fetch_budget=fetch_budget,
    )

    with pytest.raises(SpendCapReached) as excinfo:
        asyncio.run(guard.ensure_can_spend())

    assert "Global gateway cap" in str(excinfo.value)
    state = excinfo.value.state
    assert state is not None
    assert state.gateway_remaining_usd == pytest.approx(0.0)


def test_gateway_delta_is_counted_once_and_persisted(settings, tmp_path):
    ledger = tmp_path / "delta-ledger.json"
    gateway_spent = {"usd": 1.0}

    async def fetch_budget():
        return {"cap_usd": 10.0, "spent_usd": gateway_spent["usd"]}

    async def scenario():
        guard = BudgetGuard(
            settings.gateway_url,
            5.0,
            ledger_path=ledger,
            fetch_budget=fetch_budget,
        )

        first = await guard.refresh()
        # The first observation is a baseline: earlier gateway spend is not Phase 2 spend.
        assert first.phase_spent_usd == pytest.approx(0.0)

        gateway_spent["usd"] = 1.5
        second = await guard.refresh(force=True)
        assert second.phase_spent_usd == pytest.approx(0.5)

        # Re-reading the same gateway total must not charge the delta again.
        third = await guard.refresh(force=True)
        assert third.phase_spent_usd == pytest.approx(0.5)

        persisted = json.loads(ledger.read_text(encoding="utf-8"))
        assert persisted["phase_spent_usd"] == pytest.approx(0.5)
        assert persisted["last_gateway_spent_usd"] == pytest.approx(1.5)

        # Phase spend survives a new guard instance pointed at the same ledger.
        restarted = BudgetGuard(
            settings.gateway_url,
            5.0,
            ledger_path=ledger,
            fetch_budget=fetch_budget,
        )
        after_restart = await restarted.refresh()
        assert after_restart.phase_spent_usd == pytest.approx(0.5)

        gateway_spent["usd"] = 2.0
        after_more = await restarted.refresh(force=True)
        assert after_more.phase_spent_usd == pytest.approx(1.0)
        assert json.loads(ledger.read_text(encoding="utf-8"))[
            "phase_spent_usd"
        ] == pytest.approx(1.0)

    asyncio.run(scenario())


def test_fails_closed_when_budget_fetcher_raises(settings, tmp_path):
    async def boom():
        raise RuntimeError("gateway unreachable")

    async def scenario():
        guard = BudgetGuard(
            settings.gateway_url,
            settings.max_usd,
            ledger_path=tmp_path / "boom-ledger.json",
            fetch_budget=boom,
        )

        with pytest.raises(BudgetUnavailable, match="gateway unreachable"):
            await guard.refresh()
        with pytest.raises(BudgetUnavailable, match="gateway unreachable"):
            await guard.ensure_can_spend()

    asyncio.run(scenario())


def test_estimate_cost_is_sane_for_a_typical_call(settings):
    guard = BudgetGuard(settings.gateway_url, settings.max_usd)

    cost = guard.estimate_cost(10_000, 2_000)

    # 2,500 input tokens at $0.07/M plus 2,000 output tokens at $0.49/M.
    assert cost == pytest.approx(0.001155, abs=1e-9)
    assert 0 < cost < 0.01
    assert cost < settings.max_usd
    assert guard.estimate_cost(20_000, 2_000) > cost
