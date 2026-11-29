# syntax=docker/dockerfile:1
#
# The health_pipeline job: loads exports into DuckDB, then publishes the
# dashboard's daily view and the weekly insights (python -m health_pipeline.run).
# Used by compose.yaml; on its own:
#
#   docker build -t health-pipeline .
#   docker run --rm -v health-data:/data health-pipeline
#
# Contains only the health_pipeline package and the synthetic sample; the WHOOP
# exporter and Cloud Function (and their Google dependencies) are not in it.

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, so code changes don't invalidate the pip layer.
COPY requirements-pipeline.txt ./
RUN pip install --no-compile -r requirements-pipeline.txt

COPY health_pipeline/ health_pipeline/
COPY sample_data/ sample_data/

# Run as an unprivileged user. /data is created here and owned by that user, so
# a fresh named volume mounted on it inherits the ownership.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin pipeline \
    && mkdir /data \
    && chown pipeline:pipeline /data
USER pipeline

ENTRYPOINT ["python", "-m", "health_pipeline.run"]
CMD ["--data-dir", "/data"]
