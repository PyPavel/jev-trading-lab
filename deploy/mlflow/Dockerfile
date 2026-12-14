# Official MLflow server image plus the Postgres driver (not bundled upstream).
FROM ghcr.io/mlflow/mlflow:v3.18.1@sha256:1e80413dc811c16a74a67d32092e144cd45b76bfb4fbabee23ea0d454b180607
RUN pip install --no-cache-dir psycopg2-binary==2.9.13 \
    && useradd --system --uid 10002 --no-create-home --shell /usr/sbin/nologin mlflow \
    && mkdir -p /mlflow/artifacts \
    && chown -R 10002:10002 /mlflow
USER 10002:10002
