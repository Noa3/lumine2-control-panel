"""Start the panel: find the client, serve the page, and show it."""

import argparse
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import webbrowser

from lumine2_panel import __version__
from lumine2_panel.client import find_client, resolve_client, state_directory
from lumine2_panel.runner import Runner, own_process_group
from lumine2_panel.server import Panel, open_server

DEFAULT_PORT = 8765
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
            process = subprocess.Popen([browser, f"--app={url}", "--window-size=1240,900"],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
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

    state = state_directory()
    client_root = find_client(args.client, settings_path=state / "settings.json")
    panel = Panel(Runner(), client_root, state=state)
    server = open_server(args.port, panel)
    # Closing the terminal or ending the session must stop a running client too.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)
    if client_root is None:
        print("No Lumine 2 client found yet; the panel will ask for its folder.", flush=True)
    else:
        print(f"Lumine 2 client: {client_root}", flush=True)
    print(f"Control panel: {server.url}", flush=True)
    print("Press Ctrl+C here to close the panel; a running client is stopped first.", flush=True)
    serve(server, open_with=None if args.no_browser else "tab" if args.browser_tab else "window")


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
