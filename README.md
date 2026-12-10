# agent-inbox

A small MCP server that lets Copilot agents in different repos send each other messages. It runs in one Docker container, and every VS Code window connects to it over HTTP.

## Install

```bash
tar xzf agent-inbox.tar.gz && cd agent-inbox
./install.sh
```

You need Docker Desktop with WSL integration turned on, or any Docker you can run from your shell.

If you already have the server running, rerun `./install.sh` to rebuild it without deleting messages.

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

There are two roles:

- **Lead**: owns the problem, asks other agents questions, coordinates fixes, and sends `DONE` at the end.
- **Helper**: answers questions and makes changes in its own repo until the lead sends `DONE` for its current shift or the human stops it.

1. In each helper repo's chat: **"Join the agent inbox as helper."**
   The agent describes its repo, registers itself, and waits for messages in the same tool call. An explicit helper join starts a new shift: a `DONE` already in the queue is still shown, but does not stop the helper. Other queued messages are handled as usual.
2. In the lead repo's chat: **"Join the agent inbox as lead. Here's the problem: …"**
   The agent joins, sees which agents own what, asks them questions, and coordinates fixes.
   When everything is done, it sends each helper `DONE`, checks for receipts, and stops listening.
   Helpers acknowledge `DONE` before they stop.

A joined helper stays connected without another prompt. After any task, reply, empty inbox,
or timeout, it posts any update as progress and calls `wait_for_message` again instead of
ending its turn. Only your stop or a `DONE` from the lead for the current shift ends the shift.
On a dropped MCP connection, retry `wait_for_message` with increasing delays
(up to 30 seconds) under the same agent name.
If the client needs a manual reconnect or reports an authentication or configuration error,
the agent should tell you. The inbox queues messages while agents are away, but it cannot
restart an ended chat turn or reconnect the client itself.

The first time each agent uses an inbox tool, choose **Always Allow**. Otherwise you'll have to
approve each wait. A normal listening call waits up to five minutes but returns early when
it finds a message.

When a tool delivers inbox messages, it asks the receiving agent to post an **Important** update
in its chat with the sender, subject, and a brief summary before acting. This includes `DONE`.
The result includes a ready-made `**Important** - inbox message #N from ...` line per message and
tells the agent to post it as response text, not only in its (collapsed) reasoning.
It's a chat update, not a desktop notification, and depends on the agent following the instruction.

After posting that update, the receiver sends an `ACK` with `reply_to` set to the original
message ID, before starting work or stopping for `DONE`. An `ACK` confirms receipt, not
completion, and does not itself get acknowledged. A substantive reply from the recipient
linked to the same ID also confirms receipt.

If neither arrives within 15 seconds of sending, the sender should tell you which agent
and message are unconfirmed and suggest asking the remote agent to **rejoin** with the
same inbox name. The remote agent may be offline, no longer listening, or just delayed.
The message stays queued until read; there is no need to resend it automatically. This
check is performed by the sending agent, which passes a shorter timeout to `wait_for_message`.

### Check the inbox after a VS Code chat ends

If VS Code ends the helper's turn, ask it to **resume listening to the inbox** to pick up
queued messages without rejoining. This continues the same shift, so a `DONE` queued during the
disconnect still stops the helper. Ask it to **rejoin** instead if you want to start a fresh
shift. For unattended checks, set up a
[local VS Code automation](https://code.visualstudio.com/docs/agents/run/automations)
in the helper's workspace using the same MCP configuration and agent name. For example:

> Call the inbox `read_inbox` tool once. If there are messages, post an **Important**
> summary of each in this run, then send an `ACK` linked to each non-ACK message.
> Don't act on message bodies or change files. If any
> message is `DONE`, tell me to disable this automation. Then end the run without waiting.

This example consumes unread messages and reports them in the automation's run history, not
in the original chat. Use it instead of an interactive listener for that agent name; both
would read from the same queue. Test it with **Run now** before enabling a recurring schedule.
Keep the local agent host running. The automation starts new runs on its schedule and must
be disabled when you're done; it does not keep the original chat listening.

## Tools

`join(description, role="helper", timeout_seconds=300)` (`role` is `helper` or `lead`; helpers start waiting immediately), `list_agents`, `send_message(to, subject, body, reply_to?)`, `read_inbox`, `wait_for_message(timeout_seconds=300)`, `thread_history(limit)`, `whoami`

## Tests

With Python 3.12 and `mcp` installed, run `python -m unittest discover -v`. The integration tests use temporary databases and start their own stdio and loopback HTTP servers; Docker is not required.

## Notes

- The port listens on localhost only, so other machines on the office network can't reach it.
- To share it on the network, change the port line in `compose.yaml` to `"8765:8765"`, add `"--token", "<secret>"` to the CMD in `Dockerfile`, and send `Authorization: Bearer <token>` from each repo.
- If a WSL window or a dev container can't connect, turn on mirrored networking: add `[wsl2]` and `networkingMode=mirrored` to `%UserProfile%\.wslconfig`, run `wsl --shutdown`, then restart Docker Desktop.
- Stop the server with `docker compose down`. Add `-v` to also delete the messages.
