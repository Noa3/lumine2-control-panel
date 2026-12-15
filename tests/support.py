"""Stand-ins for the tests: a Lumine 2 client folder, a model server, and an X server."""

import ctypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import venv

# A client that behaves like the real one as far as the panel can tell: the
# same options, the same lines, and the same three ways to be stopped.
FAKE_RUN = r'''
import argparse, json, os, signal, sys, threading, time
from pathlib import Path

_print, _print_lock = print, threading.Lock()

def print(*arguments, **options):  # whole lines, also from the command thread
    with _print_lock:
        _print(*arguments, **options)

extra = Path(__file__).with_name("options.txt").read_text().split()
parser = argparse.ArgumentParser()
for name in ("--game", "--instruction", "--process-name", "--config", "--execution-data-path",
             "--start-delay", "--max-steps", "--monitor-index"):
    parser.add_argument(name)
for name in extra:
    flag = name in ("--stop-on-stdin-close", "--manual-focus", "--no-crop-window", "--stdin-commands")
    parser.add_argument(name, **({"action": "store_true"} if flag else {}))
args = parser.parse_args()
stop = threading.Event()
paused = threading.Event()

def command(text):
    # What the real client prints for each command (--stdin-commands).
    print("COMMAND " + text, flush=True)
    name, _, rest = text.partition(" ")
    if name == "pause":
        paused.set()
        print("[Paused by the launcher] Inputs released; waiting for resume.", flush=True)
    elif name == "resume":
        paused.clear()
        print("[Resumed by the launcher] Focusing the game and continuing.", flush=True)
    elif name == "instruction":
        print("Instruction for the next steps: " + (rest or args.instruction), flush=True)
    elif name == "hotkey":
        # Stands for Ctrl+F11 in the game: the client pauses or resumes on its own.
        if paused.is_set():
            paused.clear()
            print("[Resumed] Focusing the game and continuing.", flush=True)
        else:
            paused.set()
            print("[Paused] Inputs released; waiting for Ctrl+F11 or a launcher's 'resume'.",
                  flush=True)

def watch_input():
    pending = b""
    try:
        while True:
            chunk = os.read(0, 4096)
            if not chunk:
                break
            if getattr(args, "stdin_commands", False):
                *lines, pending = (pending + chunk).split(b"\n")
                for line in lines:
                    command(line.decode("utf-8"))
    except OSError:
        pass
    stop.set()

def watch_hotkey():
    import ctypes
    state = ctypes.WinDLL("user32").GetAsyncKeyState
    while not stop.is_set():
        if state(0x11) & 0x8000 and state(0x7B) & 0x8000:
            stop.set()
        time.sleep(0.01)

if getattr(args, "stop_on_stdin_close", False):
    threading.Thread(target=watch_input, daemon=True).start()
elif sys.platform == "win32":
    threading.Thread(target=watch_hotkey, daemon=True).start()
if os.environ.get("FAKE_IGNORE_STOP"):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
print("Instruction: " + args.instruction, flush=True)
if not os.environ.get("FAKE_DEMO"):
    print("ARGV " + json.dumps(sys.argv[1:], ensure_ascii=False), flush=True)
    print("ENV " + json.dumps({name: os.environ.get(name) for name in
          ("MODEL_API_URL", "MODEL_NAME", "MODEL_API_KEY", "no_proxy", "PYTHONIOENCODING")}),
          flush=True)
limit = int(args.max_steps or 0)
step = 0
try:
    while not stop.is_set() and (not limit or step < limit):
        if paused.is_set():
            stop.wait(0.05)
            continue
        step += 1
        print(f"[12:00:{step % 60:02d}] Step: {step}, reasoning={step % 3 == 0}, status=executed, "
              f"Thought: {'前方有敌人, 先躲到掩体后' if step % 3 == 0 else ''}, Action: W Shift", flush=True)
        stop.wait(0.05)
    if os.environ.get("FAKE_IGNORE_STOP"):
        time.sleep(600)
except KeyboardInterrupt:
    pass
if stop.is_set() or not limit or step < limit:
    print("Stopped. Model-controlled keys and mouse buttons released.", flush=True)
'''

