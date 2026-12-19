FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.2 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    AGENTOPS_DATA_DIR=/data \
    AGENTOPS_POLICY_PATH=/app/config/policy.yaml \
    PATH="/app/.venv/bin:$PATH"

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY config ./config
COPY evals ./evals
RUN uv sync --frozen --no-dev --extra otlp

RUN useradd --create-home --uid 10001 agentops && mkdir -p /data && chown agentops /data
USER agentops
VOLUME ["/data"]
EXPOSE 8000

# Use AGENTOPS_PROVIDER=ollama and AGENTOPS_OLLAMA_BASE_URL=http://host.docker.internal:11434
# to talk to an Ollama server running on the host.
CMD ["agentops", "serve", "--host", "0.0.0.0", "--port", "8000"]
