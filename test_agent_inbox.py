import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest

from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent

try:
    from httpx2 import AsyncClient
except ImportError:
    from httpx import AsyncClient

SERVER = Path(__file__).with_name("agent_inbox.py")
TEST_TOKEN = "test-inbox-token"


@asynccontextmanager
async def inbox(agent: str, db_path: Path):
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER)],
        env={"AGENT_NAME": agent, "INBOX_DB": str(db_path)},
    )
    async with stdio_client(server) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            yield session


@asynccontextmanager
async def http_server(db_path: Path):
    server = await asyncio.create_subprocess_exec(
        sys.executable, str(SERVER), "--http", "--host", "127.0.0.1", "--port", "0",
        "--token", TEST_TOKEN,
        env={**os.environ, "INBOX_DB": str(db_path)},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert server.stderr is not None
        async with asyncio.timeout(10):
            startup = []
            while line := await server.stderr.readline():
                startup.append(line.decode(errors="replace"))
                if match := re.search(r"Uvicorn running on (http://127\.0\.0\.1:\d+)", startup[-1]):
                    url = f"{match[1]}/mcp"
                    break
            else:
                raise RuntimeError(f"Inbox HTTP server failed to start:\n{''.join(startup)}")
        yield url
    finally:
        if server.returncode is None:
            server.terminate()
        await server.communicate()


@asynccontextmanager
async def http_inbox(url: str, *, agent: str | None = None, token: str | None = TEST_TOKEN):
    headers = {}
    if agent is not None:
        headers["X-Agent-Name"] = agent
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with AsyncClient(headers=headers, trust_env=False, timeout=10) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session


class InboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db_path = Path(folder) / "inbox.db"

    async def call(self, session, tool, *, expect_error=False, **arguments):
        result = await session.call_tool(tool, arguments)
        self.assertEqual(result.model_dump(by_alias=True)["isError"], expect_error, result.content)
        return "\n".join(item.text for item in result.content if isinstance(item, TextContent))

    async def test_helper_registers_then_waits_for_a_message(self):
        async with inbox("lead", self.db_path) as lead, inbox("helper", self.db_path) as helper:
            joined = await asyncio.wait_for(
                self.call(lead, "join", description="Lead repo.", role="lead", timeout_seconds=10), 1
            )
            self.assertIn("Joined as `lead` (lead)", joined)
            self.assertIn("retry wait_for_message", joined)
            self.assertIn("Then stop listening", joined)

            async with asyncio.TaskGroup() as tasks:
                setup = tasks.create_task(
                    self.call(helper, "join", description="Helper repo.", role="helper", timeout_seconds=10)
                )
                async with asyncio.timeout(5):
                    while "helper [online]: Helper repo." not in await self.call(lead, "list_agents"):
                        await asyncio.sleep(0.05)

                self.assertFalse(setup.done(), "Helper returned before receiving a message")
                sent = await self.call(lead, "send_message", to="helper", subject="Question", body="Which API?")
                question_id = int(sent.split("#", 1)[1].split()[0])
                result = await asyncio.wait_for(setup, 5)
                self.assertIn("post a visible update in the current chat", result)
                self.assertIn("**Important**", result)
                self.assertIn("Subject: Question\n\nWhich API?", result)

            self.assertIn("No new messages.", await self.call(helper, "read_inbox"))
            reply = await self.call(
                helper, "send_message", to="lead", subject="Answer", body="API v2", reply_to=question_id
            )
            self.assertIn("After any task, reply, empty inbox, or timeout", reply)
            self.assertIn("call wait_for_message again. Do not end the turn", reply)
            await self.call(lead, "send_message", to="helper", subject="Follow-up", body="Which endpoint?")
            result = await asyncio.wait_for(self.call(helper, "wait_for_message"), 5)
            self.assertIn("Subject: Follow-up\n\nWhich endpoint?", result)
            self.assertIn("call wait_for_message again. Do not end the turn", result)

            await self.call(lead, "send_message", to="helper", subject="DONE", body="All set.")
            result = await asyncio.wait_for(self.call(helper, "wait_for_message"), 5)
            self.assertIn("**Important**", result)
            self.assertIn("Subject: DONE\n\nAll set.", result)
            self.assertIn("stop listening and summarize", result)
            self.assertNotIn("call wait_for_message again", result)

    async def test_helper_join_reports_backlog_done_without_stopping(self):
        async with inbox("lead", self.db_path) as lead, inbox("helper", self.db_path) as helper:
            await self.call(lead, "send_message", to="helper", subject="DONE", body="Previous shift.")
            await self.call(lead, "send_message", to="helper", subject="Question", body="Which API?")
            result = await self.call(helper, "join", description="Helper repo.", timeout_seconds=1)
            self.assertIn("**Important** - inbox message #1 from `lead`: DONE", result)
            self.assertIn("Backlog DONE (#1) predates your latest helper join.", result)
            self.assertIn("Subject: DONE\n\nPrevious shift.", result)
            self.assertIn("Subject: Question\n\nWhich API?", result)
            self.assertIn("call wait_for_message again. Do not end the turn", result)
            self.assertNotIn("stop listening and summarize", result)
            empty = await self.call(helper, "read_inbox")
            self.assertIn("No new messages.", empty)
            self.assertIn("call wait_for_message again. Do not end the turn", empty)

            await self.call(lead, "send_message", to="helper", subject="DONE", body="Current shift.")
            done = await self.call(helper, "read_inbox")
            self.assertIn("Subject: DONE\n\nCurrent shift.", done)
            self.assertIn("acknowledge it, then stop listening and summarize", done)
            self.assertNotIn("call wait_for_message again", done)

    async def test_timeout_tells_helper_to_keep_waiting(self):
        async with inbox("helper", self.db_path) as helper:
            tools = {tool.name: tool for tool in (await helper.list_tools()).tools}
            for name in ("join", "wait_for_message"):
                schema = tools[name].model_dump(by_alias=True)["inputSchema"]
                self.assertEqual(schema["properties"]["timeout_seconds"]["default"], 300)

            result = await asyncio.wait_for(
                self.call(helper, "join", description="Helper repo.", timeout_seconds=1), 5
            )
            self.assertIn("No message after 1s.", result)
            self.assertIn("call wait_for_message again", result)
            self.assertIn("the lead sends DONE for this shift", result)
            self.assertIn("Do not end the turn", result)
            self.assertIn("using the same agent name", result)
            self.assertIn("manual reconnect", result)
            self.assertNotIn("**Important**", result)

            result = await asyncio.wait_for(self.call(helper, "wait_for_message", timeout_seconds=1), 5)
            self.assertIn("No message after 1s.", result)
            self.assertIn("call wait_for_message again", result)

    async def test_linked_receipts_and_missing_receipt_guidance(self):
        async with inbox("lead", self.db_path) as lead, inbox("helper", self.db_path) as helper:
            sent = await self.call(lead, "send_message", to="helper", subject="DONE", body="All set.")
            self.assertIn("Queued, not confirmed received.", sent)
            self.assertIn("allow 15 seconds", sent)
            self.assertIn("with timeout_seconds set to the time remaining", sent)
            self.assertIn("check again if unrelated mail arrives", sent)
            self.assertIn('remote agent "rejoin" under the same inbox name', sent)
            self.assertIn("No new messages.", await self.call(lead, "read_inbox"))

            message_id = int(sent.split("#", 1)[1].split()[0])
            delivered = await self.call(helper, "wait_for_message", timeout_seconds=1)
            self.assertIn(f"acknowledge receipt of #{message_id} before doing the work or stopping for DONE", delivered)
            self.assertIn("stop listening and summarize", delivered)

            ack = await self.call(
                helper, "send_message", to="lead", subject="ACK", body="Received.", reply_to=message_id
            )
            self.assertNotIn("Queued, not confirmed received.", ack)
            receipt = await self.call(lead, "wait_for_message", timeout_seconds=1)
            self.assertIn("from helper at ", receipt)
            self.assertIn(f"(reply to #{message_id})\nSubject: ACK\n\nReceived.", receipt)
            self.assertIn("Never acknowledge an ACK.", receipt)
            self.assertNotIn("acknowledge receipt of #", receipt)

    async def test_reconnected_helper_can_receive_queued_done_without_rejoining(self):
        async with http_server(self.db_path) as url, http_inbox(url, agent="lead") as lead:
            async with http_inbox(url, agent="helper") as helper:
                await self.call(helper, "join", description="Helper repo.", timeout_seconds=1)

            await self.call(lead, "send_message", to="helper", subject="DONE", body="All set.")
            async with http_inbox(url, agent="helper") as helper:
                result = await self.call(helper, "wait_for_message", timeout_seconds=1)
                self.assertIn("Subject: DONE\n\nAll set.", result)
                self.assertIn("stop listening and summarize", result)
                self.assertIn("No new messages.", await self.call(helper, "read_inbox"))

    async def test_http_identity_and_authentication(self):
        async with http_server(self.db_path) as url:
            async with http_inbox(f"{url}?agent=query", agent="header") as session:
                self.assertIn("You are 'header'.", await self.call(session, "whoami"))
            async with http_inbox(f"{url}?agent=query") as session:
                self.assertIn("You are 'query'.", await self.call(session, "whoami"))
            async with http_inbox(url) as session:
                await self.call(session, "whoami", expect_error=True)

            for token in (None, "wrong-token"):
                with self.subTest(token=token):
                    async with http_inbox(url, agent="header", token=token) as session:
                        await self.call(
                            session, "send_message", expect_error=True,
                            to="query", subject="Unauthorized", body="This must not be delivered.",
                        )
            async with http_inbox(url, agent="query") as session:
                self.assertIn("No new messages.", await self.call(session, "read_inbox"))

    async def test_http_message_isolation_unread_state_and_reply_history(self):
        async with (
            http_server(self.db_path) as url,
            http_inbox(url, agent="lead") as lead,
            http_inbox(url, agent="helper") as helper,
            http_inbox(url, agent="observer") as observer,
        ):
            sent = await self.call(lead, "send_message", to="helper", subject="Question", body="Which API?")
            message_id = int(sent.split("#", 1)[1].split()[0])
            self.assertIn("No new messages.", await self.call(lead, "read_inbox"))
            self.assertIn("No new messages.", await self.call(observer, "read_inbox"))

            peek = await self.call(helper, "read_inbox", mark_read=False)
            self.assertTrue(peek.startswith("Before acting"))
            self.assertIn("not in your thinking or reasoning", peek)
            self.assertIn(f"**Important** - inbox message #{message_id} from `lead`: Question", peek)
            self.assertIn("before your next tool call.", peek)
            self.assertIn(f"#{message_id} from lead", peek)
            self.assertIn("Subject: Question\n\nWhich API?", peek)
            self.assertEqual(await self.call(helper, "read_inbox"), peek)
            self.assertIn("No new messages.", await self.call(helper, "read_inbox"))

            await self.call(helper, "send_message", to="lead", subject="Answer", body="API v2", reply_to=message_id)
            answer = await self.call(lead, "read_inbox")
            self.assertIn(f"(reply to #{message_id})\nSubject: Answer\n\nAPI v2", answer)
            question_text = peek.split("\n\n---\n\n")[1]
            answer_text = answer.split("\n\n---\n\n")[1]
            for participant in (lead, helper):
                self.assertEqual(
                    await self.call(participant, "thread_history"), f"{question_text}\n\n---\n\n{answer_text}"
                )
                self.assertEqual(await self.call(participant, "thread_history", limit=1), answer_text)
            self.assertEqual(await self.call(observer, "thread_history"), "No new messages.")
