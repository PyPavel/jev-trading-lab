"""Evaluation MLflow parameter and metric whitelisting helpers (P3-4: T14).

Thin bridge re-exporting :mod:`jev_trading_lab.mlflow_params` and providing
strictly typed builders that attach
:class:`~jev_trading_lab.eval.cutoff.CutoffGuardResult` and
:class:`~jev_trading_lab.eval.stability.StabilityReport` metadata to
whitelisted :class:`~jev_trading_lab.mlflow_params.MlflowParams` and metrics.
"""

from __future__ import annotations

from jev_trading_lab.eval.cutoff import CutoffGuardResult
from jev_trading_lab.eval.stability import StabilityReport
from jev_trading_lab.mlflow_params import (
    ALL_MLFLOW_PARAM_KEYS,
    CUTOFF_PARAM_KEYS,
    EVAL_MLFLOW_METRIC_KEYS,
    MLFLOW_METRIC_KEYS,
    MLFLOW_PARAM_KEYS,
    OPTIONAL_EVAL_PARAM_KEYS,
    PROVENANCE_KEYS,
    STABILITY_PARAM_KEYS,
    MlflowParams,
    reject_extra_or_secret_params,
    validate_logged_metrics,
    validate_logged_params,
    validate_mlflow_param_mapping,
)


def build_eval_mlflow_params(
    base: MlflowParams,
    *,
    cutoff_result: CutoffGuardResult | None = None,
    stability_report: StabilityReport | None = None,
    is_llm: bool | None = None,
) -> MlflowParams:
    """Attach cutoff and stability metadata onto a validated :class:`MlflowParams`."""
    if not isinstance(base, MlflowParams):
        raise TypeError("base must be an MlflowParams instance")
    if cutoff_result is not None and not isinstance(cutoff_result, CutoffGuardResult):
        raise TypeError("cutoff_result must be a CutoffGuardResult or None")
    if stability_report is not None and not isinstance(
        stability_report, StabilityReport
    ):
        raise TypeError("stability_report must be a StabilityReport or None")
    if is_llm is not None and type(is_llm) is not bool:
        raise TypeError("is_llm must be a bool or None")

    if cutoff_result is not None and cutoff_result.is_llm and is_llm is False:
        raise ValueError("is_llm=False cannot override cutoff_result.is_llm=True")
    if base.is_llm and is_llm is False:
        raise ValueError("is_llm=False cannot override base.is_llm=True")

    resolved_is_llm = (
        (cutoff_result.is_llm if cutoff_result is not None else False)
        or base.is_llm
        or bool(is_llm)
    )
    model_cutoff_date = (
        cutoff_result.model_cutoff_date
        if cutoff_result is not None and cutoff_result.model_cutoff_date is not None
        else base.model_cutoff_date
    )
    post_cutoff_months = (
        cutoff_result.post_cutoff_months
        if cutoff_result is not None
        else base.post_cutoff_months
    )
    post_cutoff_trades = (
        cutoff_result.post_cutoff_trades
        if cutoff_result is not None
        else base.post_cutoff_trades
    )
    llm_signal_agreement = (
        stability_report.agreement
        if stability_report is not None
        else base.llm_signal_agreement
    )
    stability_reruns = (
        stability_report.reruns
        if stability_report is not None
        else base.stability_reruns
    )
    stability_decisions = (
        stability_report.decisions_evaluated
        if stability_report is not None
        else base.stability_decisions
    )

    return MlflowParams(
        strategy_id=base.strategy_id,
        strategy_version=base.strategy_version,
        git_commit=base.git_commit,
        data_snapshot_hash=base.data_snapshot_hash,
        model_name=base.model_name,
        model_version=base.model_version,
        prompt_hash=base.prompt_hash,
        cost_model_version=base.cost_model_version,
        thresholds_version=base.thresholds_version,
        window_start=base.window_start,
        window_end=base.window_end,
        seed=base.seed,
        model_cutoff_date=model_cutoff_date,
        post_cutoff_months=post_cutoff_months,
        post_cutoff_trades=post_cutoff_trades,
        llm_signal_agreement=llm_signal_agreement,
        stability_reruns=stability_reruns,
        stability_decisions=stability_decisions,
        is_llm=resolved_is_llm,
    )


def build_eval_mlflow_metrics(
    *,
    cutoff_result: CutoffGuardResult | None = None,
    stability_report: StabilityReport | None = None,
) -> dict[str, float]:
    """Build and validate whitelisted cutoff/stability metrics for MLflow logging."""
    if cutoff_result is not None and not isinstance(cutoff_result, CutoffGuardResult):
        raise TypeError("cutoff_result must be a CutoffGuardResult or None")
    if stability_report is not None and not isinstance(
        stability_report, StabilityReport
    ):
        raise TypeError("stability_report must be a StabilityReport or None")

    raw: dict[str, object] = {}
    if cutoff_result is not None:
        raw["post_cutoff_months"] = cutoff_result.post_cutoff_months
        raw["post_cutoff_trades"] = cutoff_result.post_cutoff_trades
    if stability_report is not None:
        raw["llm_signal_agreement"] = stability_report.agreement
        raw["stability_reruns"] = stability_report.reruns
        raw["stability_decisions"] = stability_report.decisions_evaluated
    return validate_logged_metrics(raw)


__all__ = [
    "ALL_MLFLOW_PARAM_KEYS",
    "CUTOFF_PARAM_KEYS",
    "EVAL_MLFLOW_METRIC_KEYS",
    "MLFLOW_METRIC_KEYS",
    "MLFLOW_PARAM_KEYS",
    "MlflowParams",
    "OPTIONAL_EVAL_PARAM_KEYS",
    "PROVENANCE_KEYS",
    "STABILITY_PARAM_KEYS",
    "build_eval_mlflow_metrics",
    "build_eval_mlflow_params",
    "reject_extra_or_secret_params",
    "validate_logged_metrics",
    "validate_logged_params",
    "validate_mlflow_param_mapping",
]
