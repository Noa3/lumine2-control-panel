"""Tests for updates (git checkouts) and the display and mouse checks.

Run with: python -m unittest discover -s tests
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lumine2_panel import app, display, server as server_module, updates  # noqa: E402
from lumine2_panel.client import find_server, resolve_server  # noqa: E402
from lumine2_panel.runner import Runner  # noqa: E402
from lumine2_panel.server import Panel, open_server  # noqa: E402
import support  # noqa: E402

LINUX = sys.platform.startswith("linux")
HAS_GIT = shutil.which("git") is not None


def wait_for(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def git(folder, *arguments):
    environment = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.org",
                   "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.org",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    result = subprocess.run(["git", "-C", str(folder), *arguments], capture_output=True,
                            text=True, env=environment)
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(arguments)}: {result.stderr}")
    return result.stdout.strip()


class Repositories(unittest.TestCase):
    """An upstream repository on disk, a publisher clone and the user's checkout."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="lumine2-panel-updates-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull,
                                               "GIT_CONFIG_NOSYSTEM": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_upstream(self, files=None, name="repo"):
        base = self.folder / name
        base.mkdir()
        self.upstream = base / "upstream.git"
        git(base, "init", "--quiet", "--bare", "--initial-branch=main", str(self.upstream))
        self.publisher = base / "publisher"
        git(base, "clone", "--quiet", str(self.upstream), str(self.publisher))
        git(self.publisher, "checkout", "--quiet", "-B", "main")
        self.commit(files or {"README.md": "first\n"}, "First")
        self.checkout = base / "checkout"
        git(base, "clone", "--quiet", str(self.upstream), str(self.checkout))
        return self.checkout

    def commit(self, files, message, folder=None):
        folder = folder or self.publisher
        for name, text in files.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        git(folder, "add", "-A")
        git(folder, "commit", "--quiet", "-m", message)
        if folder.name == "publisher":
            git(folder, "push", "--quiet", "origin", "main")


@unittest.skipUnless(HAS_GIT, "git")
class InspectTests(Repositories):
    def test_a_fresh_checkout_is_current(self):
        checkout = self.make_upstream()
        state = updates.inspect(checkout)
        self.assertEqual(state["status"], "current")
        self.assertEqual(state["upstream"], "origin/main")
        self.assertEqual(state["branch"], "main")
        self.assertFalse(state["can_update"])
        self.assertEqual(len(state["installed"]["commit"]), 12)
        self.assertIsNone(state["fetch_error"])

    def test_new_upstream_commits_are_found_by_fetching(self):
        checkout = self.make_upstream()
        self.commit({"a.txt": "a"}, "Second")
        self.commit({"b.txt": "b"}, "Third")
        self.assertEqual(updates.inspect(checkout, fetch=False)["status"], "current")
        state = updates.inspect(checkout)
        self.assertEqual((state["status"], state["behind"], state["can_update"]), ("behind", 2, True))
        self.assertEqual(state["latest"]["subject"], "Third")
        # A subfolder of the checkout (the client folder) answers for the whole checkout.
        (checkout / "client").mkdir()
        self.assertEqual(updates.inspect(checkout / "client", fetch=False)["path"], str(checkout.resolve()))

    def test_own_commits_and_new_ones_are_left_to_the_user(self):
        checkout = self.make_upstream()
        self.commit({"a.txt": "a"}, "Upstream")
        self.commit({"mine.txt": "mine"}, "Mine", folder=checkout)
        state = updates.inspect(checkout)
        self.assertEqual((state["status"], state["ahead"], state["behind"]), ("diverged", 1, 1))
        self.assertFalse(state["can_update"])

    def test_own_commits_alone_are_current(self):
        checkout = self.make_upstream()
        self.commit({"mine.txt": "mine"}, "Mine", folder=checkout)
        state = updates.inspect(checkout)
        self.assertEqual((state["status"], state["ahead"]), ("current", 1))

    def test_folders_outside_git_and_missing_ones(self):
        plain = self.folder / "plain"
        plain.mkdir()
        self.assertEqual(updates.inspect(plain)["status"], "no_git")
        self.assertEqual(updates.inspect(None)["status"], "missing")
        local = self.folder / "local"
        git(self.folder, "init", "--quiet", str(local))
        self.assertEqual(updates.inspect(local)["status"], "no_upstream")

    def test_an_unreachable_remote_keeps_the_last_known_state(self):
        checkout = self.make_upstream()
        self.commit({"a.txt": "a"}, "Second")
        self.assertEqual(updates.inspect(checkout)["status"], "behind")
        git(checkout, "remote", "set-url", "origin", str(self.folder / "gone.git"))
        state = updates.inspect(checkout)
        self.assertEqual(state["status"], "behind")
        self.assertTrue(state["fetch_error"])

    def test_worktrees_of_one_repository_are_fetched_one_after_the_other(self):
        checkout = self.make_upstream()
        other = self.folder / "worktree"
        git(checkout, "worktree", "add", "--quiet", "-b", "second", str(other), "origin/main")
        git(other, "branch", "--quiet", "--set-upstream-to=origin/main")
        self.commit({"a.txt": "a"}, "Second")
        for _ in range(3):  # the race showed up now and then
            first, second = updates.inspect_all([checkout, other])
            self.assertEqual((first["fetch_error"], second["fetch_error"]), (None, None))
            self.assertEqual((first["status"], second["status"]), ("behind", "behind"))
        self.assertEqual(updates.common_directory(checkout), updates.common_directory(other))

    def test_local_changes_are_reported(self):
        checkout = self.make_upstream()
        (checkout / "README.md").write_text("edited\n", encoding="utf-8")
        self.assertTrue(updates.inspect(checkout, fetch=False)["dirty"])


