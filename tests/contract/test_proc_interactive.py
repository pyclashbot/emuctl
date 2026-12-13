"""Contract tests for `ProcessExecutor.spawn_interactive` / `InteractiveProcess`."""

from __future__ import annotations

import asyncio
import sys
import time

import pytest

from emuctl._proc import ProcessExecutor
from emuctl.errors import InvalidArgumentError, OperationTimeoutError

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fixtures")


def test_write_and_read_until_token() -> None:
    async def scenario() -> bytes:
        executor = ProcessExecutor()
        handle = await executor.spawn_interactive(["/bin/sh"], operation="test")
        try:
            await handle.write(b"echo hi; printf 'done\\n'\n", timeout=2)
            return await handle.read_until(b"done\n", timeout=2)
        finally:
            await handle.close()
            await executor.close()

    assert asyncio.run(scenario()) == b"hi\n"


def test_read_exactly_keeps_binary_boundaries() -> None:
    async def scenario() -> bytes:
        executor = ProcessExecutor()
        handle = await executor.spawn_interactive(["/bin/sh"], operation="test")
        try:
            # 0x00..0xff, then the read boundary we ask for.
            await handle.write(b"printf '\\000\\001\\177\\377'\n", timeout=2)
            return await handle.read_exactly(4, timeout=2)
        finally:
            await handle.close()
            await executor.close()

    assert asyncio.run(scenario()) == b"\x00\x01\x7f\xff"


def test_read_timeout_is_typed_and_keeps_the_handle_usable() -> None:
    async def scenario() -> tuple[OperationTimeoutError, bytes]:
        executor = ProcessExecutor()
        handle = await executor.spawn_interactive(["/bin/sh"], operation="test")
        try:
            await handle.write(b"sleep 0.3; printf 'late\\n'\n", timeout=2)
            with pytest.raises(OperationTimeoutError) as excinfo:
                await handle.read_until(b"late\n", timeout=0.05)
            # The child kept running; the buffered reader still sees the output.
            return excinfo.value, await handle.read_until(b"late\n", timeout=2)
        finally:
            await handle.close()
            await executor.close()

    error, payload = asyncio.run(scenario())
    assert error.operation == "read"
    assert error.deadline is not None
    assert payload == b""


def test_eof_on_a_child_that_exits() -> None:
    async def scenario() -> bytes:
        executor = ProcessExecutor()
        handle = await executor.spawn_interactive(["/bin/sh", "-c", "printf bye"], operation="test")
        try:
            payload = await handle.read_exactly(3, timeout=2)
            with pytest.raises(EOFError):
                await handle.read_exactly(1, timeout=2)
            return payload
        finally:
            await handle.close()
            await executor.close()

    assert asyncio.run(scenario()) == b"bye"


def test_close_is_idempotent_and_reaps() -> None:
    async def scenario() -> float:
        executor = ProcessExecutor()
        handle = await executor.spawn_interactive(["/bin/sh", "-c", "sleep 30"], operation="test")
        started = time.monotonic()
        await handle.close()
        await handle.close()
        assert not handle.alive
        await executor.close()
        return time.monotonic() - started

    assert asyncio.run(scenario()) < 5.0


def test_executor_close_sweeps_interactive_children() -> None:
    async def scenario() -> bool:
        executor = ProcessExecutor()
        handle = await executor.spawn_interactive(["/bin/sh", "-c", "sleep 30"], operation="test")
        await executor.close()
        return handle.alive

    assert asyncio.run(scenario()) is False


def test_cancelled_read_marks_the_stream_desynchronized() -> None:
    async def scenario() -> None:
        executor = ProcessExecutor()
        handle = await executor.spawn_interactive(["/bin/sh"], operation="test")
        await handle.write(b"sleep 5; printf 'late\\n'\n", timeout=1)
        task = asyncio.ensure_future(handle.read_until(b"late\n", timeout=10))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert handle.desynced
        assert not handle.alive
        with pytest.raises(EOFError):
            await handle.read_exactly(1, timeout=1)
        await handle.close()
        await executor.close()

    asyncio.run(scenario())


def test_write_after_close_raises_eof() -> None:
    async def scenario() -> None:
        executor = ProcessExecutor()
        handle = await executor.spawn_interactive(["/bin/sh"], operation="test")
        await handle.close()
        with pytest.raises(EOFError):
            await handle.write(b"echo hi\n", timeout=1)
        await executor.close()

    asyncio.run(scenario())


def test_invalid_argv_rejected_before_spawn() -> None:
    async def scenario() -> None:
        executor = ProcessExecutor()
        with pytest.raises(InvalidArgumentError):
            await executor.spawn_interactive([], operation="test")
        await executor.close()

    asyncio.run(scenario())
