"""Helpers for inspecting finished asyncio tasks in the main watchdog loop."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class FinishedTaskOutcome:
    """How a done task ended, without ever calling ``exception()`` on a cancelled task."""

    cancelled: bool
    error: BaseException | None


def finished_task_outcome(task: asyncio.Task[Any] | None) -> FinishedTaskOutcome | None:
    """Return the task outcome when it is done, otherwise ``None``.

    ``asyncio.Task.exception()`` raises ``CancelledError`` for a cancelled
    task, so cancellation has to be checked first.
    """
    if task is None or not task.done():
        return None
    if task.cancelled():
        return FinishedTaskOutcome(cancelled=True, error=None)
    return FinishedTaskOutcome(cancelled=False, error=task.exception())


def should_restart_task(task: asyncio.Task[Any] | None, *, enabled: bool) -> bool:
    """A finished background task is restarted whenever its feature is enabled.

    Both a crash and a clean exit end the loop; the feature being enabled means
    it should be running again. Shutdown is handled by the caller's main loop
    already having exited, not by disabling the feature.
    """
    return enabled and task is not None and task.done()
