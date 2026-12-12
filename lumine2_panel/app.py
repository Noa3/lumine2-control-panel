"""Start the panel: find the client, serve the page, and show it."""

import argparse
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import webbrowser

from lumine2_panel import __version__
from lumine2_panel.client import find_client, find_server, resolve_client, resolve_server, \
    state_directory
from lumine2_panel.runner import Runner, own_process_group
from lumine2_panel.server import Panel, open_server

DEFAULT_PORT = 8765
# Hands the access token to the panel that replaces this one after an update.
TOKEN_VARIABLE = "LUMINE2_PANEL_TOKEN"
# The window class of the panel's window on Linux (WM_CLASS, Wayland app id). A launcher named
# `lumine2-control-panel.desktop` then owns the window, with its icon and name, in the taskbar.
WINDOW_CLASS = "lumine2-control-panel"
# Browsers that can show a page in a window of its own (--app=URL).
APP_BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
                "brave-browser", "microsoft-edge", "microsoft-edge-stable", "msedge", "chrome")


def windows_browser_paths(environment):
    """Where Edge and Chrome are installed on Windows, outside PATH."""
    roots = (environment.get(name) for name in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData"))
    for root in filter(None, roots):
        for relative in (("Microsoft", "Edge", "Application", "msedge.exe"),
                         ("Google", "Chrome", "Application", "chrome.exe")):
            yield Path(root, *relative)


def app_browser():
    """A Chromium-family browser, which can show the panel in a window of its own."""
    for name in APP_BROWSERS:
        path = shutil.which(name)
        if path:
            return path
    if os.name == "nt":
        for candidate in windows_browser_paths(os.environ):
            if candidate.is_file():
                return str(candidate)
    return None


def open_panel(url, *, app_window=True):
    """Show the panel: in a window of its own where possible, else in the default browser.

    Returns "window", "tab", or None if nothing could be opened.
    """
    browser = app_browser() if app_window else None
    if browser:
        try:
            command = [browser, f"--app={url}", "--window-size=1240,900"]
            if os.name != "nt":
                command.append(f"--class={WINDOW_CLASS}")
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, **own_process_group())
        except OSError:
            pass
        else:
            # The launcher often exits at once, handing over to a running
            # browser; collect it so that it does not linger as a zombie.
            threading.Thread(target=process.wait, name="panel-browser", daemon=True).start()
            return "window"
    return "tab" if webbrowser.open(url) else None


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="lumine2-panel",
        description="Open the Lumine 2 control panel: choose the game and its window, then "
                    "start and stop the client. Press Ctrl+C to close the panel.")
    parser.add_argument("--client", metavar="FOLDER",
                        help="The Lumine2 folder, or the client folder inside it (default: "
                             "LUMINE2_CLIENT, the folder used last time, then folders nearby)")
    parser.add_argument("--server", metavar="FOLDER",
                        help="The model server's folder, only to check its version (default: "
                             "LUMINE2_SERVER, then the server folder next to the client)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="Local port (default: %(default)s; 0 picks a free one)")
    parser.add_argument("--browser-tab", action="store_true",
                        help="Open the panel in the default browser instead of a window of its own")
    parser.add_argument("--no-browser", action="store_true",
                        help="Print the panel address without opening it")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.client and resolve_client(args.client) is None:
        parser.error(f"--client: {args.client} is not a Lumine 2 client (no run.py, "
                     "lumine2_client and prompts/games in it or in its client folder)")
    if args.server and resolve_server(args.server) is None:
        parser.error(f"--server: {args.server} is not a Lumine 2 server folder (no start.sh "
                     "or start.ps1 and sash in it or in its server folder)")
    # Taken out of the environment, so that no child (the client) inherits it.
    token = os.environ.pop(TOKEN_VARIABLE, None)

    state = state_directory()
    client_root = find_client(args.client, settings_path=state / "settings.json")
    server_root = find_server(args.server, client_root)
    panel = Panel(Runner(), client_root, state=state, server_root=server_root, can_restart=True)
    server = open_server(args.port, panel, token)
    # Closing the terminal or ending the session must stop a running client too.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)
    if client_root is None:
        print("No Lumine 2 client found yet; the panel will ask for its folder.", flush=True)
    else:
        print(f"Lumine 2 client: {client_root}", flush=True)
    if server_root is not None:
        print(f"Lumine 2 server (for its version): {server_root}", flush=True)
    print(f"Control panel: {server.url}", flush=True)
    print("Press Ctrl+C here to close the panel; a running client is stopped first.", flush=True)
    serve(server, open_with=None if args.no_browser else "tab" if args.browser_tab else "window")
    if server.restart:
        restart(argv if argv is not None else sys.argv[1:], server)


def restart_arguments(argv, port):
    """The panel's arguments for starting it again on the same port, without a new window."""
    kept, skip = [], False
    for argument in argv:
        if skip:
            skip = False
        elif argument == "--port":
            skip = True
        elif argument.startswith("--port=") or argument in ("--no-browser", "--browser-tab"):
            continue
        else:
            kept.append(argument)
    return [*kept, f"--port={port}", "--no-browser"]


def restart(argv, server):
    """Replace this process with a fresh panel, after an update of the panel itself.

    The new panel answers on the same address with the same token, so the page
    that asked for the restart reconnects and loads the new version.
    """
    print("Restarting the control panel.", flush=True)
    environment = dict(os.environ)
    environment[TOKEN_VARIABLE] = server.token
    root = str(Path(__file__).resolve().parent.parent)
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, [root, environment.get("PYTHONPATH")]))
    arguments = restart_arguments(argv, server.server_address[1])
    os.execve(sys.executable, [sys.executable, "-m", "lumine2_panel", *arguments], environment)


def serve(server, *, open_with=None):
    """Answer requests until Ctrl+C or the page's close button, then stop the client."""
    try:
        if open_with and open_panel(server.url, app_window=open_with == "window") is None:
            print("No browser could be opened; open the address above yourself.", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print("Closing the control panel.", flush=True)
        server.panel.runner.close()
        server.server_close()


if __name__ == "__main__":
    main()
