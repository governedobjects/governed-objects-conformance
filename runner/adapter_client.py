# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Generic subprocess client for conformance adapters.

The runner knows nothing about how an adapter is built or which implementation it
exercises: it starts the given command line, speaks NDJSON over stdin/stdout and
reads the adapter's self-declaration from its ``capabilities`` response.

Every message an adapter sends goes through this module: it is read within fixed limits,
parsed strictly and checked as an answer to the request just sent. ``--verify-bundle``
applies the same check (``envelope_problem``) to the recorded responses."""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

# Seconds an adapter has to answer one request. The first response (capabilities) gets the
# longer startup timeout because an adapter may have to build or load before it can answer.
DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_STARTUP_TIMEOUT = 300.0
# Limits on what an adapter may send. Exceeding one is a protocol error.
MAX_RESPONSE_LINE_BYTES = 1024 * 1024  # one response line, without its newline
MAX_RUN_RESPONSE_BYTES = 8 * 1024 * 1024  # all response lines of a run, restarts included
MAX_STDERR_BYTES = 16 * 1024 * 1024  # standard error of one adapter process
MAX_RESPONSE_DEPTH = 64  # nesting of arrays and objects in a response, the response itself included
MAX_INTEGER_BITS = 64  # magnitude of an integer in a response
# How much of the end of standard error is kept for diagnostics.
STDERR_TAIL_BYTES = 64 * 1024
# Response lines read ahead of the runner; further output waits in the pipe.
_QUEUED_LINES = 2
# Seconds an adapter has to exit after its standard input closes.
_EXIT_TIMEOUT = 30.0
# The normalized outcomes of protocol/protocol.schema.json.
OUTCOMES = (
    "ACCEPTED",
    "AUTHORIZATION_DENIED",
    "SEMANTICALLY_INVALID",
    "CONFLICT",
    "REFUSED",
    "UNMAPPABLE",
    "UNCLASSIFIED",
)
# Starts every protocol-error message; the results bundle recognizes it in scenario notes.
PROTOCOL_ERROR = "adapter protocol error"


class AdapterError(RuntimeError):
    pass


class AdapterTimeout(AdapterError):
    """The adapter did not answer within the timeout; its process was terminated."""


class SetupFailed(AdapterError):
    """The adapter answered a reset or a fixture definition with anything but success."""


class CapabilitiesRefused(AdapterError):
    """The adapter answered ``capabilities`` with ``ok`` false, which stops the run."""


class AdapterProtocolError(AdapterError):
    """A response was not a well-formed answer to the request just sent; the process was
    terminated, because nothing further it wrote could be attributed safely."""


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse_response(line: bytes) -> Any:
    """The JSON value of one response line. Raises ValueError for anything that is not UTF-8
    JSON: ``NaN`` and infinities, unpaired surrogates, numbers too long to read and nesting
    too deep to parse included."""
    try:
        value = json.loads(line.decode("utf-8"), parse_constant=_refuse_constant)
        if _too_deep(value):
            raise ValueError(f"arrays and objects nest deeper than {MAX_RESPONSE_DEPTH}")
        _require_json_text(value)
    except RecursionError:
        raise ValueError(f"arrays and objects nest deeper than {MAX_RESPONSE_DEPTH}") from None
    return value


def _require_json_text(value: Any) -> None:
    """Raise ValueError if ``value`` cannot be written back as UTF-8 JSON: an unpaired
    surrogate, or a number that overflowed to infinity."""
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _too_deep(value: Any) -> bool:
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if not isinstance(item, (dict, list)):
            continue
        if depth > MAX_RESPONSE_DEPTH:
            return True
        pending.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))
    return False


def capabilities_depth_problem(capabilities: Any) -> str | None:
    """Why a recorded declaration nests deeper than the response carrying it could have."""
    if _too_deep({"capabilities": capabilities}):
        return f"arrays and objects nest deeper than {MAX_RESPONSE_DEPTH} in the response that carried it"
    return None


def integer_problem(value: Any) -> str | None:
    """Why an integer in ``value`` is too large. (Chosen large integers can make every set of
    values the runner builds slow.)"""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, int) and item.bit_length() > MAX_INTEGER_BITS:
            return f"an integer is 2^{MAX_INTEGER_BITS} or more in magnitude"
    return None


def _object_list_problem(container: dict[str, Any], key: str, where: str) -> str | None:
    value = container.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        return f"the response field '{where}{key}' is not an array of objects"
    return None


def _observation_problem(response: dict[str, Any]) -> str | None:
    """Why the observer fields do not have the types of protocol/protocol.schema.json. A null
    or absent field is no observation."""
    view = response.get("semantic_view")
    if view is not None:
        if not isinstance(view, dict):
            return "the response field 'semantic_view' is not an object or null"
        if view.get("accepted_state") is not None and not isinstance(view["accepted_state"], dict):
            return "the response field 'semantic_view.accepted_state' is not an object"
        for key in ("relationships", "canonical_history_summary"):
            problem = _object_list_problem(view, key, "semantic_view.")
            if problem:
                return problem
    return _object_list_problem(response, "canonical_history", "")


def envelope_problem(response: Any, request_id: str) -> str | None:
    """Why ``response`` is not a well-formed answer to the request ``request_id``, or None."""
    if not isinstance(response, dict):
        return "the response is not a JSON object"
    if _too_deep(response):
        return f"arrays and objects nest deeper than {MAX_RESPONSE_DEPTH}"
    try:
        _require_json_text(response)
    except ValueError:
        return "the response holds text or a number that is not JSON text"
    problem = integer_problem(response)
    if problem:
        return problem
    echoed = response.get("id")
    if not isinstance(echoed, str) or echoed != request_id:
        return f"the response id {echoed!r:.80} does not echo the request id {request_id!r}"
    if not isinstance(response.get("ok"), bool):
        return "the response field 'ok' is not a boolean"
    # A request the adapter could not carry out (ok false) is an ADAPTER-ERROR whatever else it says.
    if response["ok"] and response.get("outcome") not in OUTCOMES:
        return f"the response outcome {response.get('outcome')!r:.80} is not a protocol outcome"
    return _observation_problem(response)


class _Output:
    """The two output streams of one adapter process, each read by its own thread within the
    limits above, so that a process can neither block on a full pipe nor grow the runner."""

    def __init__(self, proc: subprocess.Popen):
        self.lines: queue.Queue = queue.Queue(maxsize=_QUEUED_LINES)
        self.stderr_overflow = False
        self._tail = bytearray()
        self._lock = threading.Lock()
        self._abandoned = threading.Event()
        self._proc = proc
        self.stdout_thread = threading.Thread(target=self._pump_stdout, daemon=True)
        self.stderr_thread = threading.Thread(target=self._pump_stderr, daemon=True)
        self.stdout_thread.start()
        self.stderr_thread.start()

    def _put(self, item: Any) -> bool:
        while not self._abandoned.is_set():
            try:
                self.lines.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def _pump_stdout(self) -> None:
        # Queues each line as bytes, then None at the end of output. A line over the limit is
        # queued as the limit it broke, and nothing after it is read.
        stream = self._proc.stdout
        assert stream
        limit = MAX_RESPONSE_LINE_BYTES
        try:
            while True:
                line = stream.readline(limit + 1)
                if not line:
                    break
                if len(line) > limit and not line.endswith(b"\n"):
                    self._put(f"a response line is longer than {limit} bytes")
                    return
                if not self._put(line):
                    return
        except (OSError, ValueError):
            pass
        finally:
            _close(stream)
        self._put(None)

    def _pump_stderr(self) -> None:
        stream = self._proc.stderr
        assert stream
        total = 0
        try:
            while True:
                chunk = stream.read1(65536)
                if not chunk:
                    break
                total += len(chunk)
                with self._lock:
                    self._tail += chunk
                    del self._tail[:-STDERR_TAIL_BYTES]
                if total > MAX_STDERR_BYTES:
                    self.stderr_overflow = True
                    _kill(self._proc)
                    break
        except (OSError, ValueError):
            pass
        finally:
            _close(stream)

    def stderr_tail(self, limit: int) -> str:
        with self._lock:
            return bytes(self._tail).decode("utf-8", "replace")[-limit:]

    def abandon(self) -> None:
        self._abandoned.set()


def _close(stream: Any) -> None:
    try:
        if stream:
            stream.close()
    except (OSError, ValueError):
        pass


def _kill(proc: subprocess.Popen) -> None:
    """End the adapter and anything it started."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass


