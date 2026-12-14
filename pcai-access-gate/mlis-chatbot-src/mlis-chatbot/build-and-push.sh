#!/usr/bin/env bash
# Build the image (amd64 for PCAI nodes), push it to Docker Hub, and package the Helm chart.
# Usage: ./build-and-push.sh [tag]      (default tag 0.2.0)
set -euo pipefail

IMAGE="axc11/mlis-chatbot"
TAG="${1:-0.2.0}"
cd "$(dirname "$0")"

docker login -u axc11
docker buildx build --platform linux/amd64 -t "${IMAGE}:${TAG}" -t "${IMAGE}:latest" --push .

helm lint helm/mlis-chatbot
helm package helm/mlis-chatbot -d dist/
echo "Pushed ${IMAGE}:${TAG} — chart package in dist/ (upload this .tgz in PCAI > Import Framework)"
