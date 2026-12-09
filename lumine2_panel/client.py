"""The Lumine 2 client the panel drives: where it is, what it offers, how to run it.

The panel never imports the client. It reads the client's files (game prompts,
config.json, .env) and asks its command line for the options it understands,
so one panel works with different versions of the client.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

HELP_SECONDS = 30
OPTION = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]+")
DEFAULT_SERVER_URL = "http://localhost:8000"
DEFAULT_MODEL = "Lumine2"
# Where a checkout of LumineResearch/Lumine2 usually is, seen from the panel's folder.
NEARBY = ("client", "Lumine2/client", "lumine2/client", "../client", "../Lumine2/client",
          "../lumine2/client", "../Lumine2-main/client")


def state_directory(environment=None):
    """The folder for what the panel remembers between starts."""
    environment = os.environ if environment is None else environment
    if sys.platform == "win32":
        base = environment.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    else:
        base = environment.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "lumine2-control-panel"


def resolve_client(path):
    """The client folder for a path to it or to the repository around it, or None."""
    if not path:
        return None
    path = Path(path).expanduser()
    for candidate in (path, path / "client"):
        if ((candidate / "run.py").is_file() and (candidate / "lumine2_client").is_dir()
                and (candidate / "prompts" / "games").is_dir()):
            return candidate.resolve()
    return None


def resolve_server(path):
    """The model server folder for a path to it or to the repository around it, or None."""
    if not path:
        return None
    path = Path(path).expanduser()
    for candidate in (path, path / "server"):
        if ((candidate / "start.sh").is_file() or (candidate / "start.ps1").is_file()) \
                and (candidate / "sash").is_dir():
            return candidate.resolve()
    return None


def find_server(explicit=None, client_root=None, *, environment=None):
    """Find the model server's folder: the given path, LUMINE2_SERVER, then next to the client.

    The panel only reads its version; the server itself may run anywhere.
    """
    environment = os.environ if environment is None else environment
    candidates = [explicit, environment.get("LUMINE2_SERVER")]
    if client_root is not None:
        candidates.append(Path(client_root).parent / "server")
    for candidate in candidates:
        found = resolve_server(candidate)
        if found is not None:
            return found
    return None


def find_client(explicit=None, *, environment=None, start=None, settings_path=None):
    """Find the client: the given path, LUMINE2_CLIENT, the remembered one, then nearby folders."""
    environment = os.environ if environment is None else environment
    remembered = None
    try:
        remembered = json.loads(Path(settings_path).read_text(encoding="utf-8")).get("client")
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    starts = [Path(start) if start else Path.cwd(), Path(__file__).resolve().parent.parent]
    candidates = [explicit, environment.get("LUMINE2_CLIENT"), remembered]
    candidates += [base / relative for base in starts for relative in NEARBY]
    for candidate in candidates:
        found = resolve_client(candidate)
        if found is not None:
            return found
    return None


class Client:
    """One checkout of the Lumine 2 client."""

    def __init__(self, root):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._options = None  # (stamp, options, error)

    @property
    def python(self):
        """The interpreter of the client's own environment, or None before it is installed."""
        relative = ("Scripts", "python.exe") if sys.platform == "win32" else ("bin", "python")
        path = self.root.joinpath(".venv", *relative)
        return path if path.is_file() else None

    @property
    def installer(self):
        """The command that sets up the client's environment, or None if it has none."""
        if sys.platform == "win32":
            script = self.root / "install.ps1"
            # With -File, Windows PowerShell writes to a pipe in the console's legacy code page,
            # which turns the script's Chinese lines into "?". Switch the output to UTF-8 first;
            # "exit $LASTEXITCODE" passes on the script's own exit code as -File would.
            quoted = str(script).replace("'", "''")
            command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                       "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                       f"$global:LASTEXITCODE = 0; & '{quoted}'; exit $LASTEXITCODE"]
        else:
            script = self.root / "install.sh"
            command = ["bash", str(script)]
        return command if script.is_file() else None

    def games(self):
        """Prompt names in prompts/games/, as the client lists them."""
        return sorted((path.stem for path in (self.root / "prompts" / "games").glob("*.txt")),
                      key=str.casefold)

    def config(self):
        """(config, error): config.json as far as the panel needs it."""
        path = self.root / "config.json"
        try:
            config = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(config, dict) or not isinstance(config.get("games", {}), dict):
                raise ValueError("expected a JSON object with a games object")
        except (OSError, ValueError) as exc:
            return {"games": {}}, f"{path}: {exc}"
        config.setdefault("games", {})
        return config, None

    def game_entries(self):
        config, error = self.config()
        entries = []
        for game in self.games():
            settings = config["games"].get(game)
            settings = settings if isinstance(settings, dict) else {}
            instruction = settings.get("instruction", config.get("default_instruction", ""))
            process_name = settings.get("process_name", "")
            entries.append({"name": game,
                            "instruction": instruction if isinstance(instruction, str) else "",
                            "process_name": process_name if isinstance(process_name, str) else ""})
        return entries, error

    def options(self):
        """(options, error): the command-line options this client version understands.

        They are read from the client's --help. The answer is kept until the
        client's command-line module changes.
        """
        python = self.python
        if python is None:
            return frozenset(), "not_installed"
        cli = self.root / "lumine2_client" / "cli.py"
        try:
            stamp = (str(python), cli.stat().st_mtime_ns)
        except OSError:
            stamp = (str(python), None)
        with self._lock:
            if self._options is None or self._options[0] != stamp:
                self._options = (stamp, *self._read_options(python))
            return self._options[1], self._options[2]

    def _read_options(self, python):
        try:
            result = subprocess.run(
                [str(python), "run.py", "--help"], cwd=self.root, capture_output=True,
                encoding="utf-8", errors="replace", timeout=HELP_SECONDS,
                stdin=subprocess.DEVNULL, env=utf8_environment(os.environ))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return frozenset(), f"{type(exc).__name__}: {exc}"
        if result.returncode != 0:
            lines = (result.stderr or result.stdout).strip().splitlines()
            return frozenset(), lines[-1] if lines else f"exit code {result.returncode}"
        return frozenset(OPTION.findall(result.stdout)), None

    def model_defaults(self, environment=None):
        """What the client would use without the panel: environment first, then .env."""
        environment = dict(os.environ if environment is None else environment)
        for name, value in read_dotenv(self.root / ".env").items():
            environment.setdefault(name, value)

        def first(*names, default=""):
            return next((environment[name] for name in names if environment.get(name)), default)

        url = first("MODEL_API_URL", "MODEL_BASE_URL", default=DEFAULT_SERVER_URL).rstrip("/")
        for suffix in ("/chat/completions", "/v1"):
            url = url.removesuffix(suffix)
        return {"server_url": url, "model_name": first("MODEL_NAME", default=DEFAULT_MODEL),
                "request_timeout": first("MODEL_TIMEOUT", default="60"),
                "max_tokens": first("MODEL_MAX_TOKENS", default="512"),
                "api_key_set": bool(first("MODEL_API_KEY"))}

    def focus_free_config(self, game, target):
        """Write a copy of config.json in which `game` names no process, and return its path.

        The client focuses the process named in config.json. A run that should
        use the window in front needs a config without that name, and older
        clients have no option to ignore it.
        """
        config, error = self.config()
        if error:
            raise ValueError(error)
        settings = config["games"].get(game)
        if not isinstance(settings, dict) or "process_name" not in settings:
            return None
        config["games"][game] = {name: value for name, value in settings.items()
                                 if name != "process_name"}
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        return target


def read_dotenv(path):
    """KEY=VALUE lines of a .env file; comments, export prefixes and quotes are handled."""
    values = {}
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name.strip():
            values[name.strip()] = value
    return values


def utf8_environment(environment):
    """An environment in which a Python child writes UTF-8, whatever the system code page.

    The panel reads the client's output as UTF-8. Without this, a client on
    Windows writes in the ANSI code page (CP1252, CP936): a Chinese
    instruction or window title then fails to print or arrives garbled. Only
    the standard streams are changed, not how the client reads its files.
    """
    return {**environment, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