@unittest.skipUnless(HAS_GIT, "git")
class ApplyTests(Repositories):
    def run_apply(self, *arguments, **options):
        output = []
        with mock.patch.object(updates, "_say", output.append):
            code = updates.apply(*arguments, **options)
        return code, "\n".join(output)

    def test_a_fast_forward_without_new_dependencies_does_not_install(self):
        checkout = self.make_upstream({"client/pyproject.toml": "v1\n", "client/run.py": "1\n"})
        self.commit({"client/run.py": "2\n"}, "Code only")
        marker = self.folder / "installed"
        installer = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
        code, output = self.run_apply(checkout, "origin/main", dependencies="client",
                                      installer=installer, after="All set.")
        self.assertEqual(code, 0, output)
        self.assertEqual((checkout / "client" / "run.py").read_text(), "2\n")
        self.assertFalse(marker.exists())
        self.assertTrue(output.endswith("All set."))

    def test_changed_dependencies_run_the_installer(self):
        checkout = self.make_upstream({"client/pyproject.toml": "v1\n", "server/pyproject.toml": "s1\n"})
        self.commit({"client/pyproject.toml": "v2\n", "server/pyproject.toml": "s2\n"}, "Deps")
        marker = self.folder / "installed"
        installer = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
        code, output = self.run_apply(checkout, "origin/main", dependencies="client",
                                      installer=installer, install_dir=checkout / "client")
        self.assertEqual(code, 0, output)
        self.assertTrue(marker.exists())
        self.assertIn("Changed dependency files: client/pyproject.toml\n", output)

    def test_without_an_installer_the_user_is_told_to_install(self):
        checkout = self.make_upstream({"server/install.sh": "1\n"})
        self.commit({"server/install.sh": "2\n"}, "Installer")
        code, output = self.run_apply(checkout, "origin/main", dependencies="server")
        self.assertEqual(code, 0, output)
        self.assertIn("run its install script again", output)

    def test_a_failing_installer_fails_the_update(self):
        checkout = self.make_upstream({"client/pyproject.toml": "v1\n"})
        self.commit({"client/pyproject.toml": "v2\n"}, "Deps")
        code, output = self.run_apply(checkout, "origin/main", dependencies="client",
                                      installer=[sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(code, 3, output)

    def test_conflicting_local_changes_stop_the_update_and_are_kept(self):
        checkout = self.make_upstream()
        self.commit({"README.md": "upstream\n"}, "Upstream edit")
        (checkout / "README.md").write_text("mine\n", encoding="utf-8")
        code, output = self.run_apply(checkout, "origin/main")
        self.assertNotEqual(code, 0)
        self.assertIn("by hand", output)
        self.assertEqual((checkout / "README.md").read_text(), "mine\n")

    def test_the_module_runs_from_the_command_line(self):
        checkout = self.make_upstream()
        self.commit({"a.txt": "a"}, "Second")
        result = subprocess.run([sys.executable, "-m", "lumine2_panel.updates", f"--repo={checkout}",
                                 "--upstream=origin/main", "--after=Restart it."],
                                cwd=updates.PACKAGE_PARENT, capture_output=True, text=True,
                                timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "Restart it.")
        self.assertTrue((checkout / "a.txt").exists())


@unittest.skipUnless(HAS_GIT, "git")
class PanelUpdateTests(Repositories):
    """The panel's /api/updates and /api/update with a Lumine2 checkout and its own checkout."""

    def setUp(self):
        super().setUp()
        self.lumine = self.make_upstream({"client/notes.txt": "1\n", "server/start.sh": "1\n"},
                                         name="lumine")
        self.lumine_publisher = self.publisher
        support.make_client(self.lumine / "client")  # untracked files, as after installing
        (self.lumine / "server" / "sash").mkdir(parents=True)
        # The panel's own checkout, so that no test asks GitHub.
        self.panel_checkout = self.make_upstream({"README.md": "panel\n"}, name="panel")
        self.panel_publisher = self.publisher
        patcher = mock.patch.object(updates, "PANEL_ROOT", self.panel_checkout)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, *, server_root=None, can_restart=False):
        runner = Runner()
        panel = Panel(runner, self.lumine / "client", state=self.folder / "state",
                      server_root=server_root, can_restart=can_restart)
        server = open_server(0, panel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(runner.close)
        self.server = server
        return server

    def json(self, path, body=None):
        address = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        headers = {"X-Lumine-Token": self.server.token}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(address, data=json.dumps(body).encode()
                                         if body is not None else None, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=120) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def parts(self, **body):
        status, answer = self.json("/api/updates", body)
        self.assertEqual(status, 200, answer)
        return {part["id"]: part for part in answer["components"]}, answer

    def test_the_server_in_the_clients_checkout_is_updated_with_it(self):
        self.start(server_root=self.lumine / "server")
        parts, answer = self.parts(fetch=True)
        self.assertEqual(set(parts), {"panel", "client", "server"})
        self.assertEqual(parts["client"]["status"], "current")
        self.assertEqual(parts["server"]["same_as"], "client")
        self.assertFalse(answer["restart_needed"])
        self.assertFalse(answer["can_restart"])

    def test_a_missing_server_folder_is_reported(self):
        self.start(server_root=None)
        parts, _ = self.parts(fetch=False)
        self.assertEqual(parts["server"]["status"], "missing")

    def test_new_versions_are_looked_for_at_most_every_few_minutes(self):
        self.start()
        self.parts(fetch=True)
        self.commit({"client/notes.txt": "2\n"}, "Client fix", folder=self.lumine_publisher)
        parts, _ = self.parts(fetch=True)  # too soon: not fetched again
        self.assertEqual(parts["client"]["status"], "current")
        parts, _ = self.parts(fetch=True, force=True)
        self.assertEqual((parts["client"]["status"], parts["client"]["behind"]), ("behind", 1))

    def test_an_update_runs_in_the_runner_and_fast_forwards(self):
        server = self.start(server_root=self.lumine / "server")
        self.commit({"client/notes.txt": "2\n"}, "Client fix", folder=self.lumine_publisher)
        self.parts(fetch=True, force=True)
        status, snapshot = self.json("/api/update", {"component": "client"})
        self.assertEqual(status, 200, snapshot)
        self.assertEqual(snapshot["kind"], "update")
        runner = server.panel.runner
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        final = runner.snapshot()
        self.assertEqual(final["exit_code"], 0, final["lines"])
        self.assertEqual(final["label"], "client")
        # The client and server share the checkout: the last line says to restart the server.
        self.assertIn("Restart the model server", final["message"])
        self.assertEqual((self.lumine / "client" / "notes.txt").read_text(), "2\n")
        parts, _ = self.parts(fetch=False)
        self.assertEqual(parts["client"]["status"], "current")

    def test_nothing_to_update_is_refused(self):
        self.start()
        status, answer = self.json("/api/update", {"component": "client"})
        self.assertEqual((status, answer["code"]), (409, "update_unavailable"))
        status, answer = self.json("/api/update", {"component": "everything"})
        self.assertEqual((status, answer["code"]), (400, "request"))

    def test_an_updated_panel_asks_for_a_restart(self):
        self.start()
        self.commit({"README.md": "panel 2\n"}, "Panel fix", folder=self.panel_publisher)
        parts, _ = self.parts(fetch=True, force=True)
        self.assertEqual(parts["panel"]["status"], "behind")
        self.assertEqual(self.json("/api/update", {"component": "panel"})[0], 200)
        runner = self.server.panel.runner
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        self.assertEqual(runner.snapshot()["exit_code"], 0, runner.snapshot()["lines"])
        _, answer = self.parts(fetch=False)
        self.assertTrue(answer["restart_needed"])


class RestartTests(unittest.TestCase):
    def test_the_arguments_keep_the_port_and_open_no_new_window(self):
        self.assertEqual(app.restart_arguments(["--client", "/c", "--port", "9000", "--browser-tab"], 8766),
                         ["--client", "/c", "--port=8766", "--no-browser"])
        self.assertEqual(app.restart_arguments(["--port=0", "--no-browser"], 41000),
                         ["--port=41000", "--no-browser"])

    def serve(self, can_restart):
        folder = Path(tempfile.mkdtemp(prefix="lumine2-panel-restart-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        runner = Runner()
        panel = Panel(runner, None, state=folder / "state", can_restart=can_restart)
        server = open_server(0, panel, token="kept-token")
        self.assertEqual(server.token, "kept-token")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)  # returns at once if the server already stopped
        self.addCleanup(runner.close)
        return server, thread

    def post(self, server, path):
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}{path}", data=b"{}",
            headers={"X-Lumine-Token": server.token, "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    @unittest.skipIf(sys.platform == "win32", "the panel does not restart itself on Windows")
    def test_a_restart_ends_the_server_and_marks_it(self):
        server, thread = self.serve(can_restart=True)
        self.assertEqual(self.post(server, "/api/restart")[0], 200)
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(server.restart)

    def test_a_panel_that_cannot_restart_says_so(self):
        server, _ = self.serve(can_restart=False)
        status, answer = self.post(server, "/api/restart")
        self.assertEqual((status, answer["code"]), (409, "restart_unsupported"))
        self.assertFalse(server.restart)


class ServerFolderTests(unittest.TestCase):
    def test_the_server_folder_is_found_next_to_the_client(self):
        folder = Path(tempfile.mkdtemp(prefix="lumine2-panel-server-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "Lumine2" / "server" / "sash").mkdir(parents=True)
        (folder / "Lumine2" / "server" / "start.sh").write_text("", encoding="utf-8")
        (folder / "Lumine2" / "client").mkdir()
        expected = (folder / "Lumine2" / "server").resolve()
        self.assertEqual(resolve_server(folder / "Lumine2"), expected)
        self.assertIsNone(resolve_server(folder / "Lumine2" / "client"))
        self.assertEqual(find_server(None, folder / "Lumine2" / "client", environment={}), expected)
        self.assertEqual(find_server(None, None, environment={"LUMINE2_SERVER": str(folder / "Lumine2")}),
                         expected)
        self.assertIsNone(find_server(None, None, environment={}))


class EvaluateTests(unittest.TestCase):
    MONITOR = {"name": "DP-4", "width": 1920, "height": 1080, "scale": 1.0,
               "area": (3440, 0, 1920, 1080)}
    FULL = {"x": 3440, "y": 0, "width": 1920, "height": 1080}
    FLAT = {"kind": "kde", "flat": True, "speed": 0.0, "fixable": True}

    def codes(self, **facts):
        return [(check["code"], check["level"]) for check in display.evaluate(facts)]

    def test_the_trained_setup_has_no_notes(self):
        self.assertEqual(self.codes(monitor=self.MONITOR, window=self.FULL, mouse=self.FLAT), [])

    def test_resolution_scaling_and_a_small_window_are_named(self):
        monitor = {**self.MONITOR, "width": 3840, "height": 2160, "scale": 1.5,
                   "area": (3440, 0, 2560, 1440)}
        window = {"x": 3500, "y": 50, "width": 1280, "height": 720}
        checks = display.evaluate({"monitor": monitor, "window": window, "mouse": self.FLAT})
        self.assertEqual([check["code"] for check in checks], ["resolution", "scaling", "windowed"])
        self.assertEqual(checks[0]["details"], {"monitor": "DP-4", "width": 3840, "height": 2160})
        self.assertEqual(checks[1]["details"]["percent"], 150)
        self.assertEqual(checks[2]["details"]["monitor_width"], 2560)

    def test_a_maximized_window_counts_as_filling_the_screen(self):
        window = {**self.FULL, "height": 1050}  # a panel at the screen edge
        self.assertEqual(self.codes(monitor=self.MONITOR, window=window, mouse=self.FLAT), [])

    def test_acceleration_per_desktop(self):
        checks = display.evaluate({"mouse": {**self.FLAT, "flat": False}})
        self.assertEqual((checks[0]["code"], checks[0]["fix"]), ("acceleration_kde", "acceleration"))
        self.assertEqual(self.codes(mouse={**self.FLAT, "speed": 0.4}), [("acceleration_kde", "warn")])
        self.assertEqual(self.codes(mouse={"kind": "gnome", "flat": False, "speed": 0, "fixable": False}),
                         [("acceleration_gnome", "warn")])
        self.assertEqual(self.codes(mouse={"kind": "unknown"}), [("acceleration_unknown", "info")])
        self.assertEqual(self.codes(mouse={"kind": "windows", "flat": False, "speed": 10}),
                         [("acceleration_windows", "warn")])
        self.assertEqual(self.codes(mouse={"kind": "windows", "flat": True, "speed": 14}),
                         [("mouse_speed_windows", "warn")])

    def test_gnome_and_cinnamon_are_read_from_their_own_schema(self):
        asked = []

        def run(command, timeout=None):
            asked.append(command[2])
            return "'default'" if command[3] == "accel-profile" else "0.0"

        for desktop, kind, schema in (("ubuntu:GNOME", "gnome", "org.gnome.desktop.peripherals.mouse"),
                                      ("X-Cinnamon", "cinnamon",
                                       "org.cinnamon.desktop.peripherals.mouse")):
            asked.clear()
            with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": desktop}), \
                    mock.patch.object(display, "_run", run):
                self.assertEqual(display._linux_mouse(),
                                 {"kind": kind, "flat": False, "speed": 0.0, "fixable": False})
            self.assertEqual(set(asked), {schema})

    def test_without_a_window_the_monitor_is_not_judged(self):
        self.assertEqual(self.codes(window_unknown=True, mouse=self.FLAT), [("no_window", "info")])

    def test_every_check_has_a_text_in_every_language(self):
        strings = json.loads((server_module.PAGE_ROOT / "strings.json").read_text(encoding="utf-8"))
        source = Path(display.__file__).read_text(encoding="utf-8")
        import re
        codes = set(re.findall(r'_check\("([a-z_]+)"', source))
        codes |= {f"acceleration_{kind}" for kind in ("kde", "gnome", "cinnamon", "windows")}
        for language, texts in strings.items():
            for code in codes:
                self.assertIn(f"display.{code}", texts, language)
            self.assertIn("display.fix.acceleration", texts, language)


class LinuxSettingsTests(unittest.TestCase):
    def test_kwins_screens_are_read_from_its_support_information(self):
        text = ("Screens\n=======\nNumber of Screens: 2\n\nScreen 0:\n---------\nName: DP-3\n"
                "Enabled: 1\nGeometry: 0,0,3440x1440\nScale: 1\nScreen 1:\n---------\nName: DP-4\n"
                "Enabled: 1\nGeometry: 3440,0,2560x1440\nPhysical size: 600x340mm\nScale: 1.5\n\n"
                "Compositing\n===========\n")
        self.assertEqual(display.kwin_screens(text), {"DP-3": (3440, 1440, 1.0),
                                                      "DP-4": (2560, 1440, 1.5)})
        self.assertEqual(display._gdbus_string("('Screen 0:\\nName: X',)"), "Screen 0:\nName: X")

    def test_kdes_setting_for_the_virtual_mouse_is_read_from_kcminputrc(self):
        folder = Path(tempfile.mkdtemp(prefix="lumine2-panel-kde-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.assertEqual(display.kde_mouse_settings(folder), (False, 0.0))  # no file: adaptive
        (folder / "kcminputrc").write_text(
            "[Libinput][0][0][Other Mouse]\nPointerAccelerationProfile=1\n\n"
            "[Libinput][19506][1][Lumine2 virtual input]\nPointerAccelerationProfile=2\n",
            encoding="utf-8")
        self.assertEqual(display.kde_mouse_settings(folder), (False, 0.0))
        (folder / "kcminputrc").write_text(
            "[Libinput][19506][1][Lumine2 virtual input]\nPointerAcceleration=0.2\n"
            "PointerAccelerationProfile=1\n", encoding="utf-8")
        self.assertEqual(display.kde_mouse_settings(folder), (True, 0.2))

    @unittest.skipUnless(LINUX and shutil.which("Xvfb"), "Xvfb")
    def test_the_game_windows_monitor_is_found_through_x11(self):
        x = support.XServer()
        self.addCleanup(x.stop)
        window = x.window(title="Game")
        with mock.patch.dict(os.environ, {"DISPLAY": x.name, "XDG_CURRENT_DESKTOP": "XFCE",
                                          "WAYLAND_DISPLAY": "", "XDG_SESSION_TYPE": "x11"}):
            geometry, monitors = display._x11_window_and_monitors(window)
            facts = display._linux_facts(window)
        self.assertEqual((geometry["width"], geometry["height"]), (64, 64))
        self.assertEqual(len(monitors), 1)
        self.assertEqual(monitors[0][1:], (0, 0, 640, 480))
        self.assertEqual([check["code"] for check in display.evaluate(facts)],
                         ["resolution", "windowed", "acceleration_unknown"])


class DisplayApiTests(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp(prefix="lumine2-panel-display-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        runner = Runner()
        self.server = open_server(0, Panel(runner, None, state=folder / "state"))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(runner.close)

    def post(self, path, body):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}{path}", data=json.dumps(body).encode(),
            headers={"X-Lumine-Token": self.server.token, "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_the_chosen_window_is_checked(self):
        answer = {"checks": [{"code": "scaling", "level": "warn", "details": {}, "fix": None}]}
        with mock.patch.object(display, "check", return_value=answer) as checked:
            self.assertEqual(self.post("/api/display", {"target": "window", "window_id": 42}),
                             (200, answer))
            checked.assert_called_once_with(42)
            self.post("/api/display", {"target": "manual"})
            checked.assert_called_with(None)

    def test_a_failed_check_is_an_answer_not_an_error(self):
        with mock.patch.object(display, "check", side_effect=RuntimeError("no X server")):
            self.assertEqual(self.post("/api/display", {"target": "manual"}),
                             (200, {"checks": [], "error": "no X server"}))

    def test_a_failed_fix_names_the_reason(self):
        with mock.patch.object(display, "fix", return_value="gdbus is not installed"):
            status, answer = self.post("/api/display/fix", {"fix": "acceleration"})
        self.assertEqual((status, answer["code"], answer["details"]["reason"]),
                         (409, "display_fix", "gdbus is not installed"))
        with mock.patch.object(display, "fix", return_value=None):
            self.assertEqual(self.post("/api/display/fix", {"fix": "acceleration"}), (200, {}))


if __name__ == "__main__":
    unittest.main()
