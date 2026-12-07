"""
The extension's one door to Marcus: the toolkit's MCP client, made asynchronous.

ADR-0013 (painted-porch/marcus): an extension pulls work through the board,
and the kernel never calls into it. Every extension reaches the kernel the
same way any client does, over MCP, through ``marcus-toolkit``, against a
tagged kernel release. This module is the only place the citation verifier
imports anything from Marcus, so the dependency is auditable:
``tests/unit/test_kernel_surface.py`` fails if any other module imports
``marcus_toolkit``, if anything imports the kernel's ``src`` package, or if
this module takes more than the declared names.

Until painted-porch/marcus#943 this module imported the kernel's own client,
``src.worker.inspector.Inspector``, from a Marcus checkout. The toolkit's
``MarcusMCPClient`` replaces it. It is synchronous (``urllib``), while the
seeder, the workers and the exporter are asynchronous, so ``BoardClient``
runs each call in a worker thread and keeps the asynchronous methods the
callers already used.

Two behaviours are kept from the old client on purpose. The three calls a
worker repeats all run long (``request_next_task``, ``report_task_progress``,
``report_blocker``) retry a failure in transport up to three times with
backoff, so one dropped reply does not strand a task for its lease. A reply
in which the server answered with a tool error is never retried, because the
server may already have acted on it; the old client did not retry it either.
``call`` itself never retries: ``create_project`` and ``export_case`` are
sent once, and a failure is the caller's to see.

Every failure reaches the caller as ``MarcusClientError``, including a reply
cut off mid-transfer, which the toolkit lets through as
``http.client.HTTPException``.
"""

import asyncio
import http.client
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol

from marcus_toolkit.client import MarcusClientError, MarcusMCPClient

#: Seconds one request may take. Three attempts at this surface a hung call
#: in about three minutes.
REQUEST_TIMEOUT = 60.0
#: Seconds the seeder allows its one ``create_project`` call: a full-size
#: board (200 cases, about 800 cards) is a single request.
SEED_TIMEOUT = 300.0
#: How the toolkit words a reply in which the server answered with a tool
#: error (marcus_toolkit.client, ``call_tool``). Such a reply is final.
TOOL_ERROR_MARK = "no structured result in the reply"
#: Attempts for a repeated worker call before the error surfaces.
RETRY_ATTEMPTS = 3
#: Seconds before the second attempt; doubled for each one after.
RETRY_BASE_DELAY = 1.0


