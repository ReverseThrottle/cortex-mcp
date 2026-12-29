FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV POETRY_VERSION=2.2.0
# The process default is 127.0.0.1. A published container port needs every
# interface; set MCP_ALLOWED_HOSTS explicitly for non-loopback proxy hostnames.
ENV MCP_HOST=0.0.0.0
ENV MCP_PORT=8080

WORKDIR /app

RUN pip install --upgrade pip \
 && pip install poetry==$POETRY_VERSION --no-cache-dir \
 && poetry config virtualenvs.create false

COPY pyproject.toml poetry.lock README.md ./

# Install dependencies only (no root package yet) for better layer caching
RUN poetry install --only=main --no-root

COPY src ./src

# Install the root package now that src/ exists
RUN poetry install --only=main --no-interaction

RUN groupadd -r mcpuser && useradd -r -g mcpuser mcpuser

RUN chown -R mcpuser:mcpuser /app

USER mcpuser

CMD ["python", "src/main.py"]
