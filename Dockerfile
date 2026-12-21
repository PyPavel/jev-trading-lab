# syntax=docker/dockerfile:1
# Trader image. No secrets are baked in: the process reads the trader_app
# password from a Compose secret at runtime (see compose.yaml / docs/compose.md).
FROM python:3.12.14-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f AS build
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN pip install --no-cache-dir uv==0.11.7
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv export --frozen --no-dev --no-emit-project --format requirements-txt --output-file /tmp/requirements.txt \
    && uv venv /opt/venv \
    && uv pip install --python /opt/venv/bin/python --require-hashes -r /tmp/requirements.txt \
    && uv pip install --python /opt/venv/bin/python --no-deps .

FROM python:3.12.14-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f
ARG TRADER_IMAGE_TAG
LABEL org.opencontainers.image.title="jev-trading-lab-trader" \
      org.opencontainers.image.revision="${TRADER_IMAGE_TAG}"
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=build /opt/venv /opt/venv
COPY docker/trader_entrypoint.py /usr/local/bin/trader_entrypoint.py
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin trader \
    && chmod 755 /usr/local/bin/trader_entrypoint.py
# Start as root so the entrypoint can read a host 0600 Compose secret, then drop
# to uid 10001 before the exporter starts.
EXPOSE 9108
ENTRYPOINT ["python", "-B", "/usr/local/bin/trader_entrypoint.py"]
CMD ["python", "-m", "jev_trading_lab.exporter"]