class AdapterClient:
    def __init__(
        self,
        name: str,
        command: list[str],
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    ):
        if not command:
            raise AdapterError("empty adapter command")
        self.name = name
        self.command = list(command)
        self.cwd = cwd
        self.env = env
        self.request_timeout = request_timeout
        self.startup_timeout = startup_timeout
        self._counter = 0
        self._received = 0
        self.capabilities: dict[str, Any] = {}
        self.protocol_errors: list[str] = []
        self._start()

    def _start(self) -> None:
        try:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cwd,
                env=self.env,
                start_new_session=(os.name == 'posix'),  # so a timeout can end the whole process group
            )
        except OSError as exc:
            raise AdapterError(f"cannot start adapter command {self.command!r}: {exc}") from exc
        self._output = _Output(self._proc)
        self._lines = self._output.lines
        self._first_response = True
        self._ended_by_runner = False
        self._stderr_reported = False

    @property
    def alive(self) -> bool:
        return self._proc.poll() is None

    def restart(self) -> None:
        """Terminate the adapter (if still running) and start it again. Used after a timeout
        so one hung request cannot stop the remaining scenarios from being reported."""
        self._terminate()
        self._start()

    def _terminate(self) -> None:
        self._ended_by_runner = True
        _kill(self._proc)
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        _close(self._proc.stdin)
        self._output.abandon()
        self._output.stderr_thread.join(timeout=5)

    def stderr_tail(self, limit: int = 2000) -> str:
        if not self.alive:
            self._output.stderr_thread.join(timeout=5)
        return self._output.stderr_tail(limit)

    def protocol_error(self, op: Any, problem: str) -> AdapterProtocolError:
        """Record a protocol error, end the process and return the exception to raise."""
        message = f"{PROTOCOL_ERROR} ({self.name}, {op!r}): {problem}; process terminated"
        self.protocol_errors.append(message)
        self._terminate()
        return AdapterProtocolError(message)

    def _check_stderr(self, op: Any) -> None:
        if self._output.stderr_overflow and not self._stderr_reported:
            self._stderr_reported = True
            raise self.protocol_error(op, f"the adapter wrote more than {MAX_STDERR_BYTES} bytes to standard error")

    def check_still_running(self) -> None:
        """Raise a protocol error if the adapter ended on its own since its last answer, or
        wrote more to standard error than allowed."""
        self._check_stderr("between requests")
        status = self._proc.poll()
        if status is not None and not self._ended_by_runner:
            raise self.protocol_error("between requests", f"the adapter exited mid-run (exit status {status})")

    def _gone(self, op: Any, how: str) -> AdapterError:
        stderr = self.stderr_tail()
        self._check_stderr(op)
        if self._first_response:  # it never answered: a failure to start
            self._terminate()
            return AdapterError(f"adapter {self.name} {how}; stderr: {stderr}")
        return self.protocol_error(op, f"the adapter exited mid-run or {how}; stderr: {stderr}")

    def _send(self, op: Any, data: bytes, timeout: float) -> None:
        """Write one request. An adapter that stops reading cannot hold the runner."""
        stalled = threading.Event()
        proc = self._proc

        def stop() -> None:
            stalled.set()
            _kill(proc)

        timer = threading.Timer(timeout, stop)
        timer.daemon = True
        timer.start()
        broken = False
        try:
            assert proc.stdin
            proc.stdin.write(data)
            proc.stdin.flush()
        except (OSError, ValueError):
            broken = True
        finally:
            timer.cancel()
        if stalled.is_set():
            self._terminate()
            raise AdapterTimeout(f"adapter {self.name} did not read {op!r} within {timeout:g} s; process terminated")
        if broken:
            raise self._gone(op, "closed stdin")

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._counter += 1
        payload = dict(payload)
        payload.setdefault("id", f"{self.name}-{self._counter}")
        op = payload.get("op")
        self._check_stderr(op)
        timeout = self.startup_timeout if self._first_response else self.request_timeout
        self._send(op, (json.dumps(payload) + "\n").encode("ascii"), timeout)
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            self._check_stderr(op)
            stderr = self.stderr_tail()
            self._terminate()
            raise AdapterTimeout(
                f"adapter {self.name} did not answer {op!r} within {timeout:g} s; "
                f"process terminated; stderr: {stderr}"
            ) from None
        if line is None:
            raise self._gone(op, "closed stdout")
        if isinstance(line, str):  # a limit the line broke
            raise self.protocol_error(op, line)
        self._first_response = False
        self._received += len(line)
        if self._received > MAX_RUN_RESPONSE_BYTES:
            raise self.protocol_error(op, f"the responses of this run exceed {MAX_RUN_RESPONSE_BYTES} bytes")
        try:
            response = parse_response(line)
        except ValueError as exc:
            raise self.protocol_error(op, f"non-JSON line {line[:200]!r} ({str(exc)[:200]})") from exc
        problem = envelope_problem(response, payload["id"])
        if problem:
            raise self.protocol_error(op, problem)
        return response

    def finish(self) -> None:
        """End the run: close the adapter's input and read its output to the end. Anything
        written after the answer to the last request is a protocol error."""
        if self._ended_by_runner:
            return
        _close(self._proc.stdin)
        deadline = time.monotonic() + _EXIT_TIMEOUT
        extra: Any = None
        while extra is None:
            try:
                item = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if item is None:
                break
            extra = item
        if extra is None:
            try:
                self._proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            self._output.stderr_thread.join(timeout=5)
        self._check_stderr("end of run")
        if extra is not None:
            shown = extra if isinstance(extra, str) else f"{extra[:200]!r}"
            raise self.protocol_error("end of run", f"output after the answer to the last request: {shown}")
        self._terminate()

    def close(self) -> None:
        """Make sure the process has ended (``finish`` is the checked way to end a run)."""
        self._terminate()

    def read_capabilities(self) -> dict[str, Any]:
        resp = self.request({"op": "capabilities"})
        if not resp["ok"]:
            raise CapabilitiesRefused(f"adapter {self.name} could not declare its capabilities: {resp.get('error')}")
        capabilities = resp.get("capabilities") or {}
        if not isinstance(capabilities, dict):
            raise self.protocol_error("capabilities", "the response field 'capabilities' is not an object")
        return capabilities

    def reset(self) -> None:
        resp = self.request({"op": "reset"})
        if not resp["ok"] or resp.get("outcome") != "ACCEPTED":
            raise SetupFailed(
                f"adapter {self.name} could not reset: "
                f"ok {resp['ok']}, outcome {resp.get('outcome')!r:.40}, error {resp.get('error')}"
            )

    def define_fixtures(self, fixtures: dict[str, Any], fixtures_sha256: str) -> None:
        """Send the suite-owned fixture definitions. The adapter must accept them and echo
        their digest."""
        resp = self.request({"op": "define_fixture_types", "fixtures": fixtures, "fixtures_sha256": fixtures_sha256})
        if not resp["ok"] or resp.get("outcome") != "ACCEPTED":
            raise SetupFailed(
                f"adapter {self.name} did not accept the suite fixture definitions: "
                f"ok {resp['ok']}, outcome {resp.get('outcome')!r:.40}, error {resp.get('error')}"
            )
        if resp.get("fixtures_sha256") != fixtures_sha256:
            raise SetupFailed(
                "adapter did not acknowledge the suite fixture definitions (define_fixture_types must echo "
                f"fixtures_sha256 {fixtures_sha256}; got {resp.get('fixtures_sha256')!r:.80})"
            )
