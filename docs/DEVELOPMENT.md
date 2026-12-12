# Development

The panel is a small local web server (standard library only) and one page. It never imports
the Lumine 2 client: it reads the client's files and runs `run.py` with the client's own Python.

## Layout

| Path | Purpose |
|---|---|
| `lumine2_panel/app.py` | Command line, finding the client, opening the browser window |
| `lumine2_panel/server.py` | HTTP server, access checks, settings → client arguments |
| `lumine2_panel/client.py` | The client checkout: games, `config.json`, `.env`, supported options |
| `lumine2_panel/runner.py` | Runs the client (or its installer), follows its output, stops it |
| `lumine2_panel/desktop.py` | Open windows (user32 / libX11) and the Ctrl+F12 stop hotkey |
| `lumine2_panel/display.py` | Display and mouse checks (resolution, scaling, fullscreen, pointer acceleration), KDE fix |
| `lumine2_panel/updates.py` | Versions of the panel, client and server checkouts; run as a module, one fast-forward update |
| `lumine2_panel/page/` | `index.html`, its style and script, and `strings.json` (all texts) |
| `lumine2_panel/page/icon*` | The icon: `icon.svg` is the source, the PNGs and `icon.ico` come from `tools/make_icons.py` |
| `tests/` | `python -m unittest discover -s tests` |
| `tools/demo.py` | The panel against stand-ins, for working on the page |

## Working on the page

```
python tools/demo.py            # http://127.0.0.1:8765/?token=demo
```

`--old-client`, `--not-installed`, `--no-client`, `--no-server` and `--no-windows` show the
other states. Start and Stop run a stand-in client that prints steps like the real one.

Rules the tests enforce:

- The page loads only its own files from `/assets/<name>` (files next to `index.html`), and
  nothing from the network. The content security policy has no `unsafe-inline`: no `<style>`
  blocks, no inline scripts, no `style=""` or `on...=""` attributes. Set styles through classes,
  or through the CSSOM (`element.style.setProperty`) for computed values.
- No `innerHTML`: build nodes with `createElement` and `textContent`. Window titles, client
  output and model thoughts are untrusted text.
- Every text is in `strings.json`, in every language, with the same `{placeholders}`.
  Elements name their text with `data-i18n="key"` (or `data-i18n-placeholder`,
  `data-i18n-title`, `data-i18n-aria`).
- Every `PanelError` code the page can receive has a text `error.<code>`.

## Interface between page and server

Every `/api/` request carries the header `X-Lumine-Token` with the token from the page
address (`?token=`). `POST` bodies are JSON objects. A refusal is
`{"error": "<English text>", "code": "<code>", "details": {...}}` with a 4xx status.

| Request | Answer |
|---|---|
| `GET /api/options` | `version`, `platform` (`windows`/`linux`), `session` (`wayland`/`x11`/null), `can_browse`, `client`, `games`, `config_error`, `defaults`, `strings` |
| `POST /api/client` `{path}` | Use this client folder from now on; answers like `/api/options` |
| `POST /api/browse` `{title}` | Show the desktop's folder dialog: `{path}` is the folder, `""` if cancelled, null where no dialog exists (`can_browse` in the options says so beforehand) |
| `POST /api/install` | Run the client's install script; answers like `/api/state` |
| `GET /api/windows` | `{windows: [{id, title, wm_class, pid, process}], error?}` topmost first |
| `POST /api/check-server` `{server_url}` | `{ok, code, address, message, detail?, gpu?, arch_name?, engine?, busy?}`; `code` is `instant`, `reasoning`, `unreachable` or `other` |
| `POST /api/command` settings | `{command}`: the same run as a terminal command, without the API key |
| `POST /api/start` settings | Start the client; answers like `/api/state` |
| `POST /api/stop` | Ask the running child to stop; answers like `/api/state` |
| `GET /api/state?after=N&after_step=M` | See below |
| `POST /api/display` `{target, window_id, process_name}` | `{checks: [{code, level, details, fix}], error?}` for the run's game window |
| `POST /api/display/fix` `{fix}` | Apply a check's `fix` (`acceleration`: KDE only); `{}` or a refusal `display_fix` |
| `POST /api/updates` `{fetch, force}` | `{components: [...], fetched_at, restart_needed, can_restart}`, see below |
| `POST /api/update` `{component}` | Update `panel`, `client` or `server` in the runner; answers like `/api/state` |
| `POST /api/restart` | Replace the panel process with a fresh one on the same address and token (not on Windows) |
| `POST /api/quit` | Stop the client and close the panel |

