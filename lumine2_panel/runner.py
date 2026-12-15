"""Runs one child process at a time (the client, or its installer) and follows its output."""

import base64
import binascii
from collections import OrderedDict, deque
from http import HTTPStatus
import json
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
SASH_THOUGHTS = 15
SASH_FRAMES = 120
SASH_VISIBLE_FRAMES = 24
SASH_IMAGE_LIMIT = 200
# The client prints this once, before the first record: "Execution log: <path>".
EXECUTION_LINE = re.compile(r"^Execution log: (.+)$")
# What the client prints when its run is paused or resumed. Ctrl+F11 in the game does
# that without the panel, so the pause button follows these lines.
PAUSED_LINE, RESUMED_LINE = "[Paused] Inputs released", "[Resumed] Focusing the game"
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


def _decode_jpeg(payload):
    """Decode the client's base64 JPEG, or return None for a missing/bad frame."""
    if not isinstance(payload, str) or not payload:
        return None
    text = payload.split(",", 1)[1] if payload.startswith("data:") else payload
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        return None


def _key_label(key):
    name = str(key)
    lower = name.lower()
    if lower in {"lmb", "rmb", "mmb"}:
        return {"lmb": "L-click", "rmb": "R-click", "mmb": "M-click"}[lower]
    if lower in {"shift", "lshift", "rshift"}:
        return {"shift": "Shift", "lshift": "L-Shift", "rshift": "R-Shift"}[lower]
    if lower in {"ctrl", "lctrl", "rctrl"}:
        return {"ctrl": "Ctrl", "lctrl": "L-Ctrl", "rctrl": "R-Ctrl"}[lower]
    if lower in {"alt", "lalt", "ralt"}:
        return {"alt": "Alt", "lalt": "L-Alt", "ralt": "R-Alt"}[lower]
    return name.upper() if len(name) == 1 else name[:1].upper() + name[1:]


def action_label(action):
    """A short label such as "R-click W" for the recent-frame strip."""
    if isinstance(action, str):
        return action.strip()[:48]
    if not isinstance(action, list):
        return ""
    labels = []
    dx = dy = wheel = 0
    for chunk in action:
        if not isinstance(chunk, (list, tuple)) or len(chunk) != 2:
            continue
        mouse, keys = chunk
        if isinstance(mouse, (list, tuple)):
            values = list(mouse) + [0, 0, 0]
            dx += values[0] if isinstance(values[0], (int, float)) else 0
            dy += values[1] if isinstance(values[1], (int, float)) else 0
            wheel += values[2] if isinstance(values[2], (int, float)) else 0
        if isinstance(keys, (list, tuple)):
            for key in keys:
                label = _key_label(key)
                if label and label not in labels:
                    labels.append(label)
    if labels:
        text = " ".join(labels[:6])
    elif wheel:
        text = f"Wheel {wheel:+d}"
    elif dx or dy:
        text = f"Mouse {dx:+d} {dy:+d}"
    else:
        text = "-"
    return text if len(text) <= 48 else text[:45] + "..."


