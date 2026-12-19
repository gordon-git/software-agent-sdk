#!/usr/bin/env bash
# Validate and push the agent-server sbx kit to Docker Hub.
#
# Requires the sbx CLI and a Docker Hub login with push rights.
#   DOCKERHUB_NAMESPACE=<ns> TAG=latest ./push.sh
set -euo pipefail

namespace="${DOCKERHUB_NAMESPACE:-${DOCKER_NAMESPACE:-}}"
tag="${TAG:-latest}"
kit_dir="$(cd "$(dirname "$0")" && pwd)"
repo_root="$(cd "$kit_dir/../../../.." && pwd)"

if [ -z "$namespace" ]; then
  echo "Set DOCKERHUB_NAMESPACE to your Docker Hub namespace" >&2
  exit 1
fi
image="docker.io/$namespace/sbx-openhands-agent-server"

# Stages the kit (spec.yaml + README + LICENSE), validates it, pushes one tag.
stage="$(mktemp -d /tmp/sbx-kit-push.XXXXXX)"
mkdir -p "$stage/openhands"
cp "$kit_dir/spec.yaml" "$stage/openhands/spec.yaml"
cp "$kit_dir/README.md" "$stage/openhands/README.md"
cp "$repo_root/LICENSE" "$stage/openhands/LICENSE"
sbx kit validate "$stage/openhands"
sbx kit push "$stage/openhands" "$image:$tag"
rm -rf "$stage"
echo "Pushed $image:$tag"
echo "Then: export OH_CONVERSATION_RUNTIME=sbx OH_SBX_KIT_REF=$image:$tag"