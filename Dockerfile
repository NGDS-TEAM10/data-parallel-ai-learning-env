ARG GPU_BASE=pytorch/pytorch:2.8.0-cuda12.8-cudnn9-runtime

FROM --platform=$BUILDPLATFORM python:3.11-slim AS source
COPY src /app/src
RUN set -eu; \
    for directory in worker/tasks calculator/baselines; do \
      mkdir -p "/app/default-implementations/$directory"; \
      for file in "/app/src/$directory/"*.py; do \
        case "${file##*/}" in \
          __init__.py|training_task.py) ;; \
          *) mv "$file" "/app/default-implementations/$directory/" ;; \
        esac; \
      done; \
    done

FROM python:3.11-slim AS control
WORKDIR /app
COPY --from=source /app/src /app/src
COPY --from=source /app/default-implementations /app/default-implementations
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ENV NGDS_DEFAULT_IMPLEMENTATIONS_DIR=/app/default-implementations

FROM control AS worker-cpu
RUN pip install --no-cache-dir torch==2.8.0 torchvision==0.23.0 --index-url https://download.pytorch.org/whl/cpu

FROM ${GPU_BASE} AS worker-gpu
WORKDIR /app
COPY --from=source /app/src /app/src
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
