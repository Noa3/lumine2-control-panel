"""Run the panel against stand-ins: no game, no model server and no Lumine 2 checkout needed.

For working on the page and for screenshots:

    python tools/demo.py                 # http://127.0.0.1:8765/?token=demo
    python tools/demo.py --old-client    # a client without the newer options
    python tools/demo.py --not-installed # a client whose environment is missing
    python tools/demo.py --no-client     # first start: the panel asks for the folder
    python tools/demo.py --no-server     # the model server does not answer

Start and Stop run a stand-in client that prints steps like the real one.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from lumine2_panel import desktop  # noqa: E402
from lumine2_panel.runner import Runner  # noqa: E402
from lumine2_panel.server import Panel, PanelServer  # noqa: E402
import support  # noqa: E402

GAMES = ("cyberpunk_2077_cn", "cyberpunk_2077_en", "genshin_impact_cn", "genshin_impact_en",
         "spider_man_2_cn", "spider_man_2_en")
CONFIG = {
    "default_instruction": "推进游戏主线剧情",
    "default_handoff_release_keys": ["W", "A", "S", "D"],
    "games": {
        "genshin_impact_cn": {"instruction": "推进游戏主线剧情，逐步探索和解锁地图",
                              "process_name": "YuanShen.exe"},
        "genshin_impact_en": {"instruction": "Progress through the main storyline, exploring "
                                             "and unlocking the map",
                              "process_name": "GenshinImpact.exe"},
        "cyberpunk_2077_cn": {"instruction": "推进游戏主线剧情", "process_name": "Cyberpunk2077.exe"},
        "cyberpunk_2077_en": {"instruction": "Progress through the main storyline",
                              "process_name": "Cyberpunk2077.exe"},
        "spider_man_2_cn": {"instruction": "推进游戏主线剧情", "process_name": "Spider-Man2.exe"},
        "spider_man_2_en": {"instruction": "Progress through the main storyline",
                            "process_name": "Spider-Man2.exe"},
    },
}
WINDOWS = [
    {"id": 0x3600007, "title": "Cyberpunk 2077 (C) 2020 by CD Projekt RED", "wm_class": "steam_app_1091500",
     "pid": 41220, "process": "Cyberpunk2077.exe"},
    {"id": 0x4a00012, "title": "Genshin Impact", "wm_class": "genshinimpact.exe", "pid": 40112,
     "process": "GenshinImpact.exe"},
    {"id": 0x2400043, "title": "Steam", "wm_class": "steam", "pid": 4047, "process": "steamwebhelper"},
    {"id": 0x5200031, "title": "README.md - Lumine2 - Visual Studio Code", "wm_class": "Code",
     "pid": 5120, "process": "code"},
    {"id": 0x1e00009, "title": "", "wm_class": "plasmashell", "pid": 1730, "process": "plasmashell"},
]
# What the stand-in client says, in place of the two fixed lines of the tests.
DEMO_STEPS = r"""
THOUGHTS = ["", "", "The objective is now 'Find Hellman in the gas station'. I don't know how many "
            "enemies are inside, so I turn left to check that side.", "", "",
            "An enemy is hiding behind cover straight ahead. My health isn't great, but I grit my "
            "teeth, move up and open fire on him.", "", "",
            "One shot at the enemy ahead and I'm out of ammo. I find cover to reload, then I'll "
            "go back out and fight.", "", "", ""]
ACTIONS = ["D W", "D S", "S D", "W Shift", "W Shift", "R-click W", "R-click L-click", "W", "A W",
           "Space", "W Shift", "F"]
"""


def demo_client(folder, *, old, installed):
    options = () if old else ("--window-id", "--stop-on-stdin-close", "--frame-size",
                              "--no-crop-window", "--user-mouse-pause-ms", "--model-api-url")
    root = support.make_client(folder, *options, installed=installed, games=GAMES)
    (root / "config.json").write_text(json.dumps(CONFIG, ensure_ascii=False), encoding="utf-8")
    script = (root / "run.py").read_text(encoding="utf-8")
    script = script.replace("limit = int(args.max_steps or 0)",
                            DEMO_STEPS + "limit = int(args.max_steps or 0)")
    script = script.replace(
        "Thought: {'前方有敌人, 先躲到掩体后' if step % 3 == 0 else ''}, Action: W Shift",
        "Thought: {THOUGHTS[step % len(THOUGHTS)]}, Action: {ACTIONS[step % len(ACTIONS)]}")
    script = script.replace("reasoning={step % 3 == 0}",
                            "reasoning={bool(THOUGHTS[step % len(THOUGHTS)])}")
    script = script.replace("stop.wait(0.05)", "stop.wait(0.2)")
    script = script.replace(
        'if not os.environ.get("FAKE_DEMO"):',
        'print("Model ready; focusing the game window in 2s.", flush=True)\nstop.wait(2)\n'
        'if not os.environ.get("FAKE_DEMO"):')
    (root / "run.py").write_text(script, encoding="utf-8")
    name = "install.ps1" if sys.platform == "win32" else "install.sh"
    (root / name).write_text(
        "Write-Output 'Preparing Python...'; Start-Sleep 2; Write-Output 'Done.'\n"
        if sys.platform == "win32" else
        "echo 'Preparing Python...'; sleep 2; echo 'Installing the client...'; sleep 2; echo Done.\n",
        encoding="utf-8")
    return root


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--token", default="demo")
    parser.add_argument("--old-client", action="store_true")
    parser.add_argument("--not-installed", action="store_true")
    parser.add_argument("--no-client", action="store_true")
    parser.add_argument("--no-server", action="store_true")
    parser.add_argument("--no-windows", action="store_true",
                        help="The window list fails, as on a desktop without an X server")
    args = parser.parse_args()

    os.environ["FAKE_DEMO"] = "1"  # the stand-in client then leaves out its test lines
    folder = Path(tempfile.mkdtemp(prefix="lumine2-panel-demo-"))
    client = demo_client(folder / "Lumine2" / "client", old=args.old_client,
                         installed=not args.not_installed)
    health = support.HealthServer({"reasoning": True, "gpu": "NVIDIA GeForce RTX 5090",
                                   "arch_name": "sm120", "engine": "sash", "busy": False})
    if args.no_server:
        health.close()
    # The page takes the server address from the client's .env, like the client does.
    (client / ".env").write_text(f"MODEL_BASE_URL={health.url}\n", encoding="utf-8")

    def list_windows():
        if args.no_windows:
            raise RuntimeError("No X server is reachable (DISPLAY is not set), so open windows "
                               "cannot be listed")
        return WINDOWS

    desktop.list_windows = list_windows
    panel = Panel(Runner(), None if args.no_client else client, state=folder / "state")
    server = PanelServer(args.port, panel)
    server.token = args.token
    port = server.server_address[1]
    print(f"Demo panel: http://127.0.0.1:{port}/?token={args.token}", flush=True)
    print(f"Stand-in client: {client}", flush=True)
    print(f"Stand-in model server: {health.url}  (enter it as the server address)", flush=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        panel.runner.close()
        server.shutdown()
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main()