class ToolClient(Protocol):
    """What ``BoardClient`` needs from the toolkit client."""

    last_error: str

    def connect(self) -> bool:
        """Perform the MCP handshake; False with ``last_error`` set on failure."""

    def call(
        self, name: str, arguments: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Call a tool and return its reply body, raising when there is none."""


class BoardConnectionError(ConnectionError):
    """The MCP handshake with the Marcus server failed; the message says why."""


class BoardClient:
    """
    The asynchronous board client the seeder, workers and exporter share.

    Parameters
    ----------
    client : ToolClient
        A connected ``MarcusMCPClient``, or a stand-in in tests.
    """

    def __init__(self, client: ToolClient) -> None:
        self.client = client

    async def call(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Call one tool once and return its reply body.

        Parameters
        ----------
        name : str
            The tool name.
        arguments : Dict[str, Any]
            The tool arguments.

        Returns
        -------
        Dict[str, Any]
            The reply body Marcus returned.

        Raises
        ------
        MarcusClientError
            When the call produced no readable reply; the message names the
            tool and the reason.
        """
        try:
            return await asyncio.to_thread(self.client.call, name, arguments)
        except http.client.HTTPException as error:
            raise MarcusClientError(
                f"{name}: reply cut off in transport ({type(error).__name__})"
            ) from error

    async def _call_with_retry(
        self, name: str, arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call a repeated worker tool, retrying a failure in transport only."""
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            try:
                return await self.call(name, arguments)
            except MarcusClientError as error:
                if attempt == RETRY_ATTEMPTS or TOOL_ERROR_MARK in str(error):
                    raise
                delay = RETRY_BASE_DELAY * 2 ** (attempt - 1)
                print(
                    f"{name} failed (attempt {attempt}/{RETRY_ATTEMPTS}),"
                    f" retrying in {delay:.0f}s: {error}"
                )
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    async def register_agent(
        self,
        agent_id: str,
        name: str,
        role: str,
        skills: List[str],
        project_id: str,
        vendor: str,
        principal: str,
    ) -> Dict[str, Any]:
        """
        Register a worker with its project, vendor and principal.

        Parameters
        ----------
        agent_id : str
            The worker's id on the record.
        name : str
            Its display name.
        role : str
            The role label (finder, verifier).
        skills : List[str]
            Its skills.
        project_id : str
            The registry project id; Marcus offers work only within it.
        vendor : str
            The declared vendor; eligibility keys on it.
        principal : str
            ``agent`` or ``human``; approvals are offered only to a human.

        Returns
        -------
        Dict[str, Any]
            The reply body.
        """
        return await self.call(
            "register_agent",
            {
                "agent_id": agent_id,
                "name": name,
                "role": role,
                "skills": skills,
                "project_id": project_id,
                "vendor": vendor,
                "principal": principal,
            },
        )

    async def request_next_task(self, agent_id: str) -> Dict[str, Any]:
        """
        Ask the board for work.

        Parameters
        ----------
        agent_id : str
            The registered worker.

        Returns
        -------
        Dict[str, Any]
            The reply body: ``task`` when one was offered, otherwise
            ``retry_after_seconds``.
        """
        return await self._call_with_retry("request_next_task", {"agent_id": agent_id})

    async def report_task_progress(
        self,
        agent_id: str,
        task_id: str,
        status: str,
        progress: int,
        message: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Report on a held task, with typed evidence when it closes.

        Parameters
        ----------
        agent_id : str
            The worker holding the task.
        task_id : str
            The task.
        status : str
            ``in_progress``, ``completed`` or ``blocked``.
        progress : int
            Percent done.
        message : str
            What was done.
        evidence : Optional[Dict[str, Any]]
            The payload the task type's evidence schema requires; omitted from
            the call when None.

        Returns
        -------
        Dict[str, Any]
            The reply body; ``success`` is False when the board refused it.
        """
        arguments: Dict[str, Any] = {
            "agent_id": agent_id,
            "task_id": task_id,
            "status": status,
            "progress": progress,
            "message": message,
        }
        if evidence is not None:
            arguments["evidence"] = evidence
        return await self._call_with_retry("report_task_progress", arguments)

    async def report_blocker(
        self,
        agent_id: str,
        task_id: str,
        blocker_description: str,
        severity: str = "medium",
    ) -> Dict[str, Any]:
        """
        Report that a held task cannot be completed.

        Parameters
        ----------
        agent_id : str
            The worker holding the task.
        task_id : str
            The task.
        blocker_description : str
            Why.
        severity : str
            ``low``, ``medium`` or ``high``.

        Returns
        -------
        Dict[str, Any]
            The reply body.
        """
        return await self._call_with_retry(
            "report_blocker",
            {
                "agent_id": agent_id,
                "task_id": task_id,
                "blocker_description": blocker_description,
                "severity": severity,
            },
        )


@asynccontextmanager
async def open_board(
    url: str,
    client: Optional[ToolClient] = None,
    timeout: float = REQUEST_TIMEOUT,
) -> AsyncIterator[BoardClient]:
    """
    Connect to a Marcus server and yield a board client.

    Parameters
    ----------
    url : str
        The server's MCP HTTP endpoint, for example
        ``http://127.0.0.1:4777/mcp``.
    client : Optional[ToolClient]
        A client to use instead of a new ``MarcusMCPClient``; for tests.
    timeout : float
        Seconds each request may take.

    Yields
    ------
    BoardClient
        The connected client.

    Raises
    ------
    BoardConnectionError
        When the handshake fails; the message carries the toolkit's reason.
    """
    tool_client: ToolClient = (
        client if client is not None else MarcusMCPClient(url, timeout=timeout)
    )
    connected = await asyncio.to_thread(tool_client.connect)
    if not connected:
        raise BoardConnectionError(
            f"could not connect to Marcus at {url}: {tool_client.last_error}"
        )
    yield BoardClient(tool_client)


__all__ = [
    "BoardClient",
    "BoardConnectionError",
    "MarcusClientError",
    "ToolClient",
    "open_board",
]
