# syntax=docker/dockerfile:1
# Trader image. No secrets are baked in: configuration is injected at runtime
# through environment variables (see compose.yaml / .env.example).
FROM python:3.12.14-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f AS build
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN pip install --no-cache-dir uv==0.11.7
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12.14-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=build /opt/venv /opt/venv
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin trader \
    && mkdir -p /srv/placeholder \
    && : > /srv/placeholder/metrics
USER 10001:10001
EXPOSE 9108
# PLACEHOLDER smoke entrypoint, not product code: proves the package installs
# and runs (jev-lab --help), then serves an EMPTY /metrics on 9108 so the
# Prometheus scrape target and the healthcheck are exercised. Replace CMD when
# the real trader service / Prometheus exporter lands.
CMD ["sh", "-c", "jev-lab --help >/dev/null && exec python -m http.server 9108 --bind 0.0.0.0 --directory /srv/placeholder"]
