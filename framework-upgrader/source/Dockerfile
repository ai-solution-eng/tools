# ---- 1. build the React UI (HPE Design System / Grommet) ----
FROM node:22-alpine AS ui
WORKDIR /ui
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---- 2. helm binary (used only for `helm template`, never to install) ----
FROM alpine:3.20 AS helm
ARG HELM_VERSION=v3.16.3
ARG TARGETARCH=amd64
RUN wget -qO- https://get.helm.sh/helm-${HELM_VERSION}-linux-${TARGETARCH}.tar.gz | tar -xz -C /tmp \
    && mv /tmp/linux-${TARGETARCH}/helm /helm

# ---- 3. runtime: FastAPI serves the API and the built UI on :8501 ----
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY --from=helm /helm /usr/local/bin/helm
COPY server.py merge.py backend.py render.py manifests.py insights.py ops.py playbooks.yaml ./
COPY --from=ui /ui/dist ./static
RUN useradd -u 1000 -m app && mkdir -p /data && chown 1000 /data
USER 1000
EXPOSE 8501
# same port and health path (/_stcore/health) as 0.1.0, so the existing chart works unchanged
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8501", "--proxy-headers", "--forwarded-allow-ips", "*"]
