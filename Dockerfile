FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    RFLOW_HOME=/app

# System deps (curl needed for the Claude CLI installer)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates libatomic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python deps first (cached layer — rebuilds only when requirements change),
# then Chromium + its system libraries in the same layer cleanup pass.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache

# Match the checkout owner on Linux; remain non-root.
ARG RFLOW_UID=1000
ARG RFLOW_GID=1000
RUN test "$RFLOW_UID" -gt 0 && test "$RFLOW_GID" -gt 0 \
    && groupadd --gid "$RFLOW_GID" rflow \
    && useradd --create-home --uid "$RFLOW_UID" --gid "$RFLOW_GID" rflow \
    && mkdir -p /app/data /home/rflow/.claude \
    && chown -R rflow:rflow /app /ms-playwright /home/rflow/.claude

# Copy project (config/prompts are typically bind-mounted over these at runtime)
COPY --chown=rflow:rflow rflow/ rflow/
COPY --chown=rflow:rflow prompts/ prompts/
COPY --chown=rflow:rflow skills/ skills/
COPY deploy/rflow/entrypoint.py /usr/local/bin/rflow-entrypoint.py
RUN chmod 0555 /usr/local/bin/rflow-entrypoint.py

USER rflow
ENV PATH="/home/rflow/.local/bin:${PATH}"

# Claude Code CLI, installed as the runtime user so ~/.local/bin is correct.
# Download separately so fetch failures cannot be hidden by a shell pipeline.
# Fail the build if installation or rFlow's CLI isolation check fails.
RUN installer="$(mktemp)" \
    && curl -fsSL https://claude.ai/install.sh -o "$installer" \
    && bash "$installer" \
    && rm "$installer" \
    && python -c "from rflow.claude_runtime import check_cli; print(check_cli())"

ENV PYTHONPATH=/app

# The production Compose file overrides this with the dashboard's readiness
# endpoint, which also checks the database and lifespan-managed workers.
HEALTHCHECK --interval=1m --timeout=10s --start-period=1m --retries=3 \
  CMD python -c "import socket; socket.create_connection(('127.0.0.1', 5555), timeout=5).close()"

# WebUI first: `docker run` serves the dashboard; it starts/stops the
# heartbeat loop itself. Any arguments replace the default command.
ENTRYPOINT ["python", "/usr/local/bin/rflow-entrypoint.py"]
CMD ["python", "-m", "rflow.cli", "dashboard"]
