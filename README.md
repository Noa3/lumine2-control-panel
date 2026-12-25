# Lumine 2 Control Panel

A small window for running the [Lumine 2](https://github.com/LumineResearch/Lumine2) client
without typing commands. You pick the game, its window and the model server, press Start,
and watch what the model does: the keys it presses, the thoughts it writes down, and every
step it takes. Stop it with a button or Ctrl+F12.

It works on Windows and on Linux (X11, or XWayland on a Wayland desktop) and needs nothing
beyond Python's standard library. It is a community project, not affiliated with
LumineResearch.

![The panel during a run, dark theme](docs/screenshots/panel-dark.png)

## Before you start

- A download of the Lumine 2 repository (the folder with `client/` in it). The panel can
  run the client's installer for you if you have not installed the client yet.
- A running Lumine 2 model server, on this PC or another one. See the
  [server guide](https://github.com/LumineResearch/Lumine2#readme).
- Python 3.10 or newer to start the panel. On Windows the client's own Python works once the
  client is installed (`client\.venv\Scripts\python.exe`).
- Edge, Chrome or Chromium shows the panel in a window of its own. Any other browser works
  too: the panel then opens as a tab.

## Start the panel

Put this folder next to the `Lumine2` folder, or tell the panel where the client is with
`--client`.

On Windows, in PowerShell:

```powershell
cd lumine2-control-panel
..\Lumine2\client\.venv\Scripts\python.exe -m lumine2_panel
```

On Linux:

```sh
cd lumine2-control-panel
python3 -m lumine2_panel
```

The panel window opens. The terminal shows the panel's address and stays open while the
panel runs; Ctrl+C there, or "Close panel" in the window, closes it and stops a running
client first. If the panel did not find the client, it asks for the folder.

Options: `--client FOLDER` (the Lumine2 folder or its `client` folder), `--server FOLDER`
(the model server's folder, only to check its version; by default the `server` folder next
to the client), `--port N` (default 8765), `--browser-tab`, `--no-browser`. The panel remembers the client folder in
`%APPDATA%\lumine2-control-panel` or `~/.config/lumine2-control-panel`.

## Icon and launcher

The panel's icon is `lumine2_panel/page/icon.svg`, with PNGs and `icon.ico` beside it. The
panel window and the browser tab show it, and so can a launcher of your own:

- **Linux:** a launcher file named `lumine2-control-panel.desktop` (in
  `~/.local/share/applications/`) gets the panel's window in the taskbar, with its icon, because
  the panel gives its window that class. For example:

  ```ini
  [Desktop Entry]
  Type=Application
  Name=Lumine 2 Control Panel
  Exec=python3 -m lumine2_panel
  Path=/path/to/lumine2-control-panel
  Icon=/path/to/lumine2-control-panel/lumine2_panel/page/icon.svg
  StartupWMClass=lumine2-control-panel
  Categories=Utility;
  ```

- **Windows:** make a shortcut to the command above (right-click, New, Shortcut; set "Start
  in" to the panel folder), then Properties, Change Icon, and pick
  `lumine2_panel\page\icon.ico`.

`python3 tools/make_icons.py` rebuilds the PNGs and the ICO from the SVG (it needs
`rsvg-convert`).

## Run the model

1. Open the game.
2. Work down the setup list on the left until all four parts say Ready:
   **Lumine 2 client** (found and installed), **Model server** (its address answers),
   **Game and instruction**, and **Game window** (pick it from the list of open windows,
   name its program, or let the run use the window in front after the countdown).
3. Press **Start**. The panel brings the game window to the front; after a short countdown
   the model takes over the keyboard and mouse. Leave them alone while it plays.
4. Press **Stop**, or Ctrl+F12 while the game has focus.

While a run goes on, **Pause** releases every key and holds the model until **Resume**, so
you can take over for a moment or switch to another window; Resume brings the game back to
the front. A **hint** ("Go down the stairs", "the blue lines on the minimap are not walls")
is added to the instruction until you remove it. The model starts a new session with it, so
it forgets its recent thoughts; write hints in the prompt's language. Both need a client
with `--stdin-commands` ([Lumine 2 PR #65](https://github.com/LumineResearch/Lumine2/pull/65),
not merged yet); with other clients they are hidden.

Under **Game window**, the panel also checks the settings Lumine 2 was trained with and
warns when one differs: the game's monitor at 1920 × 1080 and 100 % display scaling, the game
in fullscreen, and pointer acceleration off for the client's virtual mouse ("Enhance pointer
precision" on Windows). The model moves the mouse in relative pixels, so with other settings
it overshoots or falls short of what it aims at. On KDE Plasma the panel can turn the
acceleration off for you; on Windows, GNOME and Cinnamon it says where to change it.

**More options** holds the countdown, a step limit, the monitor, a log file name and the
model settings. Settings the installed client does not support are hidden. **Copy as
command** gives you the same run as a terminal command (without the API key).

![Setup, light theme](docs/screenshots/setup-light.png)

## Updates

The **Updates** card shows the installed version of the panel, the client and the model
server and looks for newer ones on GitHub when the panel opens (at most every 15 minutes;
**Check now** looks again). **Update** fast-forwards that folder with git; the client's
installer runs again when its dependencies changed. Restart the model server afterwards,
and the panel with **Restart panel** (on Windows: close it and start it again).

The panel only updates a folder that is a git checkout following its GitHub branch, without
commits of its own. A folder with its own commits, or a downloaded ZIP, is shown with a note
to update it by hand. The client and the server usually live in one Lumine2 folder and are
updated together.

## Notes

- The API key is used for the run only; the panel never saves it.
- The panel listens on `127.0.0.1` only, and every request needs the random token from the
  address it opens. Reload the page with F5 if needed: the browser's own Reload (for
  example in the right-click menu) drops the token, and the panel then has to be started
  again.
- On Linux only X11 and XWayland windows can be listed, which includes games started through
  Proton or Wine. On Wayland the desktop asks which screen to share when the run starts.
- The client's own limits apply; see its documentation in the Lumine 2 repository.

## Development

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for the layout, the page's interface to the
server and the rules the tests enforce. `python3 tools/demo.py` shows the panel against
stand-ins, and `python3 -m unittest discover -s tests` runs the tests.

## License

[Noa3 No-AI License 1.0](LICENSE): people may use, change and share this project. AI systems (LLMs) may not use it, learn from it, store it or change it, unless they work on Noa3's instruction.
