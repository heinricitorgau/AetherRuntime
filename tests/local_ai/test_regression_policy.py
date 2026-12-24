"""Tests for local_ai.shared.regression_policy.

The verdict feeds both promotion guards, so a delta that carries no number
(NaN from an average over zero tasks, inf, an unparsable string) must not be
read as "no change". Every comparison against NaN is False, which used to let
such a run through as ``pass``.
"""
from __future__ import annotations

import math

import pytest

from local_ai.shared.regression_policy import classify_deltas


def test_clean_run_passes() -> None:
    result = classify_deltas({"accepted_delta": 0, "avg_score_delta": 0.0})
    assert result["verdict"] == "pass"
    assert result["regression_reasons"] == []


def test_real_drop_is_a_regression() -> None:
    result = classify_deltas({"avg_score_delta": -5.0})
    assert result["verdict"] == "regression"


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, "not-a-number"])
@pytest.mark.parametrize(
    "key", ["avg_score_delta", "compile_delta", "runtime_delta", "accepted_delta"]
)
def test_non_finite_metric_fails_closed(key: str, bad: object) -> None:
    result = classify_deltas({key: bad})
    assert result["regressed"] is True
    assert result["verdict"] in {"regression", "manual_review"}
    assert any(key in reason for reason in result["regression_reasons"])


def test_nan_does_not_hide_an_improvement_signal() -> None:
    # The readable gain is still reported, so a human sees both sides.
    result = classify_deltas({"accepted_delta": 2, "compile_delta": math.nan})
    assert result["verdict"] == "manual_review"


def test_non_finite_task_delta_is_named() -> None:
    result = classify_deltas(
        {}, task_deltas=[{"id": "t1", "delta": -1.0}, {"id": "t7", "delta": math.nan}]
    )
    assert result["verdict"] == "regression"
    assert any("t7" in reason for reason in result["regression_reasons"])
    assert result["largest_drop"]["id"] == "t1"


def test_missing_and_none_metrics_still_default_to_zero() -> None:
    result = classify_deltas({"avg_score_delta": None, "accepted_delta": None})
    assert result["verdict"] == "pass"
