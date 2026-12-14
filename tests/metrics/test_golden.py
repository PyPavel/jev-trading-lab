"""Hand-computed metric values. Arithmetic is in the comments."""

from __future__ import annotations

from decimal import Decimal

import pytest

from jev_trading_lab.metrics import (
    block_bootstrap,
    deflated_sharpe,
    excess_return,
    excess_return_ci95_low,
    fees_total_usd,
    fill_price_diff,
    hit_rate,
    llm_cost_total_usd,
    max_drawdown,
    money_usd,
    net_return,
    sharpe,
    slippage_total_usd,
    trade_match_rate,
    trades,
    turnover,
)

_SERIES = (
    Decimal("0.01"),
    Decimal("-0.02"),
    Decimal("0.03"),
    Decimal("0.00"),
)


def _annualised_mean(sample: tuple[Decimal, ...] | list[Decimal]) -> Decimal:
    return sum(sample, start=Decimal(0)) / len(sample) * 252


def test_sharpe_of_two_percent_and_zero() -> None:
    # mean = 0.01
    # sample variance = ((0.01)^2 + (-0.01)^2) / 1 = 0.0002
    # sharpe = 0.01 / sqrt(0.0002) * sqrt(252)
    result = sharpe((Decimal("0.02"), Decimal("0.00")))
    assert result == Decimal("11.22497216032182415675124620")


def test_sharpe_rejects_zero_variance_and_a_single_point() -> None:
    with pytest.raises(ValueError, match="zero variance"):
        sharpe((Decimal("0.01"), Decimal("0.01")))
    with pytest.raises(ValueError, match="at least two"):
        sharpe((Decimal("0.01"),))


def test_max_drawdown_and_net_return() -> None:
    # 100 -> 80 is a 20/80 wait: peak 100, trough 80, (100-80)/100 = 0.25
    assert max_drawdown((100, 80, 120, 90)) == Decimal("0.25")
    # peak 1_200_000, trough 900_000: 300_000/1_200_000 = 0.25
    path = (1_000_000, 1_100_000, 1_050_000, 1_200_000, 900_000, 1_300_000)
    assert max_drawdown(path) == Decimal("0.25")
    # (1_300_000 - 1_000_000) / 1_000_000 = 0.3
    assert net_return(1_000_000, 1_300_000) == Decimal("0.3")


def test_drawdown_is_one_when_equity_later_hits_zero() -> None:
    assert max_drawdown((100, 0)) == Decimal(1)
    with pytest.raises(ValueError, match="positive equity peak"):
        max_drawdown((0, 10))


def test_block_bootstrap_seed_seven_matches_the_hand_draws() -> None:
    # Circular blocks of length 2, Random(7).randrange, five resamples.
    # Starts and annualised means: (2,1)->2.52, (3,0)->0, (0,0)->-1.26,
    # (2,0)->1.26, (1,0)->0.
    samples = block_bootstrap(
        _SERIES,
        block_length=2,
        resamples=5,
        seed=7,
        statistic=_annualised_mean,
    )
    assert samples == (
        Decimal("2.52"),
        Decimal("0.00"),
        Decimal("-1.260"),
        Decimal("1.260"),
        Decimal("0.00"),
    )
    again = block_bootstrap(
        _SERIES,
        block_length=2,
        resamples=5,
        seed=7,
        statistic=_annualised_mean,
    )
    assert again == samples
    # Ordered [-1.26, 0, 0, 1.26, 2.52]. Position (5-1)*0.025 = 0.1.
    # -1.26 + 0.1 * (0 - -1.26) = -1.134
    assert excess_return_ci95_low(
        _SERIES, block_length=2, resamples=5, seed=7
    ) == Decimal("-1.134")


def test_bootstrap_parameters_have_no_defaults() -> None:
    with pytest.raises(TypeError):
        block_bootstrap(_SERIES, block_length=2, resamples=5, seed=7)  # type: ignore[call-arg]


def test_deflated_sharpe_matches_an_independent_normal_cdf() -> None:
    # Hand values from statistics.NormalDist, not from metrics.py.
    # T=5, moments / T, raw kurtosis.
    # SR = 0.2785430072655778
    # skew = 0.40340711397083673
    # raw kurtosis = 1.7636741973840662
    # scale = 1 - skew*SR + (kurtosis-1)/4*SR^2 = 0.9024464153921851
    # N=1 forces SR0=0, so DSR is PSR: Phi(SR*sqrt(T-1)/sqrt(scale))
    # N=10 and trial_sr_variance=0.04:
    # SR0 = sqrt(0.04) * ((1-γ)*Φ⁻¹(1-1/10) + γ*Φ⁻¹(1-1/(10*e)))
    # γ = 0.5772156649015329
    # The previous single-series benchmark on this fixture was 0.1562179590701696.
    series = (
        Decimal("0.01"),
        Decimal("-0.01"),
        Decimal("0.02"),
        Decimal("0.00"),
        Decimal("-0.005"),
    )
    variance = Decimal("0.04")
    psr = deflated_sharpe(series, 1, trial_sr_variance=variance)
    assert psr == Decimal("0.7212046027422025")
    assert deflated_sharpe(series, 1, trial_sr_variance=Decimal("0")) == psr
    assert deflated_sharpe(series, 10, trial_sr_variance=variance) == Decimal(
        "0.46947696503440683"
    )
    with pytest.raises(TypeError):
        deflated_sharpe(series, 10)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="at least 1"):
        deflated_sharpe(series, 0, trial_sr_variance=variance)
    with pytest.raises(ValueError, match="three"):
        deflated_sharpe(series[:2], 10, trial_sr_variance=variance)
    with pytest.raises(ValueError, match="negative"):
        deflated_sharpe(series, 10, trial_sr_variance=Decimal("-0.01"))


def test_money_stays_integer_micros_until_the_export_boundary() -> None:
    assert fees_total_usd((1_000_000, 500_000)) == 1_500_000
    assert slippage_total_usd((250_000,)) == 250_000
    assert llm_cost_total_usd((2_500_000,)) == 2_500_000
    assert type(fees_total_usd((1,))) is int
    # 2_500_000 micros = 2.5 USD
    assert money_usd(2_500_000) == 2.5
    with pytest.raises(ValueError, match="integer"):
        fees_total_usd((1.5,))  # type: ignore[arg-type]


def test_ratios_and_failure_paths() -> None:
    assert excess_return(Decimal("0.3"), Decimal("0.1")) == Decimal("0.2")
    assert trades(4) == 4
    assert hit_rate(1, 4) == Decimal("0.25")
    assert turnover((100, -50), 1_000) == Decimal("0.15")
    assert fill_price_diff(110, 100) == Decimal("0.1")
    assert trade_match_rate(3, 4) == Decimal("0.75")
    with pytest.raises(ValueError, match="non-empty"):
        sharpe(())
    with pytest.raises(ValueError, match="non-finite"):
        sharpe((Decimal("NaN"), Decimal("0.01")))
    with pytest.raises(ValueError, match="not floats"):
        sharpe((0.01, 0.02))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="negative"):
        max_drawdown((100, -1))
    with pytest.raises(ValueError, match="positive"):
        net_return(0, 10)
    with pytest.raises(ValueError, match="positive"):
        fill_price_diff(1, 0)
