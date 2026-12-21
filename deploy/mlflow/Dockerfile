# Official MLflow server image plus the Postgres driver (not bundled upstream).
# The driver is installed from a hashed requirements file: pip refuses any
# artifact whose sha256 is not listed there.
FROM ghcr.io/mlflow/mlflow:v3.18.1@sha256:1e80413dc811c16a74a67d32092e144cd45b76bfb4fbabee23ea0d454b180607
COPY requirements.txt /tmp/mlflow-requirements.txt
COPY entrypoint.py /usr/local/bin/mlflow_entrypoint.py
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/mlflow-requirements.txt \
    && rm /tmp/mlflow-requirements.txt \
    && useradd --system --uid 10002 --no-create-home --shell /usr/sbin/nologin mlflow \
    && mkdir -p /mlflow/artifacts \
    && chown -R 10002:10002 /mlflow \
    && chmod 755 /usr/local/bin/mlflow_entrypoint.py
# Start as root so the entrypoint can read a host 0600 Compose secret, then drop
# to uid 10002 before the tracking server starts.
ENTRYPOINT ["python", "/usr/local/bin/mlflow_entrypoint.py"]
