SHELL := /bin/bash
export PATH := $(HOME)/.local/bin:$(PATH)
UV ?= uv
# The AIE notebook filesystem has no flock support; keep tool caches on local disk.
export UV_CACHE_DIR ?= /tmp/uv-cache-$(USER)
export UV_LINK_MODE ?= copy
export MYPY_CACHE_DIR ?= /tmp/mypy-cache-$(USER)
# The venv also cannot live on /mnt/user (no flock); override with UV_PROJECT_ENVIRONMENT if needed.
export UV_PROJECT_ENVIRONMENT ?= /tmp/aie-keywatch-venv-$(USER)
IMAGE   ?= docker.io/nchanduka/aie-keywatch
VERSION ?= $(shell grep -m1 '^version' pyproject.toml | cut -d'"' -f2)

.PHONY: install lint format test helm-lint build push

install:
	$(UV) sync

lint: install
	$(UV) run ruff check src tests
	$(UV) run ruff format --check src tests
	$(UV) run mypy

format: install
	$(UV) run ruff format src tests
	$(UV) run ruff check --fix src tests

test: install
	$(UV) run pytest -q

helm-lint:
	helm lint --strict deploy/helm/aie-keywatch --set config.DOMAIN=aie.example.com --set config.AIE_USER=admin --set ezua.virtualService.endpoint=aie-keywatch.aie.example.com
	helm template t deploy/helm/aie-keywatch --set config.DOMAIN=aie.example.com --set config.AIE_USER=admin --set ezua.virtualService.endpoint=aie-keywatch.aie.example.com >/dev/null

# Behind a TLS-inspecting proxy (build fails with "UnknownIssuer"):
#   make push BUILD_CA_BUNDLE=/path/to/corporate-ca.pem   (preferred; used during the build only)
#   make push BUILD_INSECURE=1                            (last resort; package hashes are still verified)
BUILD_CA_BUNDLE ?=
BUILD_INSECURE ?=
comma := ,
BUILD_TLS_ARGS = $(if $(BUILD_CA_BUNDLE),--secret id=build_ca$(comma)src=$(BUILD_CA_BUNDLE)) $(if $(filter 1,$(BUILD_INSECURE)),--build-arg INSECURE_BUILD=1)

build:  ## needs Docker (not available in the AIE notebook)
	docker buildx build --platform linux/amd64 --build-arg VERSION=$(VERSION) $(BUILD_TLS_ARGS) \
	  -t $(IMAGE):$(VERSION) --load .

push: build  ## docker login first
	docker push $(IMAGE):$(VERSION)
