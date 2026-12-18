FROM ghcr.io/astral-sh/uv:0.12.9 AS uv
FROM python:3.12-slim

WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY lostfound/ ./lostfound/
COPY community.example.yaml ./
COPY webapp/ ./webapp/
COPY locales/ ./locales/
RUN uv sync --locked --no-dev && \
    useradd --uid 10001 --user-group --no-create-home lostfound && \
    install -d -o lostfound -g lostfound /app/photos

USER lostfound
EXPOSE 8000
CMD ["lostfound", "serve"]
