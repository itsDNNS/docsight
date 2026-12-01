#!/usr/bin/env bash
# Start a DOCSight image in demo mode and wait until its own health check passes.
set -euo pipefail
image=$1
name="docsight-start-test-$$"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$name" -e DEMO_MODE=true "$image" >/dev/null
for _ in $(seq 1 45); do
  if docker exec "$name" python -m app.healthcheck >/dev/null 2>&1; then
    echo "$image passes its health check"
    exit 0
  fi
  if [ "$(docker inspect -f '{{.State.Running}}' "$name")" != "true" ]; then
    break
  fi
  sleep 2
done
echo "$image did not become healthy:" >&2
docker logs "$name" >&2
exit 1
