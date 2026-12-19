FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /uvx /bin/

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    TOSS_WEEKLY_WEIGHTS_FILE=/var/lib/stock-rebalancer/weekly_weights.json

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY simple-CRRA-rebalancer/pyproject.toml simple-CRRA-rebalancer/README.md ./simple-CRRA-rebalancer/
COPY simple-CRRA-rebalancer/src/ ./simple-CRRA-rebalancer/src/
RUN uv sync --locked --no-dev --no-install-project

COPY main.py config.py toss_client.py weight_store.py ./

RUN groupadd --system app && useradd --system --gid app --home-dir /app app \
    && mkdir -p /var/lib/stock-rebalancer \
    && chown -R app:app /app /var/lib/stock-rebalancer

VOLUME ["/var/lib/stock-rebalancer"]
USER app

CMD ["/app/.venv/bin/python", "/app/main.py"]
