FROM python:3.12-slim
LABEL aiops.role="control-plane"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/aiops:/opt/aiops/backend

WORKDIR /opt/aiops
COPY backend /opt/aiops/backend
COPY shared /opt/aiops/shared
COPY collector /opt/aiops/collector
# Image build must contain the pre-prepared offline assets; never fetch wheels in a user download request.
RUN python -c "import sys; sys.path.insert(0, '/opt/aiops/shared'); from collector_offline import verify_offline_assets; verify_offline_assets('/opt/aiops')"
RUN pip install --no-cache-dir /opt/aiops/backend

WORKDIR /opt/aiops/backend
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
