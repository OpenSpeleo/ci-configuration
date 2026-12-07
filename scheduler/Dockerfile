FROM ghcr.io/astral-sh/uv:0.13.10 AS uv
FROM python:3.13-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_NO_PROGRESS=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app/scheduler
COPY scheduler/pyproject.toml scheduler/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY scheduler/*.py ./
COPY scheduler/web/ web/
COPY scheduler/tests/ tests/
COPY worker-binaries/ /app/worker-binaries/
COPY src-runner/kit/ /app/src-runner/kit/
RUN uv run --locked --no-sync python -m unittest discover -s tests \
    && useradd --system --uid 10001 --create-home runner \
    && install -d -o runner /var/lib/ospl \
    && chmod +x /app/scheduler/main.py \
    && ln -s /app/scheduler/main.py /scheduler
ARG WORKER_COMMIT
RUN printf '%s\n' "$WORKER_COMMIT" > /app/src-runner/kit/worker-commit
USER 10001
ENTRYPOINT ["uv", "run", "--locked", "--no-sync", "python", "main.py"]
