# syntax=docker/dockerfile:1
# aie-keywatch image. Build on a machine with Docker (not the AIE notebook):
#   docker buildx build --platform linux/amd64 --build-arg VERSION=0.2.0 \
#     -t docker.io/nchanduka/aie-keywatch:0.2.0 --load .
# Contains no kubeconfig and no secret: only the files COPY'd below (see also .dockerignore).

# ---------------------------------------------------------------- build: venv from the frozen lock
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv
FROM python:3.11-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
# Package downloads and TLS (the build must not depend on one network):
#   * default: normal TLS verification;
#   * behind a TLS-inspecting proxy: pass its CA as a BuildKit secret (--secret id=build_ca,src=ca.pem).
#     It lives only during this RUN; this stage is discarded, so no certificate reaches the image;
#   * last resort: --build-arg INSECURE_BUILD=1 skips TLS verification for the package index only.
#     uv.lock holds a SHA-256 per file and uv verifies it, so a tampered download is still rejected.
ARG INSECURE_BUILD=0
RUN --mount=type=secret,id=build_ca,required=false \
    set -eu; opts=""; \
    if [ -s /run/secrets/build_ca ]; then \
      { cat /etc/ssl/certs/ca-certificates.crt 2>/dev/null || true; cat /run/secrets/build_ca; } > /tmp/build-ca.pem; \
      export SSL_CERT_FILE=/tmp/build-ca.pem; \
    fi; \
    if [ "$INSECURE_BUILD" = "1" ]; then opts="--allow-insecure-host pypi.org --allow-insecure-host files.pythonhosted.org"; fi; \
    uv sync --frozen --no-dev --no-install-project $opts; \
    rm -f /tmp/build-ca.pem
COPY src ./src
RUN --mount=type=secret,id=build_ca,required=false \
    set -eu; opts=""; \
    if [ -s /run/secrets/build_ca ]; then \
      { cat /etc/ssl/certs/ca-certificates.crt 2>/dev/null || true; cat /run/secrets/build_ca; } > /tmp/build-ca.pem; \
      export SSL_CERT_FILE=/tmp/build-ca.pem; \
    fi; \
    if [ "$INSECURE_BUILD" = "1" ]; then opts="--allow-insecure-host pypi.org --allow-insecure-host files.pythonhosted.org"; fi; \
    uv sync --frozen --no-dev --no-editable $opts; \
    rm -f /tmp/build-ca.pem

# ---------------------------------------------------------------- runtime
FROM python:3.11-slim-bookworm
ARG VERSION=0.2.0
LABEL org.opencontainers.image.title="aie-keywatch" \
      org.opencontainers.image.description="Emails project owners before HPE AIE model-endpoint API keys expire" \
      org.opencontainers.image.version="${VERSION}"
RUN groupadd -g 10001 app && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 HOME=/tmp
USER 10001:10001
WORKDIR /
ENTRYPOINT ["aie-keywatch"]
CMD ["check"]
