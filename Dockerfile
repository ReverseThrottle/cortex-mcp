FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534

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
