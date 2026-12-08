from __future__ import annotations

import asyncio
import functools
import logging
import os
import subprocess
import sys
import time
from asyncio.subprocess import DEVNULL, PIPE
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol

from emuctl.errors import InvalidArgumentError, OperationTimeoutError
from emuctl.log import sanitize
from emuctl.timing import DEFAULT, QUERY_TIMEOUT, TimeoutParam, resolve_timeout

__all__ = ["InteractiveProcess", "ProcessExecutor", "ProcessResult", "run_process"]

logger = logging.getLogger(__name__)

_TERMINATE_GRACE_S = 2.0
_STDERR_TAIL_BYTES = 4096


@dataclass(frozen=True, slots=True)
class ProcessResult:
    stdout: bytes
    stderr: bytes
    returncode: int


class _ProcessHandle(Protocol):
    @property
    def pid(self) -> int | None: ...

    @property
    def returncode(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]: ...


class _InteractiveHandle(_ProcessHandle, Protocol):
    stdin: asyncio.StreamWriter | None
    stdout: asyncio.StreamReader | None
    stderr: asyncio.StreamReader | None


_SpawnFn = Callable[[Sequence[str]], Awaitable[_ProcessHandle]]
_SpawnInteractiveFn = Callable[[Sequence[str]], Awaitable[_InteractiveHandle]]


def _creationflags() -> int:
    if sys.platform == "win32":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return int(flag)
    return 0


async def _default_spawn(argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> _ProcessHandle:
    return await asyncio.create_subprocess_exec(
        *argv,
        stdout=PIPE,
        stderr=PIPE,
        stdin=DEVNULL,
        env=env,
        creationflags=_creationflags(),
    )


async def _default_spawn_interactive(
    argv: Sequence[str], *, env: Mapping[str, str] | None = None
) -> _InteractiveHandle:
    return await asyncio.create_subprocess_exec(
        *argv,
        stdout=PIPE,
        stderr=PIPE,
        stdin=PIPE,
        env=env,
        creationflags=_creationflags(),
    )


async def _default_spawn_detached(
    argv: Sequence[str], *, env: Mapping[str, str] | None = None
) -> _ProcessHandle:
    return await asyncio.create_subprocess_exec(
        *argv,
        stdout=DEVNULL,
        stderr=DEVNULL,
        stdin=DEVNULL,
        env=env,
        creationflags=_creationflags(),
    )


def _validate_argv(argv: Sequence[str]) -> list[str]:
    if isinstance(argv, str) or not isinstance(argv, Sequence):
        raise InvalidArgumentError(
            parameter="argv",
            constraint="must be a sequence of program arguments, never a command string",
        )
    args = list(argv)
    if not args:
        raise InvalidArgumentError(parameter="argv", constraint="must be non-empty")
    for element in args:
        if not isinstance(element, str):
            raise InvalidArgumentError(
                parameter="argv",
                constraint="every argv element must be str (argv-only; never shell)",
            )
    return args


def _validate_env(env: Mapping[str, str] | None) -> dict[str, str] | None:
    if env is None:
        return None
    if not isinstance(env, Mapping):
        raise InvalidArgumentError(
            parameter="env",
            constraint="must be a mapping of str to str, or None",
        )
    overlay: dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(key, str) or not key or "=" in key or "\x00" in key:
            raise InvalidArgumentError(
                parameter="env",
                constraint="every key must be a non-empty str with no '=' or NUL",
            )
        if not isinstance(value, str) or "\x00" in value:
            raise InvalidArgumentError(
                parameter="env",
                constraint="every value must be a str with no NUL",
            )
        overlay[key] = value
    return overlay


async def _reap(proc: _ProcessHandle) -> None:
    """Bounded terminate -> kill cleanup shared by one-shot and interactive children."""
    with suppress(ProcessLookupError, OSError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), _TERMINATE_GRACE_S)
        return
    except Exception:
        logger.debug("proc reap timed out; escalating to kill")
    with suppress(ProcessLookupError, OSError):
        proc.kill()
    with suppress(Exception):
        await asyncio.wait_for(proc.wait(), _TERMINATE_GRACE_S)


async def _drain_stderr(stream: asyncio.StreamReader | None, sink: bytearray) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                return
            sink.extend(chunk)
            if len(sink) > _STDERR_TAIL_BYTES:
                del sink[: len(sink) - _STDERR_TAIL_BYTES]
    except (asyncio.CancelledError, Exception):
        return