CONFIG = {
    "default_instruction": "推进游戏主线剧情",
    "default_handoff_release_keys": ["W", "A", "S", "D"],
    "games": {
        "alpha_en": {"instruction": "Reach the gate", "process_name": "Alpha.exe"},
        "beta_cn": {"handoff_release_keys": ["W"]},
    },
}


def make_client(folder, *options, installed=True, games=("alpha_en", "beta_cn")):
    """Create a stand-in client folder that understands the given extra options."""
    root = Path(folder)
    (root / "lumine2_client").mkdir(parents=True)
    (root / "lumine2_client" / "cli.py").write_text("", encoding="utf-8")
    (root / "prompts" / "games").mkdir(parents=True)
    for game in games:
        (root / "prompts" / "games" / f"{game}.txt").write_text("<instruction>", encoding="utf-8")
    (root / "run.py").write_text(FAKE_RUN, encoding="utf-8")
    (root / "options.txt").write_text("\n".join(options), encoding="utf-8")
    (root / "config.json").write_text(json.dumps(CONFIG, ensure_ascii=False), encoding="utf-8")
    if installed:
        venv.create(root / ".venv", with_pip=False, symlinks=os.name != "nt")
    return root


class HealthServer:
    """A model server that only answers /health, with the given JSON or raw bytes."""

    def __init__(self, answer):
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/health" else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *arguments):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class XServer:
    """A throwaway Xvfb server plus a connection that plays the window manager."""

    def __init__(self):
        read_fd, write_fd = os.pipe()
        self.process = subprocess.Popen(
            ["Xvfb", "-displayfd", str(write_fd), "-screen", "0", "640x480x24",
             "-nolisten", "tcp"], pass_fds=(write_fd,), stderr=subprocess.DEVNULL)
        os.close(write_fd)
        with os.fdopen(read_fd) as stream:
            self.name = ":" + stream.readline().strip()
        lib = self.lib = ctypes.CDLL("libX11.so.6")
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XDefaultRootWindow.restype = ctypes.c_ulong
        lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        lib.XInternAtom.restype = ctypes.c_ulong
        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XCreateSimpleWindow.restype = ctypes.c_ulong
        lib.XCreateSimpleWindow.argtypes = ([ctypes.c_void_p, ctypes.c_ulong] + [ctypes.c_int] * 2
                                            + [ctypes.c_uint] * 3 + [ctypes.c_ulong] * 2)
        lib.XChangeProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                                        ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_void_p, ctypes.c_int]
        lib.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.display = lib.XOpenDisplay(self.name.encode())
        self.root = lib.XDefaultRootWindow(self.display)

    def atom(self, name):
        return self.lib.XInternAtom(self.display, name.encode(), False)

    def window(self, *, pid=None, title=None, wm_class=None):
        window = self.lib.XCreateSimpleWindow(self.display, self.root, 0, 0, 64, 64, 0, 0, 0)
        if pid is not None:
            self.numbers(window, "_NET_WM_PID", 6, [pid])
        if title is not None:
            self.text(window, "_NET_WM_NAME", self.atom("UTF8_STRING"), title.encode())
        if wm_class is not None:
            self.text(window, "WM_CLASS", 31, wm_class)
        self.lib.XMapWindow(self.display, window)
        self.lib.XSync(self.display, False)
        return window

    def text(self, window, name, kind, data):
        self.lib.XChangeProperty(self.display, window, self.atom(name), kind, 8, 0, data,
                                 len(data))

    def numbers(self, window, name, kind, values):
        array = (ctypes.c_ulong * len(values))(*values)
        self.lib.XChangeProperty(self.display, window, self.atom(name), kind, 32, 0, array,
                                 len(values))
        self.lib.XSync(self.display, False)

    def stack(self, windows):
        """Publish the stacking order, bottom first, as a window manager does."""
        self.numbers(self.root, "_NET_CLIENT_LIST_STACKING", 33, windows)

    def stop(self):
        self.lib.XCloseDisplay(self.display)
        self.process.terminate()
        self.process.wait()


def python_of(client_root):
    relative = ("Scripts", "python.exe") if sys.platform == "win32" else ("bin", "python")
    return Path(client_root).joinpath(".venv", *relative)
