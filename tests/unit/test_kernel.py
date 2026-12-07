"""
Unit tests for ``citation_verifier.kernel``, the extension's one door to Marcus.

Since painted-porch/marcus#943 the door is ``marcus_toolkit``'s MCP client,
not the kernel's own ``src.worker.inspector``. The toolkit client is
synchronous; the extension's seeder, workers and exporter are asynchronous.
``BoardClient`` is the thin asynchronous face over it. These tests drive it
through a scripted stand-in for the toolkit client, so no server and no
network are involved.
"""

import http.client
from typing import Any, Dict, List, Optional, Tuple

import pytest
from marcus_toolkit.client import MarcusClientError

from citation_verifier import kernel
from citation_verifier.kernel import BoardClient, BoardConnectionError, open_board

pytestmark = pytest.mark.unit


class ScriptedClient:
    """A stand-in for ``MarcusMCPClient`` that replays scripted replies.

    Parameters
    ----------
    replies : List[Any]
        One entry per ``call``: a reply dict, or an exception to raise.
    connects : bool
        What ``connect`` returns.
    """

    def __init__(self, replies: Optional[List[Any]] = None, connects: bool = True):
        self.replies = list(replies or [])
        self.connects = connects
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        self.last_error = "" if connects else "HTTP 404 from http://x/mcp/: nope"

    def connect(self) -> bool:
        """Report the scripted connect result."""
        return self.connects

    def call(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        """Record the call and replay the next scripted reply."""
        self.calls.append((name, dict(arguments or {})))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


async def _no_sleep(seconds: float) -> None:
    """Skip the retry backoff in tests."""


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make retry backoff instantaneous."""
    monkeypatch.setattr(kernel.asyncio, "sleep", _no_sleep)


class TestCall:
    """``call`` forwards one tool call and returns its reply body."""

    async def test_forwards_name_and_arguments_and_returns_the_reply(self) -> None:
        """The tool name and arguments reach the client unchanged."""
        client = ScriptedClient([{"success": True, "project_id": "p1"}])
        board = BoardClient(client)

        reply = await board.call("create_project", {"project_name": "x"})

        assert (client.calls, reply) == (
            [("create_project", {"project_name": "x"})],
            {"success": True, "project_id": "p1"},
        )

    async def test_a_plain_call_is_not_retried(self) -> None:
        """``create_project`` must never be sent twice: no retry on ``call``."""
        client = ScriptedClient([MarcusClientError("create_project: HTTP 502")])
        board = BoardClient(client)

        with pytest.raises(MarcusClientError):
            await board.call("create_project", {})
        assert len(client.calls) == 1


class TestWorkerCalls:
    """The four calls the pull-loop workers make, with the arguments Marcus reads."""

    async def test_register_agent_sends_vendor_principal_and_project(self) -> None:
        """Registration carries every field eligibility keys on."""
        client = ScriptedClient([{"success": True}])
        board = BoardClient(client)

        await board.register_agent(
            agent_id="a1",
            name="a1",
            role="finder",
            skills=["find"],
            project_id="p1",
            vendor="fakevendor",
            principal="agent",
        )

        assert client.calls == [
            (
                "register_agent",
                {
                    "agent_id": "a1",
                    "name": "a1",
                    "role": "finder",
                    "skills": ["find"],
                    "project_id": "p1",
                    "vendor": "fakevendor",
                    "principal": "agent",
                },
            )
        ]

    async def test_report_task_progress_sends_evidence_only_when_given(self) -> None:
        """No ``evidence`` key at all when the caller has none."""
        client = ScriptedClient([{"success": True}])
        board = BoardClient(client)

        await board.report_task_progress(
            agent_id="a1", task_id="t1", status="in_progress", progress=50, message="m"
        )

        assert "evidence" not in client.calls[0][1]

    async def test_report_task_progress_carries_the_evidence(self) -> None:
        """Typed evidence reaches the board as given."""
        client = ScriptedClient([{"success": True}])
        board = BoardClient(client)

        await board.report_task_progress(
            agent_id="a1",
            task_id="t1",
            status="completed",
            progress=100,
            message="m",
            evidence={"verdict": "verified"},
        )

        assert client.calls[0][1]["evidence"] == {"verdict": "verified"}

    async def test_report_blocker_defaults_to_medium_severity(self) -> None:
        """The severity the kernel's old client sent by default."""
        client = ScriptedClient([{"success": True}])
        board = BoardClient(client)

        await board.report_blocker(
            agent_id="a1", task_id="t1", blocker_description="no handler"
        )

        assert client.calls[0] == (
            "report_blocker",
            {
                "agent_id": "a1",
                "task_id": "t1",
                "blocker_description": "no handler",
                "severity": "medium",
            },
        )

    async def test_request_next_task_retries_a_transport_failure(
        self, no_sleep: None
    ) -> None:
        """A reply lost in transport is asked for again, as the old client did."""
        client = ScriptedClient(
            [MarcusClientError("request_next_task: HTTP 502"), {"success": False}]
        )
        board = BoardClient(client)

        reply = await board.request_next_task("a1")

        assert (len(client.calls), reply) == (2, {"success": False})

    async def test_retries_stop_after_the_last_attempt(self, no_sleep: None) -> None:
        """Three failures in a row surface the error instead of looping forever."""
        client = ScriptedClient([MarcusClientError("down")] * 3)
        board = BoardClient(client)

        with pytest.raises(MarcusClientError):
            await board.request_next_task("a1")
        assert len(client.calls) == 3


class TestWhatIsRetried:
    """Only a failure in transport is retried; an answer from the server is final."""

    async def test_a_tool_error_reply_is_not_retried(self, no_sleep: None) -> None:
        """The server answered with a tool error: re-sending would repeat the change.

        The toolkit reports a reply with no structured result (an MCP tool
        error) as ``MarcusClientError`` with this message. The kernel's old
        client never retried it either.
        """
        client = ScriptedClient(
            [
                MarcusClientError(
                    "report_task_progress: no structured result in the reply"
                )
            ]
        )
        board = BoardClient(client)

        with pytest.raises(MarcusClientError):
            await board.report_task_progress(
                agent_id="a1",
                task_id="t1",
                status="completed",
                progress=100,
                message="m",
            )
        assert len(client.calls) == 1

    async def test_a_truncated_reply_is_a_retried_transport_failure(
        self, no_sleep: None
    ) -> None:
        """A server that dies mid-reply raises ``IncompleteRead``; it is retried."""
        client = ScriptedClient([http.client.IncompleteRead(b"par"), {"success": True}])
        board = BoardClient(client)

        reply = await board.report_blocker(
            agent_id="a1", task_id="t1", blocker_description="x"
        )

        assert (len(client.calls), reply) == (2, {"success": True})

    async def test_a_truncated_reply_on_a_plain_call_is_a_client_error(self) -> None:
        """Callers see the one error type the docstrings promise, never a raw one."""
        client = ScriptedClient([http.client.IncompleteRead(b"par")])
        board = BoardClient(client)

        with pytest.raises(MarcusClientError, match="export_case"):
            await board.call("export_case", {"case_id": "c1"})


class TestTheToolkitsWording:
    """The retry rule reads the toolkit's message; this pins that message."""

    def test_a_tool_error_reply_carries_the_mark_the_retry_reads(self) -> None:
        """A real ``MarcusMCPClient`` given an MCP tool-error reply says so."""
        from marcus_toolkit.client import MarcusMCPClient

        client = MarcusMCPClient("http://127.0.0.1:1/mcp")
        client._session_id = "s"  # connected, without a server
        error_reply = (
            b'data: {"jsonrpc":"2.0","id":1,"result":{"isError":true,'
            b'"content":[{"type":"text","text":"boom"}]}}\n'
        )
        client._post = lambda payload: error_reply  # type: ignore[method-assign]

        with pytest.raises(MarcusClientError) as caught:
            client.call("report_task_progress", {})
        assert kernel.TOOL_ERROR_MARK in str(caught.value)


class TestTimeouts:
    """A hung call surfaces in about a minute; a big seed gets longer."""

    def test_the_default_timeout_is_a_minute(self) -> None:
        """Three attempts at the default timeout surface a hang in minutes, not 15."""
        assert kernel.REQUEST_TIMEOUT <= 60

    async def test_open_board_passes_its_timeout_to_the_toolkit_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The seeder asks for a longer timeout for one big create_project."""
        made: List[float] = []

        class Recording(ScriptedClient):
            def __init__(self, url: str, timeout: float) -> None:
                super().__init__()
                made.append(timeout)

        monkeypatch.setattr(kernel, "MarcusMCPClient", Recording)

        async with open_board("http://127.0.0.1:1/mcp", timeout=300):
            pass

        assert made == [300]


class TestOpenBoard:
    """``open_board`` connects once and names the reason when it cannot."""

    async def test_yields_a_connected_board(self) -> None:
        """A successful handshake yields a client wrapping the toolkit client."""
        client = ScriptedClient()

        async with open_board("http://127.0.0.1:1/mcp", client=client) as board:
            assert board.client is client

    async def test_a_failed_handshake_names_the_reason(self) -> None:
        """The toolkit's ``last_error`` is in the message, never a silent None."""
        client = ScriptedClient(connects=False)

        with pytest.raises(BoardConnectionError, match="HTTP 404"):
            async with open_board("http://127.0.0.1:1/mcp", client=client):
                pass  # pragma: no cover
