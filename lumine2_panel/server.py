"""The panel's local web server: one page on 127.0.0.1 and a small JSON interface behind it.

A run hands keyboard and mouse to the model and sends the screen to the model
server. Every request therefore needs the session token from the page address,
and requests that name another host or origin are refused, so that a website
open in the same browser cannot start one. The token also keeps other users of
the computer out, as long as they cannot see it: opening the browser passes the
address on its command line, which other users may be able to read on a shared
machine. --no-browser avoids that; the address is then only printed.
"""

import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlsplit

from lumine2_panel import __version__, desktop, display, updates
from lumine2_panel.client import Client, resolve_client, state_directory
from lumine2_panel.runner import PanelError

PAGE_ROOT = Path(__file__).with_name("page")
ASSET_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
               ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
               ".woff2": "font/woff2"}
ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_BODY_BYTES = 64 * 1024
SERVER_CHECK_SECONDS = 3
FETCH_INTERVAL_SECONDS = 15 * 60  # new versions are looked for at most this often
LOG_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
FRAME_SIZE = re.compile(r"^(auto|[1-9]\d{2,3}x[1-9]\d{2,3})$")
# The page loads only its own files, and nothing from the network.
CONTENT_POLICY = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                  "font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
                  "frame-ancestors 'none'")


# --- Model server ------------------------------------------------------------

def check_server_url(url):
    try:
        parts = urlsplit(url.strip()) if isinstance(url, str) else None
        usable = parts is not None and parts.scheme in ("http", "https") and bool(parts.hostname)
        if usable:
            parts.port  # raises for a port that is not a number in range
    except ValueError:  # also for an unclosed IPv6 bracket
        usable = False
    if not usable:
        raise PanelError("server_url",
                         "The model server address must start with http:// or https://")
    return url.strip()


def health_url(server_url):
    url = server_url.rstrip("/")
    for suffix in ("/chat/completions", "/v1"):
        url = url.removesuffix(suffix)
    return url + "/health"


