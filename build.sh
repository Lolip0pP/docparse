#!/usr/bin/env bash
set -euo pipefail

REGISTRY="ai-nestle.cr.cloud.ru"
IMAGE_NAME="docparse"
TAG="${1:-latest}"
IMAGE="${REGISTRY}/${IMAGE_NAME}:${TAG}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "=== Build: ${IMAGE} ==="
docker build -t "${IMAGE}" .

echo "=== Push: ${IMAGE} ==="
docker push "${IMAGE}"

echo ""
echo "=== Done ==="
echo "На том сервере:"
echo "  mkdir -p /data/projects/docparse && cd /data/projects/docparse"
echo "  # скопировать docker-compose.yml + .env из этого каталога"
echo "  docker pull ${IMAGE}"
echo "  sudo mkdir -p /var/log/nemotron-parse && sudo chown \$USER /var/log/nemotron-parse"
echo "  docker compose up -d"
echo "  PORT=\$(grep -E '^PORT=' .env | cut -d= -f2 | tr -d '[:space:]' || true); PORT=\${PORT:-8100}"
echo "  curl -s http://127.0.0.1:\$PORT/health"