class InteractiveProcess:
    """A long-lived child whose stdin/stdout are a byte stream, not one RPC.

    Used by `FastAdbSession` to keep one `adb shell` (and one direct-touch
    `cat > /dev/input/eventN`) alive across operations. Reads are byte-exact
    and token-framed; writes are raw. `EOFError`/`BrokenPipeError` mean the
    channel died and must be converted to `DeviceStateError` by the caller —
    this seam deliberately does not know the device serial.
    """

    def __init__(
        self,
        proc: _InteractiveHandle,
        *,
        argv: Sequence[str],
        operation: str,
        on_close: Callable[[InteractiveProcess], None] | None = None,
    ) -> None:
        self._proc = proc
        self._argv = list(argv)
        self._operation = operation
        self._on_close = on_close
        self._buffer = bytearray()
        self._stderr_tail = bytearray()
        self._closed = False
        self._desynced = False
        self._stderr_task = asyncio.get_running_loop().create_task(
            _drain_stderr(proc.stderr, self._stderr_tail)
        )

    @property
    def argv(self) -> tuple[str, ...]:
        return tuple(self._argv)

    @property
    def pid(self) -> int | None:
        return self._proc.pid

    @property
    def alive(self) -> bool:
        return not self._closed and not self._desynced and self._proc.returncode is None

    @property
    def desynced(self) -> bool:
        return self._desynced

    @property
    def stderr_tail(self) -> bytes:
        return bytes(self._stderr_tail)

    @property
    def buffered(self) -> int:
        return len(self._buffer)

    @staticmethod
    def _deadline(timeout: float | None) -> float | None:
        return None if timeout is None else time.monotonic() + float(timeout)

    async def _fill(self, *, deadline: float | None, start: float, operation: str) -> None:
        stdout = self._proc.stdout
        if stdout is None:
            raise EOFError(f"{operation}: interactive child has no stdout")
        remaining: float | None = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OperationTimeoutError(
                    operation=operation,
                    deadline=deadline,
                    elapsed=time.monotonic() - start,
                )
        if remaining is None:
            try:
                chunk = await stdout.read(65536)
            except asyncio.CancelledError:
                self._desynced = True
                raise
        else:
            try:
                chunk = await asyncio.wait_for(stdout.read(65536), remaining)
            except TimeoutError:
                raise OperationTimeoutError(
                    operation=operation,
                    deadline=deadline,
                    elapsed=time.monotonic() - start,
                ) from None
            except asyncio.CancelledError:
                self._desynced = True
                raise
        if not chunk:
            raise EOFError(f"{operation}: interactive child closed stdout")
        self._buffer.extend(chunk)

    async def write(self, data: bytes, *, timeout: float | None = None, operation: str = "write") -> None:
        if self._closed or self._desynced:
            raise EOFError("interactive child already closed")
        stdin = self._proc.stdin
        if stdin is None:
            raise EOFError("interactive child has no stdin")
        start = time.monotonic()
        deadline = self._deadline(timeout)
        try:
            stdin.write(data)
            if self._proc.returncode is not None:
                raise BrokenPipeError("interactive child already exited")
            if deadline is None:
                await stdin.drain()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OperationTimeoutError(
                        operation=operation,
                        deadline=deadline,
                        elapsed=time.monotonic() - start,
                    )
                await asyncio.wait_for(stdin.drain(), remaining)
        except (BrokenPipeError, ConnectionResetError):
            raise
        except asyncio.CancelledError:
            self._desynced = True
            raise
        except TimeoutError:
            # The bytes may still be queued in the transport; the stream is not
            # safe to reuse for framed reads.
            self._desynced = True
            raise OperationTimeoutError(
                operation=operation,
                deadline=deadline,
                elapsed=time.monotonic() - start,
            ) from None
        except OSError as exc:
            raise BrokenPipeError(str(exc)) from exc

    async def read_exactly(self, size: int, *, timeout: float | None = None, operation: str = "read") -> bytes:
        if size < 0:
            raise InvalidArgumentError(parameter="size", constraint="must be >= 0")
        if self._desynced:
            raise EOFError(f"{operation}: interactive stream is desynchronized")
        start = time.monotonic()
        deadline = self._deadline(timeout)
        while len(self._buffer) < size:
            await self._fill(deadline=deadline, start=start, operation=operation)
        out = bytes(self._buffer[:size])
        del self._buffer[:size]
        return out

    async def read_until(self, token: bytes, *, timeout: float | None = None, operation: str = "read") -> bytes:
        if not token:
            raise InvalidArgumentError(parameter="token", constraint="must be non-empty")
        if self._desynced:
            raise EOFError(f"{operation}: interactive stream is desynchronized")
        start = time.monotonic()
        deadline = self._deadline(timeout)
        while True:
            index = self._buffer.find(token)
            if index >= 0:
                out = bytes(self._buffer[:index])
                del self._buffer[: index + len(token)]
                return out
            await self._fill(deadline=deadline, start=start, operation=operation)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        stdin = self._proc.stdin
        if stdin is not None:
            with suppress(Exception):
                stdin.close()
        await _reap(self._proc)
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._stderr_task
        if self._on_close is not None:
            self._on_close(self)
        logger.debug(
            "interactive closed op=%s pid=%s rc=%s",
            sanitize(self._operation),
            self._proc.pid,
            self._proc.returncode,
        )


