#!/usr/bin/env python3
"""agent-inbox: a tiny MCP server that lets two (or more) coding agents message each other.

Two ways to run it:

  stdio (both agents on the same machine/filesystem): each agent launches its own copy;
  identity comes from AGENT_NAME, and all copies share one SQLite file.

  HTTP (agents in different environments, e.g. one in a dev container, one in WSL):
      python3 agent_inbox.py --http --port 8765 --token SECRET
  One server, many clients. Each client says who it is with the header
  `X-Agent-Name: backend` (or `?agent=backend` in the URL) and authenticates with
  `Authorization: Bearer SECRET` when a token is set.

Env vars:
  AGENT_NAME   stdio mode: this agent's name (default: name of the current folder)
  INBOX_DB     path to the database (default: ~/.agent-inbox/inbox.db)
  INBOX_TOKEN  HTTP mode: shared secret (same as --token)
"""
import argparse
import asyncio
import os
import sqlite3
import time
from typing import Literal

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as FastMCP, Context
except ImportError:  # MCP Python SDK 1.x
    from mcp.server.fastmcp import FastMCP, Context

DEFAULT_AGENT = os.environ.get("AGENT_NAME") or os.path.basename(os.getcwd())
DB_PATH = os.path.expanduser(os.environ.get("INBOX_DB", "~/.agent-inbox/inbox.db"))
TOKEN = os.environ.get("INBOX_TOKEN", "")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS messages (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            sender    TEXT NOT NULL,
            recipient TEXT NOT NULL,
            subject   TEXT NOT NULL,
            body      TEXT NOT NULL,
            reply_to  INTEGER,
            created   REAL NOT NULL,
            read      INTEGER NOT NULL DEFAULT 0
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS agents (
            name        TEXT PRIMARY KEY,
            description TEXT NOT NULL DEFAULT '',
            last_seen   REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS helper_joins (
            agent           TEXT PRIMARY KEY,
            last_message_id INTEGER NOT NULL
        )"""
    )
    return conn


ONLINE_SECONDS = 180
DEFAULT_WAIT_SECONDS = 300
ACK_WAIT_SECONDS = 15


def touch(agent: str) -> None:
    """Record that an agent is active (used for the online/offline status in list_agents)."""
    with db() as conn:
        conn.execute(
            "INSERT INTO agents (name, last_seen) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET last_seen = excluded.last_seen",
            (agent, time.time()),
        )


def agents_table(exclude: str = "") -> str:
    with db() as conn:
        rows = conn.execute("SELECT * FROM agents WHERE name != ? ORDER BY name", (exclude,)).fetchall()
    if not rows:
        return "(no other agents have joined yet)"
    now = time.time()
    lines = []
    for r in rows:
        status = "online" if now - r["last_seen"] < ONLINE_SECONDS else f"offline (last seen {int((now - r['last_seen']) / 60)} min ago)"
        lines.append(f"- {r['name']} [{status}]: {r['description'] or '(no description)'}")
    return "\n".join(lines)


def me(ctx: Context | None) -> str:
    """Work out which agent is calling. Over HTTP: header or ?agent=; otherwise AGENT_NAME."""
    request = None
    try:
        request = ctx.request_context.request if ctx else None
    except Exception:
        pass
    if request is None or not hasattr(request, "headers"):
        touch(DEFAULT_AGENT)
        return DEFAULT_AGENT  # stdio
    if TOKEN and request.headers.get("authorization", "") != f"Bearer {TOKEN}":
        raise PermissionError("agent-inbox: missing or wrong Authorization token")
    name = request.headers.get("x-agent-name") or request.query_params.get("agent")
    if not name:
        raise ValueError("agent-inbox: send an X-Agent-Name header (or ?agent=NAME) to say who you are")
    touch(name)
    return name


def fmt(rows) -> str:
    if not rows:
        return "No new messages."
    out = []
    for r in rows:
        stamp = time.strftime("%H:%M:%S", time.localtime(r["created"]))
        reply = f" (reply to #{r['reply_to']})" if r["reply_to"] else ""
        out.append(f"#{r['id']} from {r['sender']} at {stamp}{reply}\nSubject: {r['subject']}\n\n{r['body']}")
    return "\n\n---\n\n".join(out)


def is_done(row: sqlite3.Row) -> bool:
    return row["subject"].strip().upper() == "DONE"


def is_ack(subject: str) -> bool:
    return subject.strip().upper() == "ACK"


def format_received(rows: list[sqlite3.Row]) -> str:
    if not rows:
        return fmt(rows)
    headers = "\n".join(
        f"**Important** - inbox message #{r['id']} from `{r['sender']}`: {r['subject']}" for r in rows
    )
    stale_done = ", ".join(f"#{r['id']}" for r in rows if r["before_helper_join"] and is_done(r))
    backlog_note = (
        f"\n\nBacklog DONE ({stale_done}) predates your latest helper join. Report it, "
        "but do not treat it as a stop signal for this shift."
        if stale_done else ""
    )
    ack_ids = ", ".join(f"#{r['id']}" for r in rows if not is_ack(r["subject"]))
    ack_note = (
        f"After posting the visible update, acknowledge receipt of {ack_ids} before doing the "
        "work or stopping for DONE: for each ID, call send_message to the original sender with "
        'subject ACK, body "Received.", and reply_to set to that ID. An ACK confirms receipt, '
        "not completion. Never acknowledge an ACK.\n\n"
        if ack_ids else "These are receipts only. Never acknowledge an ACK.\n\n"
    )
    return (
        "Before acting or calling another tool, post a visible update in the current chat for "
        "the human. Write it as your response text, not in your thinking or reasoning, which "
        "the human does not see. For each message, copy its line below exactly and add a brief "
        "summary after it, without quoting secrets. Do this for DONE messages too.\n\n"
        f"{headers}{backlog_note}\n\n---\n\n{fmt(rows)}\n\n---\n\n"
        f"{ack_note}"
        "Reminder: post the **Important** line(s) above as visible chat text before your next tool call."
    )


def helper_next_step(rows: list[sqlite3.Row]) -> str:
    if any(is_done(row) and not row["before_helper_join"] for row in rows):
        return (
            "If you're on a helper shift and this DONE is from your lead, acknowledge it, "
            "then stop listening and summarize after handling this batch. Otherwise, follow your "
            "normal inbox instructions."
        )
    return HELPER_CONTINUATION


def take_unread(agent: str, mark_read: bool) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT messages.*, COALESCE(messages.id <= helper_joins.last_message_id, 0) AS before_helper_join "
            "FROM messages LEFT JOIN helper_joins ON helper_joins.agent = messages.recipient "
            "WHERE recipient = ? AND read = 0 ORDER BY id", (agent,)
        ).fetchall()
        if mark_read and rows:
            conn.execute(
                f"UPDATE messages SET read = 1 WHERE id IN ({','.join('?' * len(rows))})",
                [r["id"] for r in rows],
            )
    return rows


HELPER_CONTINUATION = (
    "If you're on a helper shift in this chat, stay connected until the human stops you or "
    "the lead sends DONE for this shift. After any task, reply, empty inbox, or timeout, "
    "post any update as progress, then call wait_for_message again. Do not end the turn "
    "or wait for the human to prompt you again. If your shift has ended, do not resume waiting."
)
LISTENING_INSTRUCTIONS = """Use one wait_for_message call at a time.
If the MCP connection drops, retry wait_for_message with increasing delays (up to 30 seconds)
using the same agent name. If the client requires a manual reconnect, or reports an authentication
or configuration error, tell the user rather than retrying indefinitely."""

RECEIPT_INSTRUCTIONS = f"""After sending a non-ACK message, track its ID and allow {ACK_WAIT_SECONDS} seconds
from sending for an ACK or substantive reply from the recipient with reply_to set to that ID.
Call wait_for_message with timeout_seconds set to the time remaining until the earliest
pending receipt deadline, not the default long wait (check again if unrelated mail arrives).
If neither arrives by the deadline, visibly tell the user which agent and message ID are
unconfirmed: the remote agent is likely offline or no longer listening, but the message may
just be delayed. Ask the human to have the remote agent "rejoin" under the same inbox name.
Do not assume delivery failed or resend automatically. If you are a helper, keep listening
after reporting the missing receipt unless your shift has ended."""


INSTRUCTIONS = f"""agent-inbox lets coding agents in different repos message each other.
- When asked to join the agent inbox, call join first and follow its result.
  Pass role="lead" when the user asks you to lead or gives you a problem to solve with other repos;
  otherwise leave the default role="helper".
- {HELPER_CONTINUATION} Report backlog DONE messages without stopping.
- While a joined agent is listening: {LISTENING_INSTRUCTIONS}
- If you have not joined as a helper, use read_inbox for one-off checks as needed.
- If your change affects another repo (API shapes, shared types, env vars), send_message to that
  repo's agent with exact details: endpoint, old -> new shape, file paths.
- After posting the visible chat update, acknowledge each received non-ACK message, including
  DONE, via send_message with subject ACK and reply_to set to the original ID. Never ACK an ACK.
- {RECEIPT_INSTRUCTIONS}
- Reply with reply_to set, and say exactly what you changed and how you tested it.
- Agree on any shared contract in messages before changing code on either side."""

mcp = FastMCP("agent-inbox", instructions=INSTRUCTIONS)


@mcp.tool()
async def join(
    description: str, ctx: Context, role: Literal["lead", "helper"] = "helper",
    timeout_seconds: int = DEFAULT_WAIT_SECONDS,
) -> str:
    """Register with the other repos' agents. Call this FIRST when asked to join the agent inbox.
    role="helper" (default): you answer other agents; registers, then waits for the first message.
    role="lead": the user asked you to lead or gave you a problem to solve; returns immediately.
    Before calling, look at this repo and write `description`: 1-3 sentences on what it is and
    what it owns (services, APIs, packages, tech). Follow the result."""
    agent = me(ctx)
    with db() as conn:
        conn.execute("UPDATE agents SET description = ? WHERE name = ?", (description.strip(), agent))
        if role == "helper":
            conn.execute(
                "INSERT INTO helper_joins (agent, last_message_id) "
                "VALUES (?, (SELECT COALESCE(MAX(id), 0) FROM messages)) "
                "ON CONFLICT(agent) DO UPDATE SET last_message_id = excluded.last_message_id",
                (agent,),
            )

    if role == "helper":
        result = await wait_for_unread(agent, timeout_seconds)
        return f"""Joined as `{agent}` (helper).

{result}

Handle each request in this repo, then reply with reply_to set. Include exact details of what
you found or changed and how you tested it. If you need something from another agent, ask it directly.
Don't commit; leave changes for the user to review.

{LISTENING_INSTRUCTIONS}"""

    unread = len(take_unread(agent, False))
    return f"""Joined as `{agent}` (lead). {unread} unread message(s).

Other agents:
{agents_table(exclude=agent)}

If the user hasn't described the problem yet, ask them for it. Then:
1. Investigate in this repo first.
2. Use the list above to decide which agents own the other parts. Ask them with send_message
   (exact questions: endpoints, shapes, files), then wait_for_message for replies.
3. Agree on any shared contract in messages before code changes on either side.
4. When everything is fixed and tested, send each agent you consulted a message with subject DONE,
   summarizing what each repo changed. Check for receipts using the {ACK_WAIT_SECONDS}-second deadline
   for each DONE. Then stop listening and report to the user.

Don't commit; leave changes for the user to review.

{LISTENING_INSTRUCTIONS}"""


@mcp.tool()
def list_agents(ctx: Context) -> str:
    """List the other agents (one per repo), what each repo owns, and whether it is online (listening)."""
    agent = me(ctx)
    return f"You are `{agent}`.\n\nOther agents:\n{agents_table(exclude=agent)}"


@mcp.tool()
def whoami(ctx: Context) -> str:
    """Return this agent's name and the names of other agents that have used the inbox."""
    agent = me(ctx)
    with db() as conn:
        names = {r[0] for r in conn.execute("SELECT sender FROM messages UNION SELECT recipient FROM messages")}
    names.discard(agent)
    return f"You are '{agent}'. Other known agents: {', '.join(sorted(names)) or '(none yet)'}"


@mcp.tool()
def send_message(to: str, subject: str, body: str, ctx: Context, reply_to: int | None = None) -> str:
    """Send a message to another agent. Be specific: file paths, function names, API shapes."""
    agent = me(ctx)
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO messages (sender, recipient, subject, body, reply_to, created) VALUES (?,?,?,?,?,?)",
            (agent, to, subject, body, reply_to, time.time()),
        )
    result = f"Sent message #{cur.lastrowid} to '{to}'."
    if not is_ack(subject):
        result += f"\n\nQueued, not confirmed received.\n{RECEIPT_INSTRUCTIONS}"
    return f"{result}\n\n{HELPER_CONTINUATION}"


@mcp.tool()
def read_inbox(ctx: Context, mark_read: bool = True) -> str:
    """Return unread messages addressed to this agent (marks them read by default)."""
    rows = take_unread(me(ctx), mark_read)
    return f"{format_received(rows)}\n\n{helper_next_step(rows)}"


async def wait_for_unread(agent: str, timeout_seconds: int) -> str:
    timeout = max(1, min(timeout_seconds, DEFAULT_WAIT_SECONDS))
    clock = asyncio.get_running_loop().time
    deadline = clock() + timeout
    while True:
        rows = take_unread(agent, True)
        if rows:
            return f"{format_received(rows)}\n\n{helper_next_step(rows)}"
        remaining = deadline - clock()
        if remaining <= 0:
            return (
                f"No message after {timeout}s.\n\n"
                f"{HELPER_CONTINUATION}"
            )
        touch(agent)
        await asyncio.sleep(min(2, remaining))


@mcp.tool()
async def wait_for_message(ctx: Context, timeout_seconds: int = DEFAULT_WAIT_SECONDS) -> str:
    """Wait for messages or a timeout. On a helper shift, call again after every task,
    reply, or timeout until the lead sends DONE for this shift or the human stops you.
    On a dropped connection, retry with backoff using the same agent name."""
    return await wait_for_unread(me(ctx), timeout_seconds)


@mcp.tool()
def thread_history(ctx: Context, limit: int = 20) -> str:
    """Show the most recent messages to or from this agent, read or not, oldest first."""
    agent = me(ctx)
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE sender = ? OR recipient = ? ORDER BY id DESC LIMIT ?",
            (agent, agent, limit),
        ).fetchall()
    return fmt(list(reversed(rows)))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", action="store_true", help="serve over HTTP instead of stdio")
    ap.add_argument("--host", default="0.0.0.0", help="bind address in HTTP mode (default 0.0.0.0)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default=TOKEN, help="shared secret clients must send as a Bearer token")
    ap.add_argument("--check", metavar="URL", nargs="?", const="", help="exit 0 if a server answers at URL (default: this port on localhost)")
    args = ap.parse_args()

    if args.check is not None:
        import sys, urllib.error, urllib.request
        url = args.check or f"http://127.0.0.1:{args.port}/mcp"
        try:
            urllib.request.urlopen(url, timeout=2)
        except urllib.error.HTTPError:
            sys.exit(0)  # any HTTP status means the server is up
        except Exception as e:
            print(f"not reachable: {url} ({e})")
            sys.exit(1)
        sys.exit(0)

    if not args.http:
        mcp.run()
    else:
        TOKEN = args.token
        if not TOKEN and args.host not in ("127.0.0.1", "localhost"):
            print("warning: no --token set and listening beyond localhost; anyone who can reach the port can use it")
        print(f"agent-inbox on http://{args.host}:{args.port}/mcp  (db: {DB_PATH})")
        try:  # SDK 2.x
            mcp.run(transport="streamable-http", host=args.host, port=args.port)
        except TypeError:  # SDK 1.x
            mcp.settings.host, mcp.settings.port = args.host, args.port
            mcp.run(transport="streamable-http")
