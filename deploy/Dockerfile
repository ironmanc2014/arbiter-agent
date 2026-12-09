FROM python:3.13.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    OPS_DB_PATH=/data/ops.sqlite3

WORKDIR /app

RUN python -m pip install --no-cache-dir \
        fastapi==0.135.1 pydantic==2.12.5 uvicorn==0.42.0 openai==2.29.0 \
    && mkdir /data \
    && chown 10001:10001 /data

COPY arbiter/ arbiter/
COPY bench/__init__.py bench/scripted_model.py bench/
COPY ops/ ops/
COPY rag/ rag/
COPY corpus/ops_runbook/ corpus/ops_runbook/

USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "ops.service:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
