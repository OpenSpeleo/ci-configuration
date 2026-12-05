FROM ghcr.io/astral-sh/uv:0.13.10 AS uv
FROM python:3.13-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_NO_PROGRESS=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY *.py ./
COPY web/ web/
COPY tests/ tests/
RUN uv run --locked --no-sync python -m unittest discover -s tests \
    && useradd --system --uid 10001 --create-home runner \
    && install -d -o runner /var/lib/ospl \
    && chmod +x /app/main.py \
    && ln -s /app/main.py /scheduler
USER 10001
ENTRYPOINT ["uv", "run", "--locked", "--no-sync", "python", "main.py"]
