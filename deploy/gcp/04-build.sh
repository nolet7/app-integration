#!/usr/bin/env bash
# Build the container with Cloud Build and push it to Artifact Registry.
source "$(dirname "$0")/_common.sh"
TAG="${1:-$(git -C "$ROOT" rev-parse --short HEAD)}"
step "Building ${IMAGE_BASE}:${TAG}"
gcloud builds submit "$ROOT" --tag "${IMAGE_BASE}:${TAG}" --region="$REGION"
echo "$TAG" > "$HERE/.last_tag"
echo "Image: ${IMAGE_BASE}:${TAG}"
