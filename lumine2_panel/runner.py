"""Runs one child process at a time (the client, or its installer) and follows its output."""

from collections import deque
from http import HTTPStatus
import os
import re
import signal
import subprocess
import sys
import threading
import time

from lumine2_panel import desktop
from lumine2_panel.client import utf8_environment

LOG_LINES = 2000
STEP_HISTORY = 200
STOP_GRACE_SECONDS = 10  # for the client to release its inputs once asked to stop
TERMINATE_GRACE_SECONDS = 5
# The line the client prints for every step:
# "[<time>] Step: <n>, reasoning=<bool>, status=<s>, Thought: <text>, Action: <a>[, Error: <e>]"
STEP_LINE = re.compile(r"^\[(?P<time>[^\]]+)\] Step: (?P<step>\d+), reasoning=(?P<reasoning>\w+), "
                       r"status=(?P<status>[^,]*), Thought: (?P<rest>.*)$")


class PanelError(Exception):
    """A request the panel refuses.

    The page shows a translation looked up by `code` and filled with
    `details`; `message` is the English text for every other caller.
    """

    def __init__(self, code, message, status=HTTPStatus.BAD_REQUEST, **details):
        super().__init__(message)
        self.code, self.status, self.details = code, status, details


def own_process_group():
    """Popen options that keep Ctrl+C in the panel's terminal away from a child.

    The client must be stopped once, through Runner.stop(), and not be
    interrupted a second time while it releases its inputs.
    """
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def parse_step(line):
    """The fields of a step line, or None for any other line."""
    match = STEP_LINE.match(line)
    if match is None:
        return None
    thought, separator, action = match["rest"].rpartition(", Action: ")
    if not separator:
        thought, action = match["rest"], ""
    error = ""
    if ", Error: " in action:
        action, _, error = action.partition(", Error: ")
    return {"step": int(match["step"]), "time": match["time"],
            "reasoning": match["reasoning"] == "True", "status": match["status"].strip(),
            "thought": thought.strip(), "action": action.strip(), "error": error.strip()}


class Runner:
    """Runs one child process at a time and keeps the tail of its output.

    A client is asked to stop in the gentlest way it supports, so that it
    releases the keys and buttons it holds:

    - "stdin": its standard input is closed (clients with --stop-on-stdin-close);
      such a client also stops if the panel dies.
    - "interrupt": Ctrl+C on Linux; on Windows the client's stop hotkey
      (Ctrl+F12) is pressed, because a process without a console cannot be
      sent Ctrl+C.
    - "terminate": the process is ended (the installer).
    """

    def __init__(self, *, stop_grace=STOP_GRACE_SECONDS, terminate_grace=TERMINATE_GRACE_SECONDS):
        self._stop_grace, self._terminate_grace = stop_grace, terminate_grace
        self._lock = threading.Lock()
        self._lines = deque(maxlen=LOG_LINES)  # (index, text)
        self._steps = deque(maxlen=STEP_HISTORY)
        self._next_line = 0
        self._process = None
        self._reader = None
        self._stopping = False
        self._stop_mode = "terminate"
        self.run = 0  # counts started runs, so the page can tell them apart
        self.kind = None  # "client" or "install"
        self.label = None
        self.exit_code = None
        self.steps = 0
        self.message = ""
        self.started_at = self.ended_at = None

    def start(self, command, *, cwd, environment=None, kind="client", label=None,
              stop_mode="terminate"):
        if stop_mode not in ("stdin", "interrupt", "terminate"):
            raise ValueError(f"Unknown stop mode: {stop_mode}")
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                raise PanelError("busy", "A run is already in progress. Stop it first.",
                                 HTTPStatus.CONFLICT)
            process = subprocess.Popen(
                list(command), cwd=cwd,
                env=utf8_environment({**os.environ, **(environment or {})}),
                # With "stdin", the open pipe is what keeps the client running.
                stdin=subprocess.PIPE if stop_mode == "stdin" else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace", **own_process_group())
            reader = threading.Thread(target=self._read, args=(process,),
                                      name="child-output", daemon=True)
            try:
                reader.start()
            except BaseException:
                # Nothing would read its output or notice its end: do not leave it running.
                process.kill()
                process.wait()
                for stream in (process.stdin, process.stdout):
                    if stream is not None:
                        stream.close()
                raise
            self._process, self._stopping, self._reader = process, False, reader
            self._stop_mode = stop_mode
            self.run += 1
            self.kind, self.label = kind, label
            self.exit_code, self.steps, self.message = None, 0, ""
            self.started_at, self.ended_at = time.time(), None
            self._lines.clear()
            self._steps.clear()

    def _append(self, text):
        self._lines.append((self._next_line, text))
        self._next_line += 1
        step = parse_step(text)
        if step:
            self.steps = step["step"]
            self._steps.append(step)
        elif text.strip():
            self.message = text.strip()[:300]

    def _read(self, process):
        for line in process.stdout:
            with self._lock:
                if self._process is process:
                    self._append(line.rstrip("\r\n"))
        process.stdout.close()
        code = process.wait()
        with self._lock:
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            if self._process is process:  # not already replaced by a newer run
                self.exit_code, self.ended_at = code, time.time()

    def stop(self):
        """Ask the child to stop and release its inputs; force it only if it does not exit."""
        with self._lock:
            process = self._process
            if process is None or process.poll() is not None or self._stopping:
                return
            self._stopping = True
            mode = self._stop_mode
        try:
            if mode == "stdin":
                process.stdin.close()
            elif mode == "interrupt" and sys.platform == "win32":
                desktop.press_stop_hotkey()
            elif mode == "interrupt":
                process.send_signal(signal.SIGINT)
            else:
                process.terminate()
        except OSError:
            pass  # the child is already gone
        threading.Thread(target=self._force_stop, args=(process,), daemon=True).start()

    def _force_stop(self, process):
        # Last resort. On Linux the kernel releases every key of the client's
        # virtual device when the process ends; on Windows a key may stay held.
        for grace, force in ((self._stop_grace, process.terminate),
                             (self._terminate_grace, process.kill)):
            try:
                process.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                force()

    def status(self):
        process = self._process
        if process is None or process.poll() is not None:
            return "idle"
        return "stopping" if self._stopping else "running"

    def snapshot(self, after=0, after_step=0):
        """Status, the output lines numbered `after` or later, and the steps after `after_step`."""
        with self._lock:
            lines = [text for index, text in self._lines if index >= after]
            steps = [step for step in self._steps if step["step"] > after_step]
            return {"status": self.status(), "run": self.run, "kind": self.kind,
                    "label": self.label, "exit_code": self.exit_code, "steps": self.steps,
                    "message": self.message, "stopped_by_panel": self._stopping,
                    "started_at": self.started_at, "ended_at": self.ended_at,
                    "lines": lines, "next_line": self._next_line, "step_records": steps}

    def close(self):
        self.stop()
        process, reader = self._process, self._reader
        if process is not None:
            try:
                process.wait(timeout=self._stop_grace + self._terminate_grace + 5)
            except subprocess.TimeoutExpired:
                process.kill()
        if reader is not None:
            reader.join(timeout=2)