class SashFeed:
    """Tail the execution JSONL and keep the data behind the SASH memory strip."""

    def __init__(self):
        self._lock = threading.Lock()
        self._path = None
        self._offset = 0
        self._tail = b""
        self._thoughts = deque(maxlen=SASH_THOUGHTS)
        self._frames = deque(maxlen=SASH_FRAMES)
        self._images = OrderedDict()
        self._next_image = 0
        self._latest_step = 0

    def reset(self):
        with self._lock:
            self._path = None
            self._offset = 0
            self._tail = b""
            self._thoughts.clear()
            self._frames.clear()
            self._images.clear()
            self._latest_step = 0

    def set_path(self, path):
        if not path:
            return
        with self._lock:
            if path == self._path:
                return
            self._path = path
            self._offset = 0
            self._tail = b""
            self._thoughts.clear()
            self._frames.clear()
            self._images.clear()
            self._latest_step = 0

    def poll(self):
        """Read new records from the execution log. Safe to call repeatedly."""
        with self._lock:
            path = self._path
        if not path:
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        with self._lock:
            if size < self._offset:
                self._offset = 0
                self._tail = b""
            if size == self._offset:
                return
            try:
                with open(path, "rb") as handle:
                    handle.seek(self._offset)
                    data = handle.read(min(size - self._offset, 4 * 1024 * 1024))
            except OSError:
                return
            self._offset += len(data)
            data = self._tail + data
            lines = data.split(b"\n")
            self._tail = lines.pop()
            for raw in lines:
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(record, dict):
                    self._add(record)

    def _add(self, record):
        step = record.get("step")
        if not isinstance(step, int) or isinstance(step, bool):
            return
        self._latest_step = max(self._latest_step, step)
        image = _decode_jpeg(record.get("processed_frame"))
        frame_id = None
        if image is not None:
            self._next_image += 1
            frame_id = self._next_image
            self._images[frame_id] = image
        thought = record.get("thought")
        if isinstance(thought, str) and thought.strip():
            text = thought.strip()
            if len(text) > 1200:
                text = text[:1197] + "..."
            self._thoughts.append({"step": step, "text": text, "frame": frame_id})
        self._frames.append({
            "step": step,
            "frame": frame_id,
            "action": action_label(record.get("action_string")),
        })
        keep = ({item["frame"] for item in self._thoughts} |
                {item["frame"] for item in self._frames})
        for key in list(self._images):
            if len(self._images) <= SASH_IMAGE_LIMIT:
                break
            if key not in keep:
                self._images.pop(key, None)

    def snapshot(self):
        with self._lock:
            return {
                "available": bool(self._path or self._thoughts or self._frames),
                "latest_step": self._latest_step,
                "thoughts": [dict(item) for item in self._thoughts],
                "frames": [dict(item) for item in list(self._frames)[-SASH_VISIBLE_FRAMES:]],
            }

    def frame(self, frame_id):
        with self._lock:
            return self._images.get(frame_id)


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
        self.sash = SashFeed()
        self._execution_path = None
        # Live commands (clients with --stdin-commands): whether this run takes
        # them, the instruction it started with, and what was last asked.
        self.commands = False
        self.instruction = ""
        self.paused = False
        self.hint = ""

    def start(self, command, *, cwd, environment=None, kind="client", label=None,
              stop_mode="terminate", commands=False, instruction=""):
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
            self.commands = commands and stop_mode == "stdin"
            self.instruction, self.paused, self.hint = instruction, False, ""
            self._lines.clear()
            self._steps.clear()
            self.sash.reset()
            self._execution_path = None

    def _append(self, text):
        self._lines.append((self._next_line, text))
        self._next_line += 1
        step = parse_step(text)
        if step:
            self.steps = step["step"]
            self._steps.append(step)
        elif text.strip():
            self.message = text.strip()[:300]
        execution = EXECUTION_LINE.match(text)
        if execution:
            self._execution_path = execution.group(1).strip()
        if text.startswith(PAUSED_LINE):
            self.paused = True
        elif text.startswith(RESUMED_LINE):
            self.paused = False

    def _read(self, process):
        for line in process.stdout:
            with self._lock:
                if self._process is process:
                    self._append(line.rstrip("\r\n"))
                    path = self._execution_path
                else:
                    path = None
            if path:
                self.sash.set_path(path)
            self.sash.poll()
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

    def send(self, line, *, paused=None, hint=None):
        """Write one command line to the running client (--stdin-commands), and
        remember the pause state or hint it asks for."""
        with self._lock:
            process = self._process
            if (process is None or process.poll() is not None or self._stopping
                    or self.kind != "client"):
                raise PanelError("not_running", "No run is in progress.", HTTPStatus.CONFLICT)
            if not self.commands:
                raise PanelError("no_commands", "This client version cannot be paused or given "
                                                "hints. Update the client.", HTTPStatus.CONFLICT)
            try:
                process.stdin.write(line + "\n")
                process.stdin.flush()
            except (OSError, ValueError):
                raise PanelError("not_running", "No run is in progress.",
                                 HTTPStatus.CONFLICT) from None
            if paused is not None:
                self.paused = paused
            if hint is not None:
                self.hint = hint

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
        """Status, the output lines numbered `after` or later, the steps after `after_step`,
        and the SASH memory strip from the client's execution log."""
        self.sash.poll()
        sash = self.sash.snapshot()
        with self._lock:
            lines = [text for index, text in self._lines if index >= after]
            steps = [step for step in self._steps if step["step"] > after_step]
            running = self.kind == "client" and self.status() == "running"
            return {"status": self.status(), "run": self.run, "kind": self.kind,
                    "label": self.label, "exit_code": self.exit_code, "steps": self.steps,
                    "message": self.message, "stopped_by_panel": self._stopping,
                    "started_at": self.started_at, "ended_at": self.ended_at,
                    "lines": lines, "next_line": self._next_line, "step_records": steps,
                    "controls": {"available": running and self.commands,
                                 "paused": running and self.paused, "hint": self.hint},
                    "sash": sash}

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
