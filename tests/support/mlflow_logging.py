"""MLflow file-store logging for the exporter parity test.

This is not part of the runtime exporter. It is the only place that imports
``mlflow`` or opts the process into the file store.
"""

from __future__ import annotations

import os

from jev_trading_lab.metrics import money_usd
from jev_trading_lab.mlflow_params import MlflowParams

MLFLOW_LLM_COST_NAME = "llm_cost_total_usd"


def log_shared_metrics(
    params: MlflowParams,
    *,
    llm_cost_micros: int,
    tracking_uri: str,
) -> str:
    """Log the shared money metric. ``tracking_uri`` is a local file store."""
    if not tracking_uri.startswith("file:"):
        raise ValueError("tracking URI must be a local file store")
    usd = money_usd(llm_cost_micros)
    os.environ["MLFLOW_ALLOW_FILE_STORE"] = "true"
    os.environ["MLFLOW_DISABLE_AGENT_HINT"] = "1"
    import mlflow

    mlflow.set_tracking_uri(tracking_uri)
    experiment = mlflow.set_experiment("jev-trading-lab")
    with mlflow.start_run(experiment_id=experiment.experiment_id) as active:
        mlflow.log_params(params.to_mlflow_params())
        mlflow.log_metric(MLFLOW_LLM_COST_NAME, usd)
        run_id = active.info.run_id
    if type(run_id) is not str or run_id == "":
        raise ValueError("mlflow did not assign a run id")
    return run_id
