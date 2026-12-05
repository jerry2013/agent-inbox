#!/usr/bin/env bash
# Build and start agent-inbox in Docker. Re-run to upgrade; messages are kept in a Docker volume.
set -euo pipefail
cd "$(dirname "$0")"

docker compose up -d --build

echo "Waiting for the server..."
for _ in $(seq 1 20); do
  code="$(curl -s -o /dev/null -m 2 -w '%{http_code}' http://localhost:8765/mcp || true)"
  [[ "$code" != "000" && -n "$code" ]] && break
  sleep 1
done
[[ "$code" != "000" && -n "$code" ]] || { echo "Not reachable on localhost:8765. Check: docker logs agent-inbox"; exit 1; }

cat <<'EOF'

agent-inbox is running on port 8765.

Add this to .mcp.json at the root of each repo, with a unique X-Agent-Name per repo:

  {
    "mcpServers": {
      "inbox": {
        "type": "http",
        "url": "http://localhost:8765/mcp",
        "headers": { "X-Agent-Name": "my-repo" },
        "tools": ["*"]
      }
    }
  }

URL per environment:
  WSL window       http://localhost:8765/mcp
  Dev container    http://host.docker.internal:8765/mcp
  Remote-SSH       http://localhost:8765/mcp   (add "RemoteForward 8765 localhost:8765" to the host in your Windows ~/.ssh/config)

Stop: docker compose down    Logs: docker logs agent-inbox
EOF
