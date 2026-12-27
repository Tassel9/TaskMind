"""All allocation decisions are testable from pre-dispatch counters alone."""

import json
from dataclasses import asdict, replace

import pytest

from app.context.budget import ContextBudget
from app.context.elastic import Allocation, BudgetMode, BudgetSignal, allocate

BUDGET = ContextBudget(
    context_window=1000,
    reserved_output_tokens=40,
    safety_margin_tokens=60,
    input_budget=900,
    working_input_budget=500,
    hard_trigger_tokens=720,
    hard_target_tokens=540,
    trigger_tokens=400,
    target_tokens=200,
    compact_ceiling_tokens=640,
    forced_target_tokens=320,
    tool_result_budget_tokens=70,
)
SIGNAL = BudgetSignal(headroom=1000, prev_estimate=330, prev_input=310)


def decide(mode, total=365, tools=110, signal=SIGNAL, budget=BUDGET, **kwargs):
    return allocate(
        mode=mode,
        budget=budget,
        total=total,
        tool_tokens=tools,
        signal=signal,
        **kwargs,
    )


@pytest.mark.parametrize(
    "mode,limits",
    [
        (BudgetMode.BASE, (70, 70, 70, 70)),
        (BudgetMode.FIXED, (120, 120, 120, 120)),
        (BudgetMode.WATERMARK, (120, 120, 120, 70)),
        (BudgetMode.DYNAMIC, (70, 71, 120, 70)),
    ],
)
def test_tool_thresholds(mode, limits):
    assert tuple(decide(mode, tools=t).effective for t in (70, 71, 120, 121)) == limits
    assert decide(mode, high_ratio=0.25).effective == 70


@pytest.mark.parametrize("mode", list(BudgetMode))
def test_missing_input_or_hard_guard_keeps_base(mode):
    for s in (
        None,
        replace(SIGNAL, prev_estimate=0),
        replace(SIGNAL, prev_input=0),
        replace(SIGNAL, prev_estimate=365),
        replace(SIGNAL, prev_estimate=366),
        replace(SIGNAL, headroom=405),
    ):
        result = decide(mode, signal=s)
        assert result.mode == mode and result.reason
        assert result.effective == result.base == 70
    # Even a very optimistic model correction cannot override any hard boundary.
    for key in ("compact_ceiling_tokens", "input_budget", "hard_trigger_tokens"):
        budget = replace(BUDGET, **{key: 365})
        result = decide(mode, signal=replace(SIGNAL, prev_input=1), budget=budget)
        assert result.effective == 70


def test_soft_boundary_and_forecast_are_strictly_separate_from_execution_limits():
    signal = replace(SIGNAL, headroom=406)
    assert decide(BudgetMode.FIXED, signal=signal, high_ratio=0.604).effective == 120
    assert decide(BudgetMode.WATERMARK, total=400).effective == 120
    assert decide(BudgetMode.FIXED, total=639).effective == 120
    assert decide(BudgetMode.FIXED, total=640).effective == 70
    assert decide(BudgetMode.DYNAMIC, total=399) == Allocation(
        BudgetMode.DYNAMIC, 70, 110, 110, "granted", 399, 0, 69
    )
    denied = decide(BudgetMode.DYNAMIC, total=400)
    assert (denied.ceiling, denied.effective, denied.reason) == (109, 70, "soft_limit")
    assert decide(BudgetMode.DYNAMIC, total=439).ceiling == 70
    assert decide(BudgetMode.USAGE, total=419).effective == 110
    assert decide(BudgetMode.USAGE, total=420).effective == 70
    assert (
        decide(BudgetMode.USAGE, signal=replace(SIGNAL, prev_input=365)).effective == 70
    )


def test_ema_scales_only_increment_with_upward_rounding():
    signal = replace(SIGNAL, ratio=0.5, prev_input=354)
    result = decide(BudgetMode.EMA, total=419, signal=signal)
    assert (result.delta, result.forecast, result.effective) == (89, 399, 110)
    assert (
        decide(
            BudgetMode.EMA, total=419, signal=replace(signal, prev_input=355)
        ).effective
        == 70
    )
    for ratio in (float("nan"), float("inf"), 0, -1):
        assert (
            decide(BudgetMode.EMA, signal=replace(signal, ratio=ratio)).effective == 70
        )


def test_growth_reserves_current_and_at_most_two_previous_increments():
    assert decide(BudgetMode.GROWTH).reserve == 35
    assert decide(BudgetMode.GROWTH).effective == 70  # 365 + 35 == trigger
    signal = replace(SIGNAL, growth=(500, 30, 4))
    result = decide(BudgetMode.GROWTH, total=364, signal=signal)
    assert (result.reserve, result.effective) == (34, 110)
    signal = replace(SIGNAL, growth=(36, 30))
    assert decide(BudgetMode.GROWTH, total=364, signal=signal).effective == 70


def test_shared_slack_is_local_and_serializable():
    # T - base = 40. Count the 60 already injected only once at P=399.
    ok = decide(BudgetMode.SHARED, total=399, shared_capacity=100, shared_used=60)
    rejected = decide(BudgetMode.SHARED, shared_capacity=100, shared_used=61)
    assert (ok.effective, ok.reserve) == (110, 0)
    assert (rejected.effective, rejected.ceiling) == (70, 109)
    assert rejected.reason == "shared_limit"
    assert json.loads(json.dumps(asdict(ok))) == {
        "mode": "shared",
        "base": 70,
        "ceiling": 110,
        "effective": 110,
        "reason": "granted",
        "forecast": 399,
        "reserve": 0,
        "delta": 69,
        "shared_capacity": 100,
        "shared_used": 60,
        "shared_available": 40,
    }


@pytest.mark.parametrize("total", [365, 399, 400, 410, 640])
def test_absent_components_use_dynamic_and_existing_guards(total):
    plain = decide(BudgetMode.DYNAMIC, total=total)
    assert decide(BudgetMode.SHARED, total=total) == replace(
        plain, mode=BudgetMode.SHARED
    )
    assert decide(
        BudgetMode.DYNAMIC, total=total, shared_capacity=1, shared_used=1
    ) == plain
    shared = decide(
        BudgetMode.SHARED, total=total, shared_capacity=10000, shared_used=1
    )
    assert shared.effective == plain.effective


@pytest.mark.parametrize("used", [None, -1, 100, 120, 999])
def test_exhausted_or_unmeasured_components_do_not_reduce_base(used):
    result = decide(BudgetMode.SHARED, shared_capacity=100, shared_used=used)
    assert result.ceiling == result.effective == result.base == 70
    assert result.shared_available == 0
