#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd -- "$SCRIPT_DIR/.." && pwd)
RESULT_DIR="$REPO_DIR/bulk-test-results"
mkdir -p "$RESULT_DIR"

cd "$REPO_DIR"

# Run inside the plugin image so DATABASE_URL can use Docker service names such as postgres/sub2api.
# Results are bind-mounted back to ./bulk-test-results on the host.
docker compose run --rm --build \
  -v "$RESULT_DIR:/app/bulk-test-results" \
  oauth-sleeper-plugin \
  python -m app.tools.bulk_test_rate_limited_accounts "$@"
