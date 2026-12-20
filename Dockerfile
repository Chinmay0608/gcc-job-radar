# Hardened, non-root stateless discovery worker image for HireLens Apply.
# Installs runtime dependencies from pyproject.toml without Playwright browser binaries
# and intentionally excludes local PII directories (data/, builder/, tailored/, .env).

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
    HOME=/tmp

WORKDIR /app

RUN groupadd --system --gid 10001 worker \
    && useradd --system --uid 10001 --gid worker --home-dir /tmp --shell /sbin/nologin worker

COPY pyproject.toml README.md ./
COPY gcc_job_radar/ ./gcc_job_radar/

RUN pip install --no-cache-dir . \
    && chown -R worker:worker /app

USER worker

ENTRYPOINT ["gcc-job-radar"]
CMD ["export-hirelens", "--ingest-url", "http://hirelens-backend:8080/api/internal/v1/apply/discovery/batches", "--concurrency", "15"]
