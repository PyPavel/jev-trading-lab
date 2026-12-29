from __future__ import annotations

import pytest

from jev_trading_lab.risk.config_env import read_max_quote_age_s
from jev_trading_lab.risk.layer import DeterministicRiskLayer, RiskConfig


def test_unset_max_quote_age_defaults_to_60() -> None:
    assert read_max_quote_age_s({}) == 60
    layer = DeterministicRiskLayer()
    assert layer.config.max_quote_age_s == 60


@pytest.mark.parametrize(("raw", "expected"), (("60", 60), ("30", 30)))
def test_positive_int_max_quote_age_is_accepted(raw: str, expected: int) -> None:
    assert read_max_quote_age_s({"JEV_MAX_QUOTE_AGE_S": raw}) == expected


@pytest.mark.parametrize(
    "raw",
    ("", "abc", "-1", "0", "60.0", "60.5", " 60", "+60", "00", "٦٠", "²"),
)
def test_invalid_max_quote_age_raises_without_echoing_value(raw: str) -> None:
    with pytest.raises(ValueError, match="JEV_MAX_QUOTE_AGE_S") as caught:
        read_max_quote_age_s({"JEV_MAX_QUOTE_AGE_S": raw})
    if raw:
        assert raw not in str(caught.value)


def test_explicit_risk_config_keeps_provided_quote_age() -> None:
    layer = DeterministicRiskLayer(RiskConfig(max_quote_age_s=15))
    assert layer.config.max_quote_age_s == 15
