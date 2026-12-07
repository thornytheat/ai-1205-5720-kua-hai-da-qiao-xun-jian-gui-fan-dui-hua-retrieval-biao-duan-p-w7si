FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BRIDGE_RAG_DATA_DIR=/app/sample_data \
    BRIDGE_RAG_DB_PATH=/tmp/bridge_inspect_rag.sqlite3 \
    BRIDGE_RAG_CONFIG=/app/configs/bridge_rag_policy.json

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests
COPY docs ./docs

EXPOSE 8000

CMD ["python3", "-m", "bridge_inspect_rag.server", "--host", "0.0.0.0", "--port", "8000"]