class ProcessExecutor:
    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        _spawn: _SpawnFn | None = None,
        _spawn_interactive: _SpawnInteractiveFn | None = None,
    ) -> None:
        self._env = _validate_env(env)
        if _spawn is not None:
            self._spawn_fn: _SpawnFn = _spawn
            self._spawn_detached_fn: _SpawnFn = _spawn
        else:
            merged = None if self._env is None else {**os.environ, **self._env}
            self._spawn_fn = functools.partial(_default_spawn, env=merged)
            self._spawn_detached_fn = functools.partial(_default_spawn_detached, env=merged)
        if _spawn_interactive is not None:
            self._spawn_interactive_fn: _SpawnInteractiveFn = _spawn_interactive
        else:
            merged = None if self._env is None else {**os.environ, **self._env}
            self._spawn_interactive_fn = functools.partial(_default_spawn_interactive, env=merged)
        self._live: set[_ProcessHandle] = set()
        self._interactive: set[InteractiveProcess] = set()

    @property
    def env(self) -> Mapping[str, str] | None:
        """Per-instance environment overlay, or ``None`` when the child inherits."""
        return self._env

    def _track(self, proc: _ProcessHandle) -> None:
        self._live.add(proc)

    def _untrack(self, proc: _ProcessHandle) -> None:
        self._live.discard(proc)

    async def _abandon(self, proc: _ProcessHandle) -> None:
        await _reap(proc)

    async def run(
        self, argv: Sequence[str], *, operation: str, timeout: TimeoutParam = DEFAULT
    ) -> ProcessResult:
        args = _validate_argv(argv)
        budget = resolve_timeout(timeout, QUERY_TIMEOUT, operation=operation)
        logger.debug("proc run op=%s argv=%s", sanitize(operation), [sanitize(a) for a in args])
        start = time.monotonic()
        deadline = start + budget if budget is not None else None
        proc: _ProcessHandle | None = None
        try:
            try:
                if budget is None:
                    proc = await self._spawn_fn(args)
                    self._track(proc)
                    stdout, stderr = await proc.communicate()
                else:

                    async def _spawn_and_communicate() -> tuple[bytes, bytes]:
                        nonlocal proc
                        spawned = await self._spawn_fn(args)
                        proc = spawned
                        self._track(spawned)
                        return await spawned.communicate()

                    stdout, stderr = await asyncio.wait_for(_spawn_and_communicate(), budget)
            except TimeoutError:
                elapsed = time.monotonic() - start
                if proc is not None:
                    logger.debug("proc abandon op=%s", sanitize(operation))
                    await self._abandon(proc)
                raise OperationTimeoutError(operation=operation, deadline=deadline, elapsed=elapsed) from None
            except asyncio.CancelledError:
                if proc is not None:
                    logger.debug("proc abandon op=%s", sanitize(operation))
                    await asyncio.shield(self._abandon(proc))
                raise
            assert proc is not None
            returncode = proc.returncode
            if returncode is None:
                returncode = await proc.wait()
            logger.debug(
                "proc done op=%s rc=%d out=%dB err=%dB",
                sanitize(operation),
                returncode,
                len(stdout),
                len(stderr),
            )
            return ProcessResult(stdout=stdout, stderr=stderr, returncode=returncode)
        finally:
            if proc is not None:
                self._untrack(proc)

    async def spawn_detached(self, argv: Sequence[str], *, operation: str = "spawn_detached") -> _ProcessHandle:
        args = _validate_argv(argv)
        logger.debug(
            "proc spawn-detached op=%s argv=%s",
            sanitize(operation),
            [sanitize(a) for a in args],
        )
        return await self._spawn_detached_fn(args)

    async def spawn_interactive(
        self, argv: Sequence[str], *, operation: str = "interactive"
    ) -> InteractiveProcess:
        """Spawn a long-lived child with piped stdin/stdout (closed by `close()`)."""
        args = _validate_argv(argv)
        logger.debug(
            "proc spawn-interactive op=%s argv=%s",
            sanitize(operation),
            [sanitize(a) for a in args],
        )
        proc = await self._spawn_interactive_fn(args)
        self._track(proc)

        def _forget(closed: InteractiveProcess) -> None:
            self._interactive.discard(closed)
            self._untrack(proc)

        handle = InteractiveProcess(
            proc,
            argv=args,
            operation=operation,
            on_close=_forget,
        )
        self._interactive.add(handle)
        return handle

    async def close(self) -> None:
        for handle in list(self._interactive):
            await handle.close()
        for proc in list(self._live):
            await self._abandon(proc)
            self._untrack(proc)


async def run_process(
    argv: Sequence[str],
    *,
    operation: str,
    timeout: TimeoutParam = DEFAULT,
    env: Mapping[str, str] | None = None,
) -> ProcessResult:
    executor = ProcessExecutor(env=env)
    try:
        return await executor.run(argv, operation=operation, timeout=timeout)
    finally:
        await executor.close()
