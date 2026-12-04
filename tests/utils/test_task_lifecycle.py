"""Finished-task inspection used by the main watchdog loop."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.utils.task_lifecycle import finished_task_outcome, should_restart_task


class _NeverCalledTask:
    """Cancelled-task stand-in that fails the test if ``exception()`` is called."""

    def done(self) -> bool:
        return True

    def cancelled(self) -> bool:
        return True

    def exception(self) -> BaseException | None:
        raise AssertionError('exception() must not be called on a cancelled task')


def test_running_task_has_no_outcome():
    async def scenario():
        task = asyncio.create_task(asyncio.sleep(3600))
        try:
            assert finished_task_outcome(task) is None
            assert should_restart_task(task, enabled=True) is False
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_clean_exit_is_reported_and_restartable():
    async def scenario():
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        outcome = finished_task_outcome(task)
        assert outcome is not None
        assert outcome.cancelled is False
        assert outcome.error is None
        assert should_restart_task(task, enabled=True) is True
        assert should_restart_task(task, enabled=False) is False

    asyncio.run(scenario())


def test_error_is_reported_and_restartable():
    async def scenario():
        async def boom() -> None:
            raise RuntimeError('boom')

        task = asyncio.create_task(boom())
        with pytest.raises(RuntimeError):
            await task
        outcome = finished_task_outcome(task)
        assert outcome is not None
        assert outcome.cancelled is False
        assert isinstance(outcome.error, RuntimeError)
        assert should_restart_task(task, enabled=True) is True

    asyncio.run(scenario())


def test_cancelled_task_never_calls_exception():
    task: Any = _NeverCalledTask()

    outcome = finished_task_outcome(task)

    assert outcome is not None
    assert outcome.cancelled is True
    assert outcome.error is None
    assert should_restart_task(task, enabled=True) is True
