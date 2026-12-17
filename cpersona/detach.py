"""Starting a process outside the Windows job its parent runs in, where the job
allows it.

A client may run its MCP servers inside a job object, and such a job can end every
process in it when the client exits. The local service is therefore started with
``CREATE_BREAKAWAY_FROM_JOB``, so that it outlives the client that started it.

A job whose limits do not include ``JOB_OBJECT_LIMIT_BREAKAWAY_OK`` refuses that
request: process creation fails with ``ERROR_ACCESS_DENIED`` and nothing starts.
Measured on Windows 11 in December 2026, the jobs that Claude Code, Claude Desktop
and the Codex app run their MCP servers in all allow breaking away, while the job
of a Task Scheduler task does not. A relay run from such a job could not start the
service at all. Starting it inside the job instead means it stops when the job
closes; the next use then finds no service and starts one again.

Only the standard library is imported here: the service's launcher is a separate,
short-lived Python that imports this module, and the relay's other modules take
noticeably longer to import.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

CREATE_BREAKAWAY_FROM_JOB = 0x01000000
ERROR_ACCESS_DENIED = 5

T = TypeVar("T")


def start_outside_job(start: Callable[[int], T], flags: int) -> tuple[T, bool]:
    """Call ``start`` with ``flags`` plus ``CREATE_BREAKAWAY_FROM_JOB``. If the job
    refuses to let the process leave, call it again with that flag removed, so the
    process starts inside the job.

    Returns what ``start`` returned and whether the process left the job. Any other
    error is raised as it is: only the refusal to leave is retried.
    """
    try:
        return start(flags | CREATE_BREAKAWAY_FROM_JOB), True
    except OSError as e:
        if getattr(e, "winerror", None) != ERROR_ACCESS_DENIED:
            raise
    return start(flags & ~CREATE_BREAKAWAY_FROM_JOB), False
