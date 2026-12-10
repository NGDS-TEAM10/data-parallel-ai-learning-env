ARG GPU_BASE=pytorch/pytorch:2.8.0-cuda12.8-cudnn9-runtime

FROM python:3.11-slim AS control
WORKDIR /app
COPY src /app/src
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

FROM control AS worker-cpu
RUN pip install --no-cache-dir torch==2.8.0 torchvision==0.23.0 --index-url https://download.pytorch.org/whl/cpu

FROM ${GPU_BASE} AS worker-gpu
WORKDIR /app
COPY src /app/src
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
