FROM node:24-alpine AS frontend
WORKDIR /web
COPY web/package*.json ./
RUN npm ci
COPY web/index.html web/vite.config.js ./
COPY web/src/ src/
RUN npm run build

FROM python:3.13.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    OPS_DB_PATH=/data/ops.sqlite3

WORKDIR /app

ARG INSTALL_HYBRID=false
COPY requirements.txt requirements-workflows.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_HYBRID" = "true" ]; then \
        python -m pip install --no-cache-dir onnxruntime==1.24.4 tokenizers==0.22.2 huggingface_hub==1.7.2; \
       fi \
    && mkdir /data \
    && chown 10001:10001 /data

COPY arbiter/ arbiter/
COPY bench/__init__.py bench/scripted_model.py bench/
COPY ops/ ops/
COPY workflows/ workflows/
COPY rag/ rag/
COPY corpus/ops_runbook/ corpus/ops_runbook/
COPY corpus/ops_rag_holdout.json corpus/
COPY --from=frontend /web/dist web/dist/

USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "ops.service:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