def is_loopback(url):
    """Whether a URL names this computer: localhost or a loopback address."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def direct_loopback_environment(server_url, environment):
    """Proxy exceptions that let the client reach a server on this computer directly.

    A system or environment proxy cannot reach this computer's loopback
    address, and the client's HTTP library only skips it for hosts listed in
    no_proxy. The check below skips it too, so both see the same server.
    """
    if not is_loopback(server_url):
        return {}
    listed = environment.get("no_proxy") or environment.get("NO_PROXY") or ""
    hosts = [host.strip() for host in listed.split(",") if host.strip()]
    for host in ("127.0.0.1", "localhost", "::1", urlsplit(server_url).hostname):
        if host not in hosts:
            hosts.append(host)
    value = ",".join(hosts)
    return {"no_proxy": value, "NO_PROXY": value}


def open_url(address, timeout):
    """Open a URL, without any proxy if it is on this computer."""
    if is_loopback(address):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(address, timeout=timeout)
    return urllib.request.urlopen(address, timeout=timeout)


def read_health(server_url):
    """Read the Lumine 2 health object for the SASH header and context chart."""
    address = health_url(check_server_url(server_url))
    with open_url(address, SERVER_CHECK_SECONDS) as response:
        health = json.loads(response.read(MAX_BODY_BYTES))
    if not isinstance(health, dict):
        raise ValueError("health is not an object")
    return health


def check_server(server_url):
    """Ask the model server for its mode.

    The result code is "instant" or "reasoning" for a Lumine 2 server,
    "unreachable" without an answer, and "other" for any other answer. A
    server that names its GPU has it passed on.
    """
    address = health_url(check_server_url(server_url))
    try:
        with open_url(address, SERVER_CHECK_SECONDS) as response:
            health = json.loads(response.read(MAX_BODY_BYTES))
    except (OSError, ValueError) as exc:
        reason = str(getattr(exc, "reason", None) or exc)
        return {"ok": False, "code": "unreachable", "address": address, "detail": reason,
                "message": f"No answer from {address}. Is the server started?"}
    if not isinstance(health, dict) or not isinstance(health.get("reasoning"), bool):
        return {"ok": False, "code": "other", "address": address,
                "message": f"{address} answered, but not like a Lumine 2 server."}
    mode = "reasoning" if health["reasoning"] else "instant"
    result = {"ok": True, "code": mode, "address": address,
              "message": f"Server is ready ({mode} mode)."}
    for name in ("gpu", "arch_name", "engine"):
        if isinstance(health.get(name), str) and health[name]:
            result[name] = health[name][:100]
    if isinstance(health.get("busy"), bool):
        result["busy"] = health["busy"]
    return result


# --- Settings ------------------------------------------------------------------

def platform_name():
    return "windows" if sys.platform == "win32" else "linux"


def session_name(environment=None):
    """"wayland" or "x11" on Linux, None on Windows."""
    if platform_name() != "linux":
        return None
    environment = os.environ if environment is None else environment
    wayland = environment.get("WAYLAND_DISPLAY") or environment.get("XDG_SESSION_TYPE") == "wayland"
    return "wayland" if wayland else "x11"


def _number(settings, name, kind, low, high, *, optional=False):
    value = settings.get(name)
    if optional and value in (None, ""):
        return None
    valid = (not isinstance(value, bool) and isinstance(value, (int, float))
             and math.isfinite(value) and low <= value <= high
             and (kind is float or value == int(value)))
    if not valid:
        raise PanelError("range", f"{name} must be a{' whole' if kind is int else ''} number "
                                  f"from {low} to {high}.", field=name, low=low, high=high)
    return kind(value)


def _text(settings, name, limit=200):
    """An optional single-line setting; None when it is left empty."""
    value = settings.get(name)
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) > limit or "\n" in value or "\r" in value:
        raise PanelError("text", f"{name} is too long or not text.", field=name)
    return value.strip() or None


def client_run(settings, client, *, windows=None, config_target=None):
    """Translate the page's settings into a run of this client.

    Returns (arguments, environment, stop_mode). Values are joined to their
    option with '=', so text that starts with a dash cannot be read as another
    option. Options a client version lacks are replaced by what it does
    understand: a chosen window is then found by its program name, and "the
    window in front" by a config file that names no program.

    `windows` lists the open windows (a callable); `config_target` is where a
    config file may be written, or None to only describe the run.
    """
    if not isinstance(settings, dict):
        raise PanelError("request", "Expected a JSON object with the run settings.")
    options, error = client.options()
    if error == "not_installed":
        raise PanelError("not_installed", "The client is not installed yet. Install it first.",
                         HTTPStatus.CONFLICT)
    if error:
        raise PanelError("client", f"The client cannot be started: {error}",
                         HTTPStatus.CONFLICT, detail=error)
    game = settings.get("game")
    if game not in client.games():
        raise PanelError("game", "Choose a game from the list.")
    instruction = settings.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise PanelError("instruction", "Enter an instruction for the model.")
    arguments = [f"--game={game}", f"--instruction={instruction.strip()}"]

    target = settings.get("target")
    if target == "window":
        window = settings.get("window_id")
        if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
            raise PanelError("window", "Choose the game window from the list.")
        if "--window-id" in options:
            arguments.append(f"--window-id={window}")
        else:
            process = next((entry["process"] for entry in (windows() if windows else [])
                            if entry["id"] == window), None)
            if process is None:
                raise PanelError("window_gone", "That window is no longer open. Choose the "
                                                "game window again.")
            if not process:
                raise PanelError("window_process",
                                 "This client version finds a window by its program name, and "
                                 "this window does not name its program. Use the window in "
                                 "front instead.")
            arguments.append(f"--process-name={process}")
    elif target == "process":
        process_name = settings.get("process_name")
        if not isinstance(process_name, str) or not process_name.strip():
            raise PanelError("process", "Enter the name of the game's executable.")
        arguments.append(f"--process-name={process_name.strip()}")
    elif target == "manual":
        if "--manual-focus" in options:
            arguments.append("--manual-focus")
        elif config_target is not None:
            try:
                config = client.focus_free_config(game, config_target)
            except (OSError, ValueError) as exc:
                raise PanelError("config", f"config.json cannot be used: {exc}",
                                 detail=str(exc)) from None
            if config is not None:
                arguments.append(f"--config={config}")
    else:
        raise PanelError("target", "Choose how the game window is found.")

    arguments += [f"--start-delay={_number(settings, 'start_delay', float, 0, 600)}",
                  f"--max-steps={_number(settings, 'max_steps', int, 0, 10_000_000)}",
                  f"--monitor-index={_number(settings, 'monitor_index', int, 1, 16)}"]
    log_name = _text(settings, "log_name")
    if log_name is not None:
        if not LOG_NAME.match(log_name):
            raise PanelError("log_name", "The log file name may only contain letters, digits, "
                                         "dots, dashes and underscores.")
        if not log_name.endswith(".jsonl"):
            log_name += ".jsonl"
        arguments.append(f"--execution-data-path=execution_data/{log_name}")

    frame_size = _text(settings, "frame_size", 20)
    if frame_size is not None and "--frame-size" in options:
        if not FRAME_SIZE.match(frame_size):
            raise PanelError("frame_size", "The frame size must look like 1280x720, or be auto.")
        arguments.append(f"--frame-size={frame_size}")
    if settings.get("crop_window") is False and "--no-crop-window" in options:
        arguments.append("--no-crop-window")
    pause = _number(settings, "mouse_pause_ms", float, 0, 60_000, optional=True)
    if pause and "--user-mouse-pause-ms" in options:
        arguments.append(f"--user-mouse-pause-ms={pause:g}")

    # Settings left empty keep the client's own defaults (environment, then .env).
    environment = {"MODEL_API_URL": check_server_url(settings.get("server_url"))}
    timeout = _number(settings, "request_timeout", float, 1, 3600, optional=True)
    max_tokens = _number(settings, "max_tokens", int, 1, 100_000, optional=True)
    for name, value in (("MODEL_NAME", _text(settings, "model_name")),
                        ("MODEL_API_KEY", _text(settings, "api_key", 1000)),
                        ("MODEL_TIMEOUT", timeout), ("MODEL_MAX_TOKENS", max_tokens)):
        if value is not None:
            environment[name] = str(value)
    stop_mode = "stdin" if "--stop-on-stdin-close" in options else "interrupt"
    return arguments, environment, stop_mode


def game_window(settings, windows):
    """The window a run plays in, when the settings name one: picked from the list, or
    the topmost window of the named program. None for "the window in front"."""
    target = settings.get("target")
    if target == "window":
        return settings.get("window_id")
    if target == "process":
        name = settings.get("process_name", "").strip().casefold()
        try:
            found = windows()
        except RuntimeError:
            return None
        return next((entry["id"] for entry in found
                     if (entry.get("process") or "").casefold() == name), None)
    return None


HINT_LIMIT = 300


def with_hint(instruction, hint, game):
    """The run's instruction with a live hint after it, in the language of the game's prompt.

    The client reads prompts whose game name ends in "_en" or "-en" as English,
    and all others as Chinese.
    """
    base = instruction.strip()
    if game and game.lower().endswith(("_en", "-en")):
        return f"{base}{'' if base.endswith(('.', '!', '?')) else '.'} Right now: {hint}"
    return f"{base}{'' if base.endswith(('。', '！', '？', '.', '!', '?')) else '。'}当前：{hint}"


def command_line(arguments, environment, *, powershell=None):
    """The same run as a terminal command, to be run from the client folder.

    The API key is left out: a command gets pasted into chats and scripts.
    """
    shown = {name: value for name, value in environment.items() if name != "MODEL_API_KEY"}
    if os.name == "nt" if powershell is None else powershell:  # as in the documentation
        def quote(text):
            return "'" + text.replace("'", "''") + "'"

        prefix = "".join(f"$env:{name} = {quote(value)}; " for name, value in shown.items())
        return prefix + " ".join([r".\.venv\Scripts\python.exe", "run.py", *map(quote, arguments)])
    prefix = "".join(f"{name}={shlex.quote(value)} " for name, value in shown.items())
    return prefix + shlex.join(["./.venv/bin/python", "run.py", *arguments])


# --- The panel -----------------------------------------------------------------

class Panel:
    """What the server answers from: the chosen client, the runner and what is remembered."""

    def __init__(self, runner, client_root=None, *, state=None, server_root=None,
                 can_restart=False):
        self.runner = runner
        self.state = Path(state) if state else state_directory()
        self._lock = threading.Lock()
        self.client = Client(client_root) if client_root else None
        self.server_root = Path(server_root) if server_root else None
        # Restarting needs the panel's own start-up code (app.py), and a system
        # where a process can replace itself (not Windows).
        self.can_restart = can_restart and sys.platform != "win32"
        self.instance = secrets.token_hex(6)  # tells a page that the panel was restarted
        self.game_window = None  # the window of the current run, when known (Windows)
        self.started_commit = updates.head_commit(updates.PANEL_ROOT)
        self._updates_lock = threading.Lock()
        self._fetched_at = None
        self._updates = None

    @property
    def settings_path(self):
        return self.state / "settings.json"

    def choose_client(self, path):
        """Use the client at this path from now on, and remember it."""
        if not isinstance(path, str) or not path.strip() or len(path) > 4096:
            raise PanelError("client_path", "Enter the folder of the Lumine 2 client.")
        root = resolve_client(path.strip().strip('"'))
        if root is None:
            raise PanelError("client_path",
                             "That folder is not a Lumine 2 client. Choose the Lumine2 folder "
                             "you downloaded, or the client folder inside it.")
        if self.runner.status() != "idle":
            raise PanelError("busy", "A run is already in progress. Stop it first.",
                             HTTPStatus.CONFLICT)
        with self._lock:
            self.client = Client(root)
            try:
                self.state.mkdir(parents=True, exist_ok=True)
                self.settings_path.write_text(json.dumps({"client": str(root)}),
                                              encoding="utf-8")
            except OSError:
                pass  # the choice then lasts until the panel is closed

    def require_client(self):
        client = self.client
        if client is None:
            raise PanelError("no_client", "Choose the folder of the Lumine 2 client first.",
                             HTTPStatus.CONFLICT)
        return client

    def options(self):
        """Everything the page needs to fill its form and to show itself in a language."""
        client = self.client
        described = {"found": False, "path": "", "installed": False, "can_install": False,
                     "options": [], "error": None}
        games, config_error, defaults = [], None, None
        if client is not None:
            options, error = client.options()
            described = {"found": True, "path": str(client.root),
                         "installed": client.python is not None,
                         "can_install": client.installer is not None,
                         "options": sorted(options),
                         "error": None if error in (None, "not_installed") else error}
            games, config_error = client.game_entries()
            defaults = client.model_defaults()
        strings = json.loads((PAGE_ROOT / "strings.json").read_text(encoding="utf-8"))
        return {"version": __version__, "instance": self.instance,
                "platform": platform_name(), "session": session_name(),
                "can_browse": desktop.folder_dialog_command("") is not None,
                "can_restart": self.can_restart,
                "client": described, "games": games, "config_error": config_error,
                "defaults": defaults, "strings": strings}

    def start(self, settings):
        client = self.require_client()
        arguments, environment, stop_mode = client_run(
            settings, client, windows=desktop.list_windows,
            config_target=self.state / "run-config.json")
        options, _ = client.options()
        commands = stop_mode == "stdin" and "--stdin-commands" in options
        if stop_mode == "stdin":
            arguments.append("--stop-on-stdin-close")
        if commands:
            arguments.append("--stdin-commands")
        environment.update(direct_loopback_environment(environment["MODEL_API_URL"], os.environ))
        self.runner.start([str(client.python), "-u", "run.py", *arguments], cwd=client.root,
                          environment=environment, kind="client", label=settings["game"],
                          stop_mode=stop_mode, commands=commands,
                          instruction=settings["instruction"].strip())
        if sys.platform == "win32":
            # The click on Start left the browser in front, where Windows keeps the
            # client from taking the focus itself (see desktop.bring_to_front).
            window = game_window(settings, desktop.list_windows)
            self.game_window = window
            if window:
                threading.Thread(target=desktop.bring_to_front, args=(window,),
                                 daemon=True).start()

    def describe(self, settings):
        arguments, environment, _ = client_run(settings, self.require_client(),
                                               windows=desktop.list_windows)
        return command_line(arguments, environment)

    def control(self, body):
        """Pause, resume, or give the running model a hint (clients with --stdin-commands)."""
        if not isinstance(body, dict):
            raise PanelError("request", "Expected a JSON object.")
        runner = self.runner
        action = body.get("action")
        if action == "pause":
            runner.send("pause", paused=True)
        elif action == "resume":
            runner.send("resume", paused=False)
            if sys.platform == "win32" and self.game_window:
                # As after Start: the click on Resume left the browser in front.
                threading.Thread(target=desktop.bring_to_front, args=(self.game_window,),
                                 daemon=True).start()
        elif action == "hint":
            text = body.get("text", "")
            if not isinstance(text, str) or len(text) > HINT_LIMIT:
                raise PanelError("hint", f"A hint can be at most {HINT_LIMIT} characters long.",
                                 limit=HINT_LIMIT)
            hint = " ".join(text.split())  # one line: the client reads a command per line
            if hint:
                runner.send(f"instruction {with_hint(runner.instruction, hint, runner.label)}",
                            hint=hint)
            else:
                runner.send("instruction", hint="")
        else:
            raise PanelError("request", "Unknown control action.")

    def install(self):
        client = self.require_client()
        command = client.installer
        if command is None:
            raise PanelError("no_installer", "This client has no install script.",
                             HTTPStatus.CONFLICT)
        self.runner.start(command, cwd=client.root, kind="install", label="install",
                          stop_mode="terminate")

    # --- Updates ---------------------------------------------------------------

    def _update_folders(self):
        client = self.client
        return {"panel": updates.PANEL_ROOT, "client": client.root if client else None,
                "server": self.server_root}

    def updates(self, *, fetch=True, force=False):
        """The version of the panel, the client and the server, and whether a newer one exists.

        New versions are fetched at most every FETCH_INTERVAL_SECONDS unless
        forced; in between only the local checkouts are read again.
        """
        with self._updates_lock:
            folders = self._update_folders()
            fetch = fetch and (force or self._fetched_at is None
                               or time.time() - self._fetched_at > FETCH_INTERVAL_SECONDS)
            roots = {name: updates.checkout_root(folder) for name, folder in folders.items()}
            unique = [root for root in dict.fromkeys(roots.values()) if root is not None]
            inspected = dict(zip(unique, updates.inspect_all(unique, fetch=fetch)))
            components = []
            for name, folder in folders.items():
                root = roots[name]
                entry = dict(inspected[root]) if root is not None else updates.inspect(folder,
                                                                                       fetch=False)
                entry["id"] = name
                entry["folder"] = str(folder) if folder else ""
                if name == "server" and root is not None and root == roots["client"]:
                    # One checkout (the usual Lumine2 folder): updated with the client.
                    entry["same_as"] = "client"
                    entry["can_update"] = False
                components.append(entry)
            if fetch:
                self._fetched_at = time.time()
            current = updates.head_commit(updates.PANEL_ROOT)
            self._updates = {
                "components": components, "fetched_at": self._fetched_at,
                "restart_needed": bool(self.started_commit and current
                                       and current != self.started_commit),
                "can_restart": self.can_restart}
            return self._updates

    def update(self, component):
        """Fast-forward one checkout in the runner, so that the page shows its output."""
        folders = self._update_folders()
        if component not in folders:
            raise PanelError("request", "Unknown part to update.")
        if self.runner.status() != "idle":
            raise PanelError("busy", "A run is already in progress. Stop it first.",
                             HTTPStatus.CONFLICT)
        state = updates.inspect(folders[component], fetch=False)
        if not state.get("can_update"):
            raise PanelError("update_unavailable", "There is no update to install for this part. "
                                                   "Check for updates again.", HTTPStatus.CONFLICT)
        root = Path(state["path"])
        command = [sys.executable, "-u", "-m", "lumine2_panel.updates", f"--repo={root}",
                   f"--upstream={state['upstream']}"]
        restart_server = "Restart the model server to use the new version."
        if component == "panel":
            command.append("--after=Restart the panel to use the new version.")
        elif component == "client":
            client = self.require_client()
            command += [f"--dependencies={_relative(client.root, root)}",
                        f"--install-dir={client.root}"]
            if self.server_root and updates.checkout_root(self.server_root) == root:
                command.append(f"--after={restart_server}")
            # A panel started with the client's own Python cannot reinstall its environment.
            uses_client_python = _inside(Path(sys.executable), client.root / ".venv")
            if client.installer and client.python and not uses_client_python:
                command += ["--", *client.installer]
        else:
            command += [f"--dependencies={_relative(self.server_root, root)}",
                        f"--after={restart_server}"]
        package = str(updates.PACKAGE_PARENT)
        path = os.pathsep.join(filter(None, [package, os.environ.get("PYTHONPATH")]))
        self.runner.start(command, cwd=package, environment={"PYTHONPATH": path},
                          kind="update", label=component, stop_mode="terminate")

    # --- Display and mouse -----------------------------------------------------

    def display(self, settings):
        if not isinstance(settings, dict):
            raise PanelError("request", "Expected a JSON object with the run settings.")
        try:
            window = game_window(settings, desktop.list_windows)
            if isinstance(window, bool) or not isinstance(window, (int, type(None))):
                window = None
            return display.check(window)
        except (OSError, RuntimeError, ValueError) as exc:
            return {"checks": [], "error": str(exc)[:300]}

    def fix_display(self, fix):
        if self.runner.status() != "idle":
            raise PanelError("busy", "A run is already in progress. Stop it first.",
                             HTTPStatus.CONFLICT)
        problem = display.fix(fix)
        if problem:
            raise PanelError("display_fix", f"The setting could not be changed: {problem}",
                             HTTPStatus.CONFLICT, reason=problem)


def _relative(folder, root):
    try:
        return Path(folder).resolve().relative_to(root).as_posix() or "."
    except ValueError:
        return "."


def _inside(path, folder):
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except (ValueError, OSError):
        return False


class PanelServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # on Windows this would let two panels share a port

    def __init__(self, port, panel, token=None):
        super().__init__(("127.0.0.1", port), PanelHandler)
        self.panel = panel
        # A restarted panel keeps its token, so that its open page keeps working.
        self.token = token or secrets.token_urlsafe(24)
        self.restart = False
        port = self.server_address[1]
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{host}" for host in self.hosts}
        self.url = f"http://127.0.0.1:{port}/?token={self.token}"


class PanelHandler(BaseHTTPRequestHandler):
    server_version = "Lumine2Panel"

    def log_message(self, *arguments):
        """Requests are not logged: the page polls a few times a second."""

    def do_GET(self):
        self._handle({"/": self._page, "/api/options": self._options, "/api/state": self._state,
                      "/api/windows": self._windows})

    def do_POST(self):
        self._handle({"/api/start": self._start, "/api/stop": self._stop,
                      "/api/check-server": self._check_server,
                      "/api/server-health": self._server_health, "/api/command": self._command,
                      "/api/client": self._client, "/api/install": self._install,
                      "/api/browse": self._browse, "/api/updates": self._updates,
                      "/api/update": self._update, "/api/restart": self._restart,
                      "/api/display": self._display, "/api/display/fix": self._display_fix,
                      "/api/control": self._control, "/api/quit": self._quit})

    def _handle(self, routes):
        try:
            self._answer(routes)
        except ConnectionError:
            # The browser closed the connection (a closed tab, a reload) before
            # the answer was written. That is no error worth a traceback.
            self.close_connection = True

    def _answer(self, routes):
        url = urlsplit(self.path)
        self.query = parse_qs(url.query)
        try:
            self._check_origin()
            if self.command == "GET" and url.path.startswith("/assets/"):
                self._asset(url.path.removeprefix("/assets/"))
                return
            if self.command == "GET" and url.path.startswith("/api/frame/"):
                self._check_token(url.path)
                self._frame()
                return
            self._check_token(url.path)
            route = routes.get(url.path)
            if route is None:
                raise PanelError("not_found", "Not found.", HTTPStatus.NOT_FOUND)
            route()
        except PanelError as exc:
            self._send_json({"error": str(exc), "code": exc.code, "details": exc.details},
                            exc.status)
        except ConnectionError:
            raise
        except Exception as exc:  # report instead of dropping the connection
            self._send_json({"error": f"{type(exc).__name__}: {exc}", "code": "internal",
                             "details": {}}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _check_origin(self):
        # A page of another website can make this browser send requests here.
        # It cannot set the Host or Origin headers, and it cannot read the token.
        if self.headers.get("Host") not in self.server.hosts:
            raise PanelError("host", "This address is not the control panel's.",
                             HTTPStatus.FORBIDDEN)
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.origins:
            raise PanelError("origin", "Requests from other sites are refused.",
                             HTTPStatus.FORBIDDEN)

    def _check_token(self, path):
        token = (self.query.get("token", [""])[0]
                 if path == "/" or path.startswith("/api/frame/")
                 else self.headers.get("X-Lumine-Token", ""))
        if not hmac.compare_digest(token.encode(), self.server.token.encode()):
            raise PanelError("token", "Open the control panel with the address printed in its "
                                      "terminal; it carries this session's access token.",
                             HTTPStatus.FORBIDDEN)

    def _body(self):
        if self.headers.get_content_type() != "application/json":
            raise PanelError("request", "Expected a JSON request.",
                             HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise PanelError("request", "Expected a JSON request.") from None
        if not 0 <= length <= MAX_BODY_BYTES:
            raise PanelError("request", "The request is too large.",
                             HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise PanelError("request", "Expected a JSON request.") from None
        if not isinstance(body, dict):
            raise PanelError("request", "Expected a JSON object.")
        return body

    def _send(self, body, content_type, status=HTTPStatus.OK, headers=(), cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Cache-Control", cache)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload, status=HTTPStatus.OK):
        self._send(json.dumps(payload).encode(), "application/json", status)

    def _page(self):
        self._send((PAGE_ROOT / "index.html").read_bytes(), "text/html; charset=utf-8",
                   headers=[("Content-Security-Policy", CONTENT_POLICY)])

    def _asset(self, name):
        # The page's own style, script and images. They hold nothing secret, and
        # a <link> or <script> element cannot send the token.
        content_type = ASSET_TYPES.get(Path(name).suffix)
        path = PAGE_ROOT / name
        if content_type is None or not ASSET_NAME.match(name) or not path.is_file():
            raise PanelError("not_found", "Not found.", HTTPStatus.NOT_FOUND)
        self._send(path.read_bytes(), content_type)

    def _integer(self, name):
        try:
            return max(0, int(self.query.get(name, ["0"])[0]))
        except ValueError:
            return 0

    def _options(self):
        self._send_json(self.server.panel.options())

    def _state(self):
        self._send_json(self.server.panel.runner.snapshot(self._integer("after"),
                                                          self._integer("after_step")))

    def _frame(self):
        path = urlsplit(self.path).path
        try:
            frame_id = int(path.rsplit("/", 1)[1].removesuffix(".jpg"))
        except ValueError:
            raise PanelError("not_found", "Not found.", HTTPStatus.NOT_FOUND)
        data = self.server.panel.runner.sash.frame(frame_id)
        if data is None:
            raise PanelError("not_found", "Not found.", HTTPStatus.NOT_FOUND)
        self._send(data, "image/jpeg", cache="private, max-age=86400")

    def _windows(self):
        try:
            self._send_json({"windows": desktop.list_windows()})
        except RuntimeError as exc:
            self._send_json({"windows": [], "error": str(exc)})

    def _start(self):
        self.server.panel.start(self._body())
        self._send_json(self.server.panel.runner.snapshot())

    def _stop(self):
        self.server.panel.runner.stop()
        self._send_json(self.server.panel.runner.snapshot())

    def _control(self):
        self.server.panel.control(self._body())
        self._send_json(self.server.panel.runner.snapshot())

    def _check_server(self):
        self._send_json(check_server(self._body().get("server_url")))

    def _server_health(self):
        try:
            health = read_health(self._body().get("server_url"))
        except (PanelError, OSError, ValueError) as exc:
            self._send_json({"ok": False, "message": str(exc)})
            return
        self._send_json({"ok": True, "health": health})

    def _command(self):
        self._send_json({"command": self.server.panel.describe(self._body())})

    def _client(self):
        self.server.panel.choose_client(self._body().get("path"))
        self._send_json(self.server.panel.options())

    def _browse(self):
        # The desktop's folder dialog; the page cannot learn a folder's path on its own.
        title = self._body().get("title")
        title = title[:100] if isinstance(title, str) and title.strip() else "Lumine 2"
        self._send_json({"path": desktop.choose_folder(title)})

    def _install(self):
        self.server.panel.install()
        self._send_json(self.server.panel.runner.snapshot())

    def _updates(self):
        body = self._body()
        self._send_json(self.server.panel.updates(fetch=body.get("fetch") is not False,
                                                  force=body.get("force") is True))

    def _update(self):
        self.server.panel.update(self._body().get("component"))
        self._send_json(self.server.panel.runner.snapshot())

    def _restart(self):
        panel = self.server.panel
        if not panel.can_restart:
            raise PanelError("restart_unsupported", "The panel cannot restart itself here. Close "
                                                    "it and start it again.", HTTPStatus.CONFLICT)
        if panel.runner.status() != "idle":
            raise PanelError("busy", "A run is already in progress. Stop it first.",
                             HTTPStatus.CONFLICT)
        self._send_json({})
        self.server.restart = True
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def _display(self):
        self._send_json(self.server.panel.display(self._body()))

    def _display_fix(self):
        self.server.panel.fix_display(self._body().get("fix"))
        self._send_json({})

    def _quit(self):
        self._send_json({})
        # shutdown() waits for serve_forever(), which is waiting for this request.
        threading.Thread(target=self.server.shutdown, daemon=True).start()


def open_server(port, panel, token=None):
    try:
        return PanelServer(port, panel, token)
    except OSError:
        if not port:
            raise
        print(f"Port {port} is in use; using another free port.", flush=True)
        return PanelServer(0, panel, token)
