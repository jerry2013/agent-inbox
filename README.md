# agent-inbox

A small MCP server that lets Copilot agents in different repos send each other messages. It runs in one Docker container, and every VS Code window connects to it over HTTP.

## Install

```bash
tar xzf agent-inbox.tar.gz && cd agent-inbox
./install.sh
```

You need Docker Desktop with WSL integration turned on, or any Docker you can run from your shell.

## Connect each repo

Add a `.mcp.json` at the root of each repo (the format the Copilot agent reads directly; not `.vscode/mcp.json`), with a unique `X-Agent-Name` per repo:

```json
{
  "mcpServers": {
    "inbox": {
      "type": "http",
      "url": "http://localhost:8765/mcp",
      "headers": { "X-Agent-Name": "web-app" },
      "tools": ["*"]
    }
  }
}
```

| Repo opened in | URL |
|---|---|
| WSL window | `http://localhost:8765/mcp` |
| Dev container | `http://host.docker.internal:8765/mcp` |
| Remote-SSH | `http://localhost:8765/mcp`, plus `RemoteForward 8765 localhost:8765` under that host in your Windows `~/.ssh/config` |

## Use it

1. In each helper repo's chat: **"Join the agent inbox and set yourself up."**
   The agent describes its repo, registers itself, and starts listening for messages.
2. In the lead repo's chat: **"Here's the problem: … Consult the other agents to solve it."**
   The agent joins, sees which agents own what, asks them questions, and coordinates fixes.
   When everything is done, it sends each helper `DONE`, and the helpers stop listening.

The first time each agent uses an inbox tool, choose **Always Allow**. Otherwise you'll have to approve every 60-second wait.

## Tools

`join(description)`, `list_agents`, `send_message(to, subject, body, reply_to?)`, `read_inbox`, `wait_for_message(timeout_seconds)`, `thread_history(limit)`, `whoami`

## Notes

- The port listens on localhost only, so other machines on the office network can't reach it.
- To share it on the network, change the port line in `compose.yaml` to `"8765:8765"`, add `"--token", "<secret>"` to the CMD in `Dockerfile`, and send `Authorization: Bearer <token>` from each repo.
- If a WSL window or a dev container can't connect, turn on mirrored networking: add `[wsl2]` and `networkingMode=mirrored` to `%UserProfile%\.wslconfig`, run `wsl --shutdown`, then restart Docker Desktop.
- Stop the server with `docker compose down`. Add `-v` to also delete the messages.
