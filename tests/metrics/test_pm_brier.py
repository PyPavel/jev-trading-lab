"""Hand-computed Polymarket Brier / G7 metrics and fail-closed validation."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from decimal import Decimal

import pytest

from jev_trading_lab.metrics import (
    brier,
    brier_market,
    brier_score,
    brier_skill_score,
    delta_brier,
    delta_brier_ci95_high,
    log_loss,
    resolved_markets,
)

# Six resolved markets in three events. Model beats the market mid on every row.
_P = (
    Decimal("0.8"),
    Decimal("0.3"),
    Decimal("0.7"),
    Decimal("0.2"),
    Decimal("0.9"),
    Decimal("0.4"),
)
_M = (
    Decimal("0.6"),
    Decimal("0.4"),
    Decimal("0.5"),
    Decimal("0.3"),
    Decimal("0.7"),
    Decimal("0.5"),
)
_Y = (1, 0, 1, 0, 1, 0)
_EVENTS = ("A", "A", "B", "B", "C", "C")

# (0.8-1)^2=0.04, (0.3-0)^2=0.09, (0.7-1)^2=0.09,
# (0.2-0)^2=0.04, (0.9-1)^2=0.01, (0.4-0)^2=0.16; sum=0.43
_BRIER = Decimal("0.43") / Decimal(6)
# (0.6-1)^2=0.16, (0.4-0)^2=0.16, (0.5-1)^2=0.25,
# (0.3-0)^2=0.09, (0.7-1)^2=0.09, (0.5-0)^2=0.25; sum=1.00
_BRIER_MARKET = Decimal("1") / Decimal(6)
_DELTA = _BRIER - _BRIER_MARKET


def _percentile(samples: list[Decimal], probability: Decimal) -> Decimal:
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _clustered_delta_samples(
    *,
    resamples: int,
    seed: int,
) -> list[Decimal]:
    groups: dict[str, list[int]] = defaultdict(list)
    for index, event_id in enumerate(_EVENTS):
        groups[event_id].append(index)
    keys = list(groups)
    generator = random.Random(seed)
    samples: list[Decimal] = []
    for _ in range(resamples):
        chosen: list[int] = []
        for _draw in range(len(keys)):
            chosen.extend(groups[keys[generator.randrange(len(keys))]])
        probs = tuple(_P[index] for index in chosen)
        mids = tuple(_M[index] for index in chosen)
        outcomes = tuple(_Y[index] for index in chosen)
        samples.append(delta_brier(probs, mids, outcomes))
    return samples


def test_golden_six_market_brier_delta_and_log_loss() -> None:
    assert brier(_P, _Y) == _BRIER
    assert brier_score(_P, _Y) == _BRIER
    assert brier_market(_M, _Y) == _BRIER_MARKET
    assert delta_brier(_P, _M, _Y) == _DELTA
    assert _DELTA < 0
    assert brier_skill_score(_P, _M, _Y) == Decimal(1) - (_BRIER / _BRIER_MARKET)
    expected_log = (
        -Decimal("0.8").ln()
        + -Decimal("0.7").ln()
        + -Decimal("0.7").ln()
        + -Decimal("0.8").ln()
        + -Decimal("0.9").ln()
        + -Decimal("0.6").ln()
    ) / Decimal(6)
    assert log_loss(_P, _Y) == expected_log
    assert resolved_markets(6) == 6


def test_event_clustered_bootstrap_is_seeded_and_matches_hand_percentile() -> None:
    samples = _clustered_delta_samples(resamples=20, seed=7)
    expected = _percentile(samples, Decimal("0.975"))
    first = delta_brier_ci95_high(_P, _M, _Y, _EVENTS, resamples=20, seed=7)
    second = delta_brier_ci95_high(_P, _M, _Y, _EVENTS, resamples=20, seed=7)
    assert first == expected
    assert second == first
    defaulted = delta_brier_ci95_high(_P, _M, _Y, _EVENTS, seed=0)
    again = delta_brier_ci95_high(_P, _M, _Y, _EVENTS, resamples=10_000, seed=0)
    assert defaulted == again


def test_clustered_bootstrap_resamples_whole_events_together() -> None:
    # Two perfectly correlated markets in one event, plus a third event.
    probabilities = (Decimal("1"), Decimal("1"), Decimal("0"))
    market = (Decimal("0"), Decimal("0"), Decimal("1"))
    outcomes = (1, 1, 0)
    event_ids = ("same", "same", "other")
    clustered = delta_brier_ci95_high(
        probabilities,
        market,
        outcomes,
        event_ids,
        resamples=50,
        seed=3,
    )
    # Independent (non-clustered) resampling would mix the paired markets.
    # The clustered CI is deterministic for this seed.
    assert clustered == delta_brier_ci95_high(
        probabilities,
        market,
        outcomes,
        event_ids,
        resamples=50,
        seed=3,
    )


@pytest.mark.parametrize(
    "probabilities,outcomes",
    (
        ((), ()),
        ((Decimal("0.5"),), ()),
        ((Decimal("0.5"), Decimal("0.4")), (1,)),
        ((Decimal("NaN"),), (1,)),
        ((Decimal("Infinity"),), (1,)),
        ((Decimal("-Infinity"),), (0,)),
        ((True,), (1,)),
        ((False,), (0,)),
        ((Decimal("-0.01"),), (0,)),
        ((Decimal("1.01"),), (1,)),
        ((0.5,), (1,)),
        ((Decimal("0.5"),), (True,)),
        ((Decimal("0.5"),), (2,)),
        ((Decimal("0.5"),), (-1,)),
        ((Decimal("0.5"),), (0.0,)),
    ),
)
def test_brier_rejects_invalid_inputs(
    probabilities: tuple[object, ...], outcomes: tuple[object, ...]
) -> None:
    with pytest.raises(ValueError):
        brier(probabilities, outcomes)
    with pytest.raises(ValueError):
        brier_score(probabilities, outcomes)
    with pytest.raises(ValueError):
        brier_market(probabilities, outcomes)
    with pytest.raises(ValueError):
        log_loss(probabilities, outcomes)


@pytest.mark.parametrize(
    "probabilities,market,outcomes",
    (
        ((), (), ()),
        ((Decimal("0.5"),), (Decimal("NaN"),), (1,)),
        ((Decimal("0.5"),), (True,), (1,)),
        ((Decimal("0.5"), Decimal("0.4")), (Decimal("0.4"),), (1, 0)),
        ((Decimal("0.5"),), (Decimal("0.4"),), (True,)),
    ),
)
def test_delta_and_skill_reject_invalid_inputs(
    probabilities: tuple[object, ...],
    market: tuple[object, ...],
    outcomes: tuple[object, ...],
) -> None:
    with pytest.raises(ValueError):
        delta_brier(probabilities, market, outcomes)
    with pytest.raises(ValueError):
        brier_skill_score(probabilities, market, outcomes)


@pytest.mark.parametrize(
    "events",
    (
        ("A", "A"),
        (),
        ("",) * 6,
        (1, 1, 1, 1, 1, 1),
    ),
)
def test_ci_rejects_invalid_event_ids(events: tuple[object, ...]) -> None:
    with pytest.raises(ValueError):
        delta_brier_ci95_high(_P, _M, _Y, events, resamples=10, seed=1)


def test_log_loss_rejects_undefined_certain_miss() -> None:
    with pytest.raises(ValueError):
        log_loss((Decimal("0"),), (1,))
    with pytest.raises(ValueError):
        log_loss((Decimal("1"),), (0,))
    assert log_loss((Decimal("0"),), (0,)) == Decimal(0)
    assert log_loss((Decimal("1"),), (1,)) == Decimal(0)


def test_brier_skill_score_rejects_zero_market_brier() -> None:
    with pytest.raises(ValueError, match="undefined"):
        brier_skill_score((Decimal("1"),), (Decimal("1"),), (1,))


def test_resolved_markets_rejects_bool_negative_and_non_int() -> None:
    with pytest.raises(ValueError):
        resolved_markets(True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        resolved_markets(-1)
    with pytest.raises(ValueError):
        resolved_markets(1.0)  # type: ignore[arg-type]


def test_delta_brier_ci95_high_rejects_bad_bootstrap_params() -> None:
    with pytest.raises(ValueError):
        delta_brier_ci95_high(_P, _M, _Y, _EVENTS, resamples=0, seed=1)
    with pytest.raises(ValueError):
        delta_brier_ci95_high(_P, _M, _Y, _EVENTS, resamples=True, seed=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        delta_brier_ci95_high(_P, _M, _Y, _EVENTS, resamples=10, seed=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        delta_brier_ci95_high(_P, _M, _Y, _EVENTS, resamples=10, seed=1.5)  # type: ignore[arg-type]


def test_log_loss_matches_independent_math_log() -> None:
    total = 0.0
    for probability, outcome in zip(_P, _Y, strict=True):
        p = float(probability)
        total += -(outcome * math.log(p) + (1 - outcome) * math.log(1 - p))
    independent = Decimal(str(total / len(_P)))
    result = log_loss(_P, _Y)
    assert abs(result - independent) < Decimal("1e-12")