The options also carry `instance` (changes when the panel restarts) and `can_restart`.

`client` in the options: `{found, path, installed, can_install, options, error}`. `options`
lists the command-line options this client version understands (for example `--window-id`,
`--stop-on-stdin-close`, `--frame-size`, `--no-crop-window`, `--user-mouse-pause-ms`); the
page shows a setting only where the client has the option. `games` is
`[{name, instruction, process_name}]`; `defaults` is
`{server_url, model_name, request_timeout, max_tokens, api_key_set}` or null without a client.

Settings for `start` and `command`:

| Field | Meaning |
|---|---|
| `game`, `instruction` | Required |
| `target` | `window` (with `window_id`), `process` (with `process_name`) or `manual` |
| `start_delay` (0–600 s), `max_steps` (0 = no limit), `monitor_index` (1–16) | Required numbers |
| `server_url` | Required, `http://` or `https://` |
| `log_name` | Optional file name in the client's `execution_data/` |
| `model_name`, `api_key`, `request_timeout`, `max_tokens` | Optional; empty keeps the client's default |
| `frame_size` (`1280x720`, …, `auto`), `crop_window` (false = whole monitor), `mouse_pause_ms` | Optional; ignored for clients without the option |

State: `{status, run, kind, label, exit_code, steps, message, stopped_by_panel, started_at,
ended_at, lines, next_line, step_records}`.

- `status`: `idle`, `running` or `stopping`. `kind`: `client`, `install` or `update`. `run` counts
  started runs, so a page can tell a new run from the one it was following.
- `lines`: output lines numbered `after` or later; ask again with `after=next_line`.
- `step_records`: steps after `after_step`, each
  `{step, time, reasoning, status, thought, action, error}`, parsed from the client's step lines.
- `exit_code` is null while a child runs. After a stop from the panel `stopped_by_panel` is true.

## Display checks

`code` names the page's text `display.<code>`: `resolution`, `scaling`, `windowed`,
`no_window` (no game window chosen), `acceleration_kde`, `acceleration_gnome`, `acceleration_cinnamon`,
`acceleration_windows`, `acceleration_unknown` and `mouse_speed_windows`. `level` is `warn`
or `info`; no check means the setting matches training. `display.evaluate()` judges gathered
facts, so the rules are tested without a desktop.

## Updates

Each component is `{id, status, path, folder, branch, upstream, behind, ahead, dirty,
installed, latest, can_update, error, fetch_error, same_as?}`. `status` is `current`,
`behind` (a fast-forward brings `behind` new commits), `diverged` (own commits too: left to
the user), `no_upstream`, `no_git`, `missing` or `error`. `same_as: "client"` marks a server
in the client's checkout. `fetch=false` reads the checkouts without asking GitHub; with
`fetch=true` GitHub is asked at most every 15 minutes unless `force`. Worktrees of one
repository are fetched one after the other (parallel fetches fail to lock shared refs).

An update runs `python -m lumine2_panel.updates` in the runner: `git fetch`, `git merge
--ff-only`, then the client's installer if a dependency file under the client folder changed
(`pyproject.toml`, `install.sh`, ...). Its last output line is the result the page shows.

## How a client is stopped

| Client | Stop |
|---|---|
| Has `--stop-on-stdin-close` | Its standard input is closed. It also stops if the panel dies. |
| Linux, without the option | Ctrl+C (`SIGINT`) |
| Windows, without the option | The panel presses Ctrl+F12, the client's stop hotkey |

After 10 s without an exit the process is ended.
