"""Tests for the panel. Run with: python -m unittest discover -s tests"""

import base64
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lumine2_panel import app, client as client_module, desktop, server as server_module  # noqa: E402
from lumine2_panel.client import Client, find_client, read_dotenv, resolve_client  # noqa: E402
from lumine2_panel.runner import PanelError, Runner, SashFeed, action_label, parse_step  # noqa: E402
from lumine2_panel.server import (Panel, check_server, client_run, command_line,  # noqa: E402
                                  direct_loopback_environment, is_loopback, open_server)
import support  # noqa: E402

LINUX = sys.platform.startswith("linux")
BASE = {"game": "alpha_en", "instruction": "Reach the gate", "target": "manual",
        "start_delay": 0, "max_steps": 0, "monitor_index": 1,
        "server_url": "http://127.0.0.1:8000"}


def wait_for(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


class TemporaryFolder(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="lumine2-panel-test-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)


class StepLineTests(unittest.TestCase):
    def test_a_step_line_is_split_into_its_fields(self):
        step = parse_step("[2026-12-08 12:00:01.250] Step: 7, reasoning=True, status=executed, "
                          "Thought: Enemy ahead, take cover, Action: W Shift")
        self.assertEqual(step, {"step": 7, "time": "2026-12-08 12:00:01.250", "reasoning": True,
                                "status": "executed", "thought": "Enemy ahead, take cover",
                                "action": "W Shift", "error": ""})

    def test_an_empty_thought_and_an_error_are_kept_apart(self):
        step = parse_step("[t] Step: 2, reasoning=False, status=failed, Thought: , "
                          "Action: [], Error: timed out")
        self.assertEqual((step["thought"], step["action"], step["error"]),
                         ("", "[]", "timed out"))

    def test_other_lines_are_not_steps(self):
        self.assertIsNone(parse_step("Model ready; switch to the open game within 5s."))


class ClientFolderTests(TemporaryFolder):
    def test_the_repository_folder_and_the_client_folder_both_resolve(self):
        root = support.make_client(self.folder / "Lumine2" / "client", installed=False)
        self.assertEqual(resolve_client(root), root.resolve())
        self.assertEqual(resolve_client(root.parent), root.resolve())
        self.assertIsNone(resolve_client(self.folder))
        self.assertIsNone(resolve_client(""))

    def test_the_client_is_looked_for_in_a_fixed_order(self):
        given = support.make_client(self.folder / "given", installed=False)
        named = support.make_client(self.folder / "named", installed=False)
        remembered = support.make_client(self.folder / "remembered", installed=False)
        nearby = support.make_client(self.folder / "here" / "Lumine2" / "client", installed=False)
        settings = self.folder / "settings.json"
        settings.write_text(json.dumps({"client": str(remembered)}), encoding="utf-8")
        environment = {"LUMINE2_CLIENT": str(named)}
        start = self.folder / "here"

        def find(explicit=None, environment=environment, settings_path=settings):
            return find_client(explicit, environment=environment, start=start,
                               settings_path=settings_path)

        self.assertEqual(find(str(given)), given.resolve())
        self.assertEqual(find(), named.resolve())
        self.assertEqual(find(environment={}), remembered.resolve())
        self.assertEqual(find(environment={}, settings_path=self.folder / "none.json"),
                         nearby.resolve())

    def test_a_damaged_settings_file_is_ignored(self):
        settings = self.folder / "settings.json"
        settings.write_text("[1, 2", encoding="utf-8")
        with mock.patch.object(client_module, "NEARBY", ()):
            self.assertIsNone(find_client(environment={}, start=self.folder,
                                          settings_path=settings))

    def test_games_and_their_defaults_come_from_the_client_files(self):
        entries, error = Client(support.make_client(self.folder / "c", installed=False)).game_entries()
        self.assertIsNone(error)
        self.assertEqual(entries, [
            {"name": "alpha_en", "instruction": "Reach the gate", "process_name": "Alpha.exe"},
            {"name": "beta_cn", "instruction": "推进游戏主线剧情", "process_name": ""}])

    def test_a_broken_config_is_reported_and_the_games_are_still_listed(self):
        root = support.make_client(self.folder / "c", installed=False)
        (root / "config.json").write_text("{", encoding="utf-8")
        entries, error = Client(root).game_entries()
        self.assertIn("config.json", error)
        self.assertEqual([entry["name"] for entry in entries], ["alpha_en", "beta_cn"])

    def test_options_are_read_from_the_clients_help(self):
        root = support.make_client(self.folder / "c", "--window-id", "--stop-on-stdin-close")
        options, error = Client(root).options()
        self.assertIsNone(error)
        self.assertLessEqual({"--game", "--window-id", "--stop-on-stdin-close"}, options)
        self.assertNotIn("--frame-size", options)

    def test_options_are_read_again_after_the_client_changed(self):
        root = support.make_client(self.folder / "c")
        client = Client(root)
        self.assertNotIn("--window-id", client.options()[0])
        (root / "options.txt").write_text("--window-id", encoding="utf-8")
        self.assertNotIn("--window-id", client.options()[0])  # still the remembered answer
        cli = root / "lumine2_client" / "cli.py"
        os.utime(cli, ns=(cli.stat().st_atime_ns, cli.stat().st_mtime_ns + 10**9))
        self.assertIn("--window-id", client.options()[0])

    def test_a_client_without_its_environment_is_not_installed(self):
        client = Client(support.make_client(self.folder / "c", installed=False))
        self.assertIsNone(client.python)
        self.assertEqual(client.options(), (frozenset(), "not_installed"))

    def test_a_client_that_cannot_print_its_help_reports_why(self):
        root = support.make_client(self.folder / "c")
        (root / "run.py").write_text("raise SystemExit('gymnasium is missing')", encoding="utf-8")
        options, error = Client(root).options()
        self.assertEqual(options, frozenset())
        self.assertIn("gymnasium is missing", error)

    def test_the_installer_is_the_script_for_this_system(self):
        root = support.make_client(self.folder / "c", installed=False)
        client = Client(root)
        self.assertIsNone(client.installer)
        name = "install.ps1" if sys.platform == "win32" else "install.sh"
        (root / name).write_text("", encoding="utf-8")
        self.assertIn(str(root / name), client.installer[-1])

    def test_the_windows_installer_writes_utf8_and_keeps_its_exit_code(self):
        root = support.make_client(self.folder / "c'1", installed=False)
        (root / "install.ps1").write_text("", encoding="utf-8")
        with mock.patch.object(sys, "platform", "win32"):
            command = Client(root).installer
        self.assertEqual(command[:5], ["powershell.exe", "-NoProfile", "-ExecutionPolicy",
                                       "Bypass", "-Command"])
        script = command[-1]
        self.assertTrue(script.startswith("[Console]::OutputEncoding = [Text.Encoding]::UTF8;"))
        self.assertIn("& '" + str(root / "install.ps1").replace("'", "''") + "'", script)
        self.assertTrue(script.endswith("exit $LASTEXITCODE"))

    def test_model_defaults_prefer_the_environment_over_dotenv(self):
        root = support.make_client(self.folder / "c", installed=False)
        (root / ".env").write_text('# model\nexport MODEL_BASE_URL="http://gpu:9000/v1"\n'
                                   "MODEL_NAME=FromFile\nMODEL_API_KEY='secret'\n",
                                   encoding="utf-8")
        defaults = Client(root).model_defaults({"MODEL_NAME": "FromEnvironment"})
        self.assertEqual(defaults, {"server_url": "http://gpu:9000", "request_timeout": "60",
                                    "model_name": "FromEnvironment", "max_tokens": "512",
                                    "api_key_set": True})
        self.assertEqual(Client(root.parent).model_defaults({})["server_url"],
                         "http://localhost:8000")
        self.assertEqual(read_dotenv(root / "missing"), {})

    def test_a_config_without_the_games_process_is_written_on_request(self):
        client = Client(support.make_client(self.folder / "c", installed=False))
        target = self.folder / "state" / "run-config.json"
        self.assertEqual(client.focus_free_config("alpha_en", target), target)
        written = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(written["games"]["alpha_en"], {"instruction": "Reach the gate"})
        self.assertEqual(written["games"]["beta_cn"], support.CONFIG["games"]["beta_cn"])
        self.assertIsNone(client.focus_free_config("beta_cn", target))  # names no process


class RunSettingsTests(TemporaryFolder):
    def test_a_hint_follows_the_instruction_in_the_prompts_language(self):
        with_hint = server_module.with_hint
        self.assertEqual(with_hint("Reach the gate", "Go down", "alpha_en"),
                         "Reach the gate. Right now: Go down")
        self.assertEqual(with_hint("Reach the gate! ", "Go down", "beta-EN"),
                         "Reach the gate! Right now: Go down")
        self.assertEqual(with_hint("推进游戏主线剧情", "往下走", "genshin_impact_cn"),
                         "推进游戏主线剧情。当前：往下走")
        self.assertEqual(with_hint("推进游戏主线剧情。", "往下走", "beta_cn"), "推进游戏主线剧情。当前：往下走")
    def client(self, *options):
        self.count = getattr(self, "count", 0) + 1
        return Client(support.make_client(self.folder / f"c{self.count}", *options))

    def run_for(self, client, windows=None, config_target=None, **changes):
        return client_run({**BASE, **changes}, client, windows=windows,
                          config_target=config_target)

    def refused(self, client, code, **changes):
        with self.assertRaises(PanelError) as raised:
            self.run_for(client, **changes)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def test_settings_become_arguments_and_environment(self):
        arguments, environment, stop_mode = self.run_for(
            self.client(), instruction="  -- look around  ", start_delay=2.5, max_steps=40,
            monitor_index=2, log_name="run1", model_name="Lumine2-EN", api_key="key",
            request_timeout=30, max_tokens=256, server_url=" http://gpu:8000 ")
        self.assertEqual(arguments, ["--game=alpha_en", "--instruction=-- look around",
                                     "--start-delay=2.5", "--max-steps=40", "--monitor-index=2",
                                     "--execution-data-path=execution_data/run1.jsonl"])
        self.assertEqual(environment, {"MODEL_API_URL": "http://gpu:8000",
                                       "MODEL_NAME": "Lumine2-EN", "MODEL_API_KEY": "key",
                                       "MODEL_TIMEOUT": "30.0", "MODEL_MAX_TOKENS": "256"})
        self.assertEqual(stop_mode, "interrupt")

    def test_a_client_with_the_stop_option_is_stopped_through_its_input(self):
        self.assertEqual(self.run_for(self.client("--stop-on-stdin-close"))[2], "stdin")

    def test_a_window_is_passed_by_id_where_the_client_can_take_one(self):
        arguments = self.run_for(self.client("--window-id"), target="window", window_id=77)[0]
        self.assertIn("--window-id=77", arguments)

    def test_an_older_client_gets_the_windows_program_name_instead(self):
        windows = lambda: [{"id": 77, "process": "Game.exe"}, {"id": 78, "process": ""}]
        client = self.client()
        arguments = self.run_for(client, windows, target="window", window_id=77)[0]
        self.assertIn("--process-name=Game.exe", arguments)
        self.refused(client, "window_process", windows=windows, target="window", window_id=78)
        self.refused(client, "window_gone", windows=windows, target="window", window_id=79)

    def test_the_game_window_is_known_for_bringing_it_to_the_front(self):
        windows = lambda: [{"id": 5, "process": "Other.exe"}, {"id": 77, "process": "Game.exe"},
                           {"id": 78, "process": "Game.exe"}]
        self.assertEqual(server_module.game_window(
            {"target": "window", "window_id": 77}, windows), 77)
        self.assertEqual(server_module.game_window(
            {"target": "process", "process_name": " game.EXE "}, windows), 77)
        self.assertIsNone(server_module.game_window(
            {"target": "process", "process_name": "Missing.exe"}, windows))
        self.assertIsNone(server_module.game_window({"target": "manual"}, windows))

        def unlisted():
            raise RuntimeError("no X server")
        self.assertIsNone(server_module.game_window(
            {"target": "process", "process_name": "Game.exe"}, unlisted))
        if sys.platform != "win32":
            self.assertFalse(desktop.bring_to_front(77))

    def test_the_window_in_front_needs_a_config_without_the_process_name(self):
        target = self.folder / "run-config.json"
        arguments = self.run_for(self.client(), config_target=target)[0]
        self.assertIn(f"--config={target}", arguments)
        self.assertNotIn("process_name", json.loads(target.read_text("utf-8"))["games"]["alpha_en"])
        self.assertFalse(any(a.startswith("--config") for a in
                             self.run_for(self.client(), config_target=target, game="beta_cn")[0]))
        self.assertEqual(self.run_for(self.client("--manual-focus"), config_target=target)[0][2],
                         "--manual-focus")

    def test_newer_options_are_only_sent_to_clients_that_have_them(self):
        newer = {"frame_size": "960x540", "crop_window": False, "mouse_pause_ms": 750}
        old = self.run_for(self.client(), **newer)[0]
        self.assertFalse([a for a in old if "frame" in a or "crop" in a or "mouse" in a])
        new = self.run_for(self.client("--frame-size", "--no-crop-window",
                                       "--user-mouse-pause-ms"), **newer)[0]
        self.assertLessEqual({"--frame-size=960x540", "--no-crop-window",
                              "--user-mouse-pause-ms=750"}, set(new))

    def test_values_outside_their_range_are_refused(self):
        client = self.client("--frame-size")
        for code, changes in (
                ("game", {"game": "unknown"}), ("instruction", {"instruction": "  "}),
                ("target", {"target": "other"}), ("process", {"target": "process"}),
                ("window", {"target": "window", "window_id": True}),
                ("range", {"start_delay": -1}), ("range", {"max_steps": 1.5}),
                ("range", {"monitor_index": 0}), ("range", {"start_delay": float("nan")}),
                ("range", {"request_timeout": 0}), ("text", {"model_name": "a\nb"}),
                ("log_name", {"log_name": "../outside"}), ("frame_size", {"frame_size": "big"}),
                ("server_url", {"server_url": "ftp://host"}),
                ("server_url", {"server_url": "http://[::1"})):
            with self.subTest(changes=changes):
                self.refused(client, code, **changes)
        with self.assertRaises(PanelError):
            client_run([], client)

    def test_the_command_line_leaves_the_key_out_and_quotes_for_each_shell(self):
        arguments = ["--game=alpha_en", "--instruction=it's time"]
        environment = {"MODEL_API_URL": "http://gpu:8000", "MODEL_API_KEY": "secret"}
        posix = command_line(arguments, environment, powershell=False)
        self.assertEqual(posix, "MODEL_API_URL=http://gpu:8000 ./.venv/bin/python run.py "
                                "--game=alpha_en '--instruction=it'\"'\"'s time'")
        windows = command_line(arguments, environment, powershell=True)
        self.assertEqual(windows, "$env:MODEL_API_URL = 'http://gpu:8000'; "
                                  r".\.venv\Scripts\python.exe run.py '--game=alpha_en' "
                                  "'--instruction=it''s time'")
        self.assertNotIn("secret", posix + windows)


class ModelServerTests(unittest.TestCase):
    def check(self, answer):
        server = support.HealthServer(answer)
        self.addCleanup(server.close)
        return check_server(server.url + "/v1/chat/completions")

    def test_a_lumine_server_reports_its_mode_and_gpu(self):
        result = self.check({"reasoning": True, "gpu": "NVIDIA GeForce RTX 5090",
                             "arch_name": "sm120", "busy": False})
        self.assertEqual((result["ok"], result["code"], result["gpu"], result["arch_name"]),
                         (True, "reasoning", "NVIDIA GeForce RTX 5090", "sm120"))
        self.assertEqual(self.check({"reasoning": False})["code"], "instant")

    def test_other_answers_are_not_taken_for_a_lumine_server(self):
        self.assertEqual(self.check({"status": "ok"})["code"], "other")
        self.assertEqual(self.check(b"<html>")["code"], "unreachable")

    def test_a_closed_port_is_unreachable(self):
        server = support.HealthServer({})
        server.close()
        self.assertEqual(check_server(server.url)["code"], "unreachable")

    def test_a_server_on_this_computer_is_reached_without_a_proxy(self):
        for url, local in (("http://127.0.0.1:8000", True), ("http://localhost:8000/v1", True),
                           ("http://[::1]:8000", True), ("http://192.168.1.5:8000", False),
                           ("http://example.org", False), ("http://[::1", False)):
            self.assertEqual(is_loopback(url), local, url)
        self.assertEqual(direct_loopback_environment("http://gpu:8000", {}), {})
        value = direct_loopback_environment("http://localhost:8000", {"no_proxy": "corp"})
        self.assertEqual(value["no_proxy"], "corp,127.0.0.1,localhost,::1")
        self.assertEqual(value["NO_PROXY"], value["no_proxy"])
        server = support.HealthServer({"reasoning": False})
        self.addCleanup(server.close)
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "no_proxy": ""}):
            self.assertTrue(check_server(server.url)["ok"])


class SashFeedTests(TemporaryFolder):
    def setUp(self):
        super().setUp()
        self.log = self.folder / "run.jsonl"
        self.feed = SashFeed()
        self.feed.set_path(str(self.log))

    def write(self, *records):
        with self.log.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")

    @staticmethod
    def record(step, thought="", frame=None, action=None):
        return {"step": step, "thought": thought,
                "processed_frame": base64.b64encode(frame).decode() if frame else None,
                "action_string": action or []}

    def test_it_tails_thoughts_frames_and_only_new_records(self):
        self.write(self.record(1, action=[[[0, 0, 0], ["w"]]]),
                   self.record(2, "Go left", b"two", [[[3, 0, 0], ["lmb", "w"]]]))
        self.feed.poll()
        snap = self.feed.snapshot()
        self.assertTrue(snap["available"])
        self.assertEqual(len(snap["frames"]), 2)
        self.assertEqual([item["text"] for item in snap["thoughts"]], ["Go left"])
        thought = snap["thoughts"][0]
        self.assertEqual(self.feed.frame(thought["frame"]), b"two")
        self.assertEqual(snap["frames"][-1]["action"], "L-click W")
        self.feed.poll()  # no new bytes: nothing is duplicated
        self.assertEqual(len(self.feed.snapshot()["frames"]), 2)
        self.write(self.record(3, "Open map", b"three", [[[0, 0, 120], []]]))
        self.feed.poll()
        snap = self.feed.snapshot()
        self.assertEqual(len(snap["frames"]), 3)
        self.assertEqual(snap["thoughts"][-1]["text"], "Open map")
        self.assertEqual(snap["frames"][-1]["action"], "Wheel +120")

    def test_bad_lines_and_missing_frames_do_not_break_the_feed(self):
        self.log.write_text("{not json}\n" + json.dumps(self.record(4)) + "\n", encoding="utf-8")
        self.feed.poll()
        snap = self.feed.snapshot()
        self.assertEqual(len(snap["frames"]), 1)
        self.assertIsNone(snap["frames"][0]["frame"])
        self.assertEqual(snap["thoughts"], [])
        self.assertIsNone(self.feed.frame(999))

    def test_the_thought_window_keeps_the_newest_fifteen(self):
        self.write(*[self.record(step, f"thought {step}") for step in range(1, 21)])
        self.feed.poll()
        thoughts = self.feed.snapshot()["thoughts"]
        self.assertEqual(len(thoughts), 15)
        self.assertEqual(thoughts[0]["text"], "thought 6")
        self.assertEqual(thoughts[-1]["text"], "thought 20")

    def test_action_labels_are_short_and_readable(self):
        self.assertEqual(action_label([[[0, 0, 0], ["rmb", "w"]]]), "R-click W")
        self.assertEqual(action_label([[[0, 0, 0], ["lshift", "a"]]]), "L-Shift A")
        self.assertEqual(action_label([[[0, 0, 0], []]]), "-")


class RunnerTests(TemporaryFolder):
    def start(self, *options, environment=None, steps=0, stop_mode=None, runner=None):
        root = support.make_client(self.folder / f"c{len(list(self.folder.iterdir()))}", *options)
        runner = runner or Runner()
        self.addCleanup(runner.close)
        if stop_mode is None:
            stop_mode = "stdin" if "--stop-on-stdin-close" in options else "interrupt"
        arguments = ["--game=alpha_en", "--instruction=探索 ünïcode", f"--max-steps={steps}"]
        if stop_mode == "stdin":
            arguments.append("--stop-on-stdin-close")
        runner.start([str(support.python_of(root)), "-u", "run.py", *arguments], cwd=root,
                     environment=environment, label="alpha_en", stop_mode=stop_mode)
        return runner

    def lines(self, runner):
        return runner.snapshot()["lines"]

    def test_output_is_followed_and_steps_are_counted(self):
        runner = self.start(steps=4)
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        state = runner.snapshot()
        self.assertEqual((state["exit_code"], state["steps"], state["kind"], state["label"]),
                         (0, 4, "client", "alpha_en"))
        self.assertEqual([step["step"] for step in state["step_records"]], [1, 2, 3, 4])
        self.assertEqual(state["step_records"][2]["thought"], "前方有敌人, 先躲到掩体后")
        self.assertEqual([step["step"] for step in runner.snapshot(after_step=3)["step_records"]],
                         [4])
        self.assertEqual(runner.snapshot(after=state["next_line"])["lines"], [])

    def test_text_outside_ascii_arrives_whatever_the_code_page(self):
        # A child that inherits a legacy encoding must still be read correctly.
        runner = self.start(steps=3, environment={"PYTHONIOENCODING": "cp1252"})
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        lines = self.lines(runner)
        self.assertEqual(runner.snapshot()["exit_code"], 0)
        self.assertIn("Instruction: 探索 ünïcode", lines)
        self.assertTrue(any("前方有敌人" in line for line in lines))
        self.assertIn('"PYTHONIOENCODING": "utf-8"', next(l for l in lines if l.startswith("ENV")))

    def test_closing_the_input_stops_a_client_that_offers_it(self):
        runner = self.start("--stop-on-stdin-close")
        self.assertTrue(wait_for(lambda: runner.snapshot()["steps"] >= 2))
        runner.stop()
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        state = runner.snapshot()
        self.assertEqual(state["exit_code"], 0)
        self.assertTrue(state["stopped_by_panel"])
        self.assertIn("Stopped. Model-controlled keys and mouse buttons released.", state["lines"])

    def test_any_other_client_is_interrupted_as_from_its_keyboard(self):
        # Ctrl+C on Linux; on Windows the client's stop hotkey is pressed.
        runner = self.start()
        self.assertTrue(wait_for(lambda: runner.snapshot()["steps"] >= 2))
        runner.stop()
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        self.assertEqual(runner.snapshot()["exit_code"], 0)
        self.assertIn("Stopped. Model-controlled keys and mouse buttons released.",
                      self.lines(runner))

    def test_a_client_that_does_not_stop_is_ended(self):
        runner = self.start("--stop-on-stdin-close", environment={"FAKE_IGNORE_STOP": "1"},
                            runner=Runner(stop_grace=0.5, terminate_grace=0.5))
        self.assertTrue(wait_for(lambda: runner.snapshot()["steps"] >= 1))
        runner.stop()
        self.assertEqual(runner.status(), "stopping")
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        self.assertNotEqual(runner.snapshot()["exit_code"], 0)

    def test_only_one_run_at_a_time(self):
        runner = self.start("--stop-on-stdin-close")
        with self.assertRaises(PanelError) as raised:
            runner.start([sys.executable, "-c", "pass"], cwd=self.folder)
        self.assertEqual(raised.exception.code, "busy")

    def test_closing_the_runner_stops_the_client(self):
        runner = self.start("--stop-on-stdin-close")
        self.assertTrue(wait_for(lambda: runner.snapshot()["steps"] >= 1))
        runner.close()
        self.assertEqual(runner.status(), "idle")

    def test_a_new_run_starts_with_an_empty_log(self):
        runner = self.start(steps=2)
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        first = runner.snapshot()
        self.start(steps=1, runner=runner)
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        second = runner.snapshot(after=first["next_line"])
        self.assertEqual((second["run"], second["steps"]), (first["run"] + 1, 1))
        self.assertEqual(len(second["step_records"]), 1)

    def test_commands_reach_a_client_that_reads_them(self):
        root = support.make_client(self.folder / "commands", "--stop-on-stdin-close",
                                   "--stdin-commands")
        runner = Runner()
        self.addCleanup(runner.close)
        runner.start([str(support.python_of(root)), "-u", "run.py", "--game=alpha_en",
                      "--instruction=Reach the gate", "--stop-on-stdin-close", "--stdin-commands"],
                     cwd=root, label="alpha_en", stop_mode="stdin", commands=True,
                     instruction="Reach the gate")
        self.assertTrue(runner.snapshot()["controls"]["available"])
        runner.send("pause", paused=True)
        runner.send("instruction 往下走 ünïcode", hint="往下走 ünïcode")
        self.assertTrue(wait_for(lambda: "COMMAND instruction 往下走 ünïcode" in self.lines(runner)))
        self.assertIn("COMMAND pause", self.lines(runner))
        self.assertEqual(runner.snapshot()["controls"],
                         {"available": True, "paused": True, "hint": "往下走 ünïcode"})
        runner.stop()
        with self.assertRaises(PanelError) as raised:
            runner.send("resume")
        self.assertEqual(raised.exception.code, "not_running")
        self.assertTrue(wait_for(lambda: runner.status() == "idle"))
        self.assertEqual(runner.snapshot()["controls"]["available"], False)

    def test_the_pause_state_follows_the_clients_own_pause_hotkey(self):
        root = support.make_client(self.folder / "hotkey", "--stop-on-stdin-close",
                                   "--stdin-commands")
        runner = Runner()
        self.addCleanup(runner.close)
        runner.start([str(support.python_of(root)), "-u", "run.py", "--game=alpha_en",
                      "--instruction=Reach the gate", "--stop-on-stdin-close", "--stdin-commands"],
                     cwd=root, label="alpha_en", stop_mode="stdin", commands=True,
                     instruction="Reach the gate")
        runner.send("hotkey")  # the user presses Ctrl+F11 in the game; the panel sent no pause
        self.assertTrue(wait_for(lambda: runner.snapshot()["controls"]["paused"]))
        runner.send("hotkey")
        self.assertTrue(wait_for(lambda: not runner.snapshot()["controls"]["paused"]))

    def test_a_client_without_commands_is_not_sent_any(self):
        runner = self.start("--stop-on-stdin-close")
        self.assertFalse(runner.snapshot()["controls"]["available"])
        with self.assertRaises(PanelError) as raised:
            runner.send("pause", paused=True)
        self.assertEqual(raised.exception.code, "no_commands")
        self.assertFalse(runner.snapshot()["controls"]["paused"])


class PanelServerTests(TemporaryFolder):
    def panel(self, *options, installed=True, with_client=True):
        root = support.make_client(self.folder / "client", *options, installed=installed)
        runner = Runner()
        panel = Panel(runner, root if with_client else None, state=self.folder / "state")
        server = open_server(0, panel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(runner.close)
        self.server, self.root = server, root
        return server

    def request(self, path, body=None, *, token=True, headers=None, method=None):
        address = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        all_headers = {"Content-Type": "application/json"} if body is not None else {}
        if token:
            all_headers["X-Lumine-Token"] = self.server.token
        all_headers.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(address, data=data, headers=all_headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=30) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def json(self, path, body=None, **options):
        status, _, data = self.request(path, body, **options)
        return status, json.loads(data)

    def test_the_page_needs_the_token_and_carries_a_strict_policy(self):
        server = self.panel()
        status, headers, body = self.request(f"/?token={server.token}", token=False)
        self.assertEqual(status, 200)
        self.assertIn(b"<!doctype html>", body[:200].lower())
        policy = headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertNotIn("unsafe", policy)
        self.assertEqual(self.request("/?token=wrong", token=False)[0], 403)
        self.assertEqual(self.request("/", token=False)[0], 403)

    def test_frames_are_served_with_the_session_token(self):
        self.panel()
        log = self.folder / "run.jsonl"
        log.write_text(json.dumps({
            "step": 1, "thought": "",
            "processed_frame": base64.b64encode(b"jpeg-bytes").decode(),
            "action_string": [],
        }) + "\n", encoding="utf-8")
        self.server.panel.runner.sash.set_path(str(log))
        self.server.panel.runner.sash.poll()
        status, headers, body = self.request(
            f"/api/frame/1.jpg?token={self.server.token}", token=False)
        self.assertEqual((status, body), (200, b"jpeg-bytes"))
        self.assertEqual(headers.get_content_type(), "image/jpeg")
        self.assertEqual(self.request(
            f"/api/frame/99.jpg?token={self.server.token}", token=False)[0], 404)
        self.assertEqual(self.request("/api/frame/1.jpg", token=False)[0], 403)

    def test_server_health_returns_the_sash_context(self):
        self.panel()
        health = support.HealthServer({
            "reasoning": True, "kv_seq": 49600, "max_len": 131072,
            "reasoning_rounds": 15, "reasoning_history_rounds": 15,
            "action_frames": 7, "action_window_frames": 120,
        })
        self.addCleanup(health.close)
        status, answer = self.json("/api/server-health", {"server_url": health.url})
        self.assertEqual(status, 200)
        self.assertTrue(answer["ok"])
        self.assertEqual((answer["health"]["kv_seq"], answer["health"]["action_frames"]),
                         (49600, 7))

    def test_requests_without_the_token_or_from_elsewhere_are_refused(self):
        self.panel()
        self.assertEqual(self.json("/api/options", token=False)[1]["code"], "token")
        port = self.server.server_address[1]
        for headers, code in (({"Host": "evil.example"}, "host"),
                              ({"Host": f"evil.example:{port}"}, "host"),
                              ({"Origin": "http://evil.example"}, "origin"),
                              ({"Origin": f"127.0.0.1:{port}"}, "origin")):
            status, answer = self.json("/api/options", headers=headers)
            self.assertEqual((status, answer["code"]), (403, code), headers)
        self.assertEqual(self.json("/api/options",
                                   headers={"Origin": f"http://localhost:{port}"})[0], 200)
        self.assertEqual(self.json("/api/start", BASE, headers={"Host": "evil.example"})[0], 403)

    def test_the_pages_own_files_are_served_and_nothing_else(self):
        self.panel()
        page_files = [path.name for path in server_module.PAGE_ROOT.iterdir()
                      if path.suffix in server_module.ASSET_TYPES]
        for name in page_files:
            status, headers, _ = self.request(f"/assets/{name}", token=False)
            self.assertEqual((status, headers["Content-Type"]),
                             (200, server_module.ASSET_TYPES[Path(name).suffix]), name)
        for name in ("strings.json", "index.html", "..%2Fserver.py", "../server.py", "missing.js",
                     ".hidden.js", ""):
            self.assertEqual(self.request(f"/assets/{name}", token=False)[0], 404, name)
        self.assertEqual(self.request("/assets/app.js", token=False,
                                      headers={"Host": "evil.example"})[0], 403)

    def test_requests_must_be_small_json_objects(self):
        self.panel()
        self.assertEqual(self.request("/api/start", [1])[0], 400)
        self.assertEqual(self.request("/api/start", {}, headers={"Content-Type": "text/plain"})[0],
                         415)
        self.assertEqual(self.request("/api/start", {"x": "y" * 70_000})[0], 413)
        self.assertEqual(self.request("/api/unknown")[0], 404)
        self.assertEqual(self.request("/api/start", method="GET")[0], 404)

    def test_options_describe_the_client_and_its_games(self):
        self.panel("--window-id")
        status, options = self.json("/api/options")
        self.assertEqual(status, 200)
        self.assertEqual(options["client"]["path"], str(self.root.resolve()))
        self.assertTrue(options["client"]["found"] and options["client"]["installed"])
        self.assertIn("--window-id", options["client"]["options"])
        self.assertEqual([game["name"] for game in options["games"]], ["alpha_en", "beta_cn"])
        self.assertEqual(options["platform"], "windows" if sys.platform == "win32" else "linux")
        self.assertIn("en", options["strings"])

    def test_without_a_client_the_panel_asks_for_one_and_remembers_it(self):
        self.panel(with_client=False)
        options = self.json("/api/options")[1]
        self.assertEqual((options["client"]["found"], options["games"], options["defaults"]),
                         (False, [], None))
        self.assertEqual(self.json("/api/start", BASE), (409, mock.ANY))
        self.assertEqual(self.json("/api/start", BASE)[1]["code"], "no_client")
        self.assertEqual(self.json("/api/client", {"path": str(self.folder / "other")})[1]["code"],
                         "client_path")
        self.assertEqual(self.json("/api/client", {"path": 5})[1]["code"], "client_path")
        status, options = self.json("/api/client", {"path": f'"{self.root}"'})
        self.assertEqual((status, options["client"]["path"]), (200, str(self.root.resolve())))
        self.assertEqual(find_client(environment={}, start=self.folder / "nowhere",
                                     settings_path=self.folder / "state" / "settings.json"),
                         self.root.resolve())

    def test_a_client_that_is_not_installed_cannot_be_started_but_can_be_installed(self):
        self.panel(installed=False)
        options = self.json("/api/options")[1]["client"]
        self.assertEqual((options["installed"], options["can_install"], options["error"]),
                         (False, False, None))
        self.assertEqual(self.json("/api/start", BASE)[1]["code"], "not_installed")
        self.assertEqual(self.json("/api/install", {})[1]["code"], "no_installer")
        if sys.platform == "win32":
            (self.root / "install.ps1").write_text("Write-Output 'installing ünï'\n",
                                                   encoding="utf-8-sig")
        else:
            (self.root / "install.sh").write_text("echo 'installing ünï'\n", encoding="utf-8")
        status, state = self.json("/api/install", {})
        self.assertEqual((status, state["kind"]), (200, "install"))
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["status"] == "idle", 60))
        state = self.json("/api/state")[1]
        self.assertEqual(state["exit_code"], 0)
        self.assertTrue(any("installing" in line for line in state["lines"]), state["lines"])

    def test_a_run_is_started_followed_and_stopped(self):
        self.panel("--stop-on-stdin-close", "--window-id")
        status, state = self.json("/api/start", {**BASE, "target": "window", "window_id": 4660,
                                                 "instruction": "探索地图", "api_key": "secret"})
        self.assertEqual((status, state["status"], state["label"]), (200, "running", "alpha_en"))
        self.assertEqual(self.json("/api/start", BASE)[1]["code"], "busy")
        self.assertEqual(self.json("/api/client", {"path": str(self.root)})[1]["code"], "busy")
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["steps"] >= 2))
        state = self.json("/api/state")[1]
        argv = json.loads(next(l for l in state["lines"] if l.startswith("ARGV "))[5:])
        self.assertLessEqual({"--window-id=4660", "--instruction=探索地图",
                              "--stop-on-stdin-close"}, set(argv))
        environment = json.loads(next(l for l in state["lines"] if l.startswith("ENV "))[4:])
        self.assertEqual(environment["MODEL_API_KEY"], "secret")
        self.assertIn("127.0.0.1", environment["no_proxy"])
        later = self.json(f"/api/state?after={state['next_line']}&after_step={state['steps']}")[1]
        self.assertTrue(all(step["step"] > state["steps"] for step in later["step_records"]))
        self.assertEqual(self.json("/api/stop", {})[0], 200)
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["status"] == "idle"))
        self.assertEqual(self.json("/api/state")[1]["exit_code"], 0)

    def test_a_running_model_can_be_paused_and_given_a_hint(self):
        self.panel("--stop-on-stdin-close", "--stdin-commands")
        self.assertEqual(self.json("/api/start", BASE)[0], 200)
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["steps"] >= 1))
        lines = lambda: self.json("/api/state")[1]["lines"]  # noqa: E731
        argv = json.loads(next(l for l in lines() if l.startswith("ARGV "))[5:])
        self.assertIn("--stdin-commands", argv)
        status, state = self.json("/api/control", {"action": "pause"})
        self.assertEqual((status, state["controls"]["paused"]), (200, True))
        state = self.json("/api/control", {"action": "hint", "text": "  Go down\nthe stairs "})[1]
        self.assertEqual(state["controls"]["hint"], "Go down the stairs")
        self.assertTrue(wait_for(lambda: "COMMAND instruction Reach the gate. Right now: Go down "
                                         "the stairs" in lines()))
        self.assertEqual(self.json("/api/control", {"action": "hint", "text": ""})[1]["controls"]["hint"], "")
        self.assertEqual(self.json("/api/control", {"action": "resume"})[1]["controls"]["paused"], False)
        self.assertTrue(wait_for(lambda: "COMMAND resume" in lines()))
        commands = [line for line in lines() if line.startswith("COMMAND ")]
        self.assertEqual(commands, ["COMMAND pause", "COMMAND instruction Reach the gate. Right now: "
                                    "Go down the stairs", "COMMAND instruction", "COMMAND resume"])
        too_long = self.json("/api/control", {"action": "hint", "text": "x" * 301})[1]
        self.assertEqual((too_long["code"], too_long["details"]["limit"]), ("hint", 300))
        self.assertEqual(self.json("/api/control", {"action": "jump"})[1]["code"], "request")
        self.json("/api/stop", {})
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["status"] == "idle"))
        self.assertEqual(self.json("/api/control", {"action": "pause"})[1]["code"], "not_running")

    def test_resume_hands_the_game_the_focus_on_windows(self):
        # As after Start: Windows keeps a background client from taking the focus.
        self.panel("--stop-on-stdin-close", "--stdin-commands")
        self.assertEqual(self.json("/api/start", BASE)[0], 200)
        self.server.panel.game_window = 4660
        handed = threading.Event()
        with mock.patch.object(server_module, "sys", types.SimpleNamespace(platform="win32")), \
                mock.patch.object(desktop, "bring_to_front", side_effect=lambda w: handed.set()) as bring:
            self.assertEqual(self.json("/api/control", {"action": "pause"})[0], 200)
            self.assertFalse(bring.called)
            self.assertEqual(self.json("/api/control", {"action": "resume"})[0], 200)
            self.assertTrue(handed.wait(5))
        bring.assert_called_once_with(4660)
        self.json("/api/stop", {})
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["status"] == "idle"))

    def test_an_older_client_runs_without_live_commands(self):
        self.panel("--stop-on-stdin-close")
        self.assertEqual(self.json("/api/start", BASE)[0], 200)
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["steps"] >= 1))
        state = self.json("/api/state")[1]
        self.assertNotIn("--stdin-commands", json.loads(next(
            l for l in state["lines"] if l.startswith("ARGV "))[5:]))
        self.assertFalse(state["controls"]["available"])
        self.assertEqual(self.json("/api/control", {"action": "pause"})[1]["code"], "no_commands")
        self.json("/api/stop", {})
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["status"] == "idle"))

    def test_a_client_without_the_stop_option_is_started_and_stopped_too(self):
        self.panel()
        self.assertEqual(self.json("/api/start", BASE)[0], 200)
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["steps"] >= 2))
        argv = json.loads(next(l for l in self.json("/api/state")[1]["lines"]
                               if l.startswith("ARGV "))[5:])
        self.assertNotIn("--stop-on-stdin-close", argv)
        self.assertIn(f"--config={self.folder / 'state' / 'run-config.json'}", argv)
        self.json("/api/stop", {})
        self.assertTrue(wait_for(lambda: self.json("/api/state")[1]["status"] == "idle"))
        self.assertEqual(self.json("/api/state")[1]["exit_code"], 0)

    def test_the_command_is_described_without_starting_or_writing_anything(self):
        self.panel()
        status, answer = self.json("/api/command", {**BASE, "api_key": "secret"})
        self.assertEqual(status, 200)
        self.assertIn("--game=alpha_en", answer["command"])
        self.assertNotIn("secret", answer["command"])
        self.assertFalse((self.folder / "state").exists())
        self.assertEqual(self.json("/api/state")[1]["status"], "idle")
        self.assertEqual(self.json("/api/command", {**BASE, "game": "x"})[1]["code"], "game")

    def test_the_server_check_and_the_window_list_answer(self):
        self.panel()
        health = support.HealthServer({"reasoning": False, "gpu": "RTX 5090"})
        self.addCleanup(health.close)
        self.assertEqual(self.json("/api/check-server", {"server_url": health.url})[1]["gpu"],
                         "RTX 5090")
        self.assertEqual(self.json("/api/check-server", {"server_url": "x"})[1]["code"],
                         "server_url")
        with mock.patch.object(desktop, "list_windows",
                               return_value=[{"id": 1, "title": "Game", "wm_class": "",
                                              "pid": 2, "process": "Game.exe"}]):
            self.assertEqual(self.json("/api/windows")[1]["windows"][0]["title"], "Game")
        with mock.patch.object(desktop, "list_windows", side_effect=RuntimeError("no display")):
            self.assertEqual(self.json("/api/windows")[1], {"windows": [], "error": "no display"})

    def test_the_folder_dialog_answers_through_the_panel(self):
        self.panel()
        with mock.patch.object(desktop, "choose_folder", return_value="/games/Lumine2") as chosen:
            self.assertEqual(self.json("/api/browse", {"title": "Pick the folder"})[1],
                             {"path": "/games/Lumine2"})
        chosen.assert_called_once_with("Pick the folder")
        self.assertIn("can_browse", self.json("/api/options")[1])

    def test_quit_ends_the_server(self):
        server = self.panel()
        finished = threading.Event()
        original = server.shutdown
        server.shutdown = lambda: (original(), finished.set())
        self.assertEqual(self.json("/api/quit", {})[0], 200)
        self.assertTrue(finished.wait(10))

    def test_a_port_in_use_falls_back_to_a_free_one(self):
        first = self.panel()
        with mock.patch("builtins.print"):
            second = open_server(first.server_address[1], first.panel)
        self.addCleanup(second.server_close)
        self.assertNotEqual(second.server_address[1], first.server_address[1])


class PageTests(unittest.TestCase):
    """The page and its texts stay in step."""

    @classmethod
    def setUpClass(cls):
        root = server_module.PAGE_ROOT
        cls.strings = json.loads((root / "strings.json").read_text(encoding="utf-8"))
        cls.sources = "\n".join(path.read_text(encoding="utf-8") for path in sorted(root.iterdir())
                                if path.suffix in (".html", ".js"))
        cls.page = (root / "index.html").read_text(encoding="utf-8")

    def test_every_language_has_every_text(self):
        english = self.strings["en"]
        self.assertGreaterEqual(set(self.strings), {"en", "zh-CN", "ja", "ko", "de", "fr", "es"})
        for language, texts in self.strings.items():
            self.assertEqual(set(texts), set(english), language)
            for key, text in texts.items():
                self.assertTrue(isinstance(text, str) and text.strip(), f"{language}: {key}")

    def test_placeholders_are_the_same_in_every_language(self):
        import re
        for key, text in self.strings["en"].items():
            wanted = sorted(re.findall(r"\{(\w+)\}", text))
            for language, texts in self.strings.items():
                self.assertEqual(sorted(re.findall(r"\{(\w+)\}", texts[key])), wanted,
                                 f"{language}: {key}")

    def test_texts_named_in_the_page_exist(self):
        import re
        named = set(re.findall(r'data-i18n(?:-[a-z]+)?="([^"]+)"', self.page))
        self.assertTrue(named)
        self.assertLessEqual(named, set(self.strings["en"]))

    def test_every_refusal_has_a_text(self):
        import re
        sources = "\n".join(path.read_text(encoding="utf-8") for path in
                            Path(server_module.__file__).parent.glob("*.py"))
        codes = set(re.findall(r'PanelError\(\s*"([a-z_]+)"', sources))
        shown = codes - {"request", "not_found", "host", "origin", "token"}
        self.assertLessEqual({f"error.{code}" for code in shown}, set(self.strings["en"]))

    def test_the_page_loads_nothing_from_the_network_and_keeps_to_the_policy(self):
        import re
        self.assertFalse(re.findall(r"""(?:src|href)=["'](?:https?:)?//""", self.page))
        self.assertNotIn("<style", self.page)
        self.assertFalse(re.findall(r"<script(?![^>]*\bsrc=)", self.page))
        self.assertFalse(re.findall(r"""\sstyle=["']""", self.page))
        self.assertFalse(re.findall(r"""\son[a-z]+=["']""", self.page))
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                          "eval("):
            self.assertNotIn(forbidden, self.sources)
        for reference in re.findall(r"""(?:src|href)=["']([^"'#]+)["']""", self.page):
            self.assertTrue(reference.startswith("/assets/"), reference)
            self.assertTrue((server_module.PAGE_ROOT / reference.removeprefix("/assets/")).is_file(),
                            reference)


class IconTests(unittest.TestCase):
    """The raster icons are what their names say (they are built by tools/make_icons.py)."""

    PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

    def png_size(self, data):
        self.assertEqual(data[:8], self.PNG_SIGNATURE)
        return struct.unpack(">II", data[16:24])

    def test_every_png_has_the_size_in_its_name(self):
        names = sorted(path.name for path in server_module.PAGE_ROOT.glob("icon-*.png"))
        self.assertGreaterEqual(len(names), 5)
        for name in names:
            size = int(name.removeprefix("icon-").removesuffix(".png"))
            data = (server_module.PAGE_ROOT / name).read_bytes()
            self.assertEqual(self.png_size(data), (size, size), name)

    def test_the_ico_holds_png_frames_of_its_listed_sizes(self):
        data = (server_module.PAGE_ROOT / "icon.ico").read_bytes()
        reserved, kind, count = struct.unpack("<HHH", data[:6])
        self.assertEqual((reserved, kind), (0, 1))
        sizes = []
        for index in range(count):
            width, height, _, _, _, _, length, offset = struct.unpack("<BBBBHHII", data[6 + 16 * index:22 + 16 * index])
            size = width or 256  # 0 stands for 256
            self.assertEqual(self.png_size(data[offset:offset + length]), (size, size))
            sizes.append(size)
        self.assertEqual(sizes, sorted(sizes))
        self.assertTrue({16, 32, 48, 256} <= set(sizes), sizes)


class DesktopTests(TemporaryFolder):
    def test_a_process_is_named_by_its_executable(self):
        def process(pid, comm, *cmdline):
            folder = self.folder / str(pid)
            folder.mkdir()
            (folder / "comm").write_text(comm + "\n", encoding="utf-8")
            (folder / "cmdline").write_bytes(b"\0".join(part.encode() for part in cmdline) + b"\0")

        process(1, "firefox", "/usr/lib/firefox/firefox", "--new-window")
        process(2, "Cyberpunk2077.e", r"Z:\games\Cyberpunk 2077\bin\x64\Cyberpunk2077.exe")
        process(3, "a-very-long-pro", "/opt/a-very-long-program-name", "x")
        process(4, "kthreadd")
        label = lambda pid: desktop.process_label(pid, proc=str(self.folder))
        self.assertEqual([label(1), label(2), label(3), label(4), label(5), label(None)],
                         ["firefox", "Cyberpunk2077.exe", "a-very-long-program-name", "kthreadd",
                          "", ""])

    def test_the_folder_dialog_is_the_desktops_own(self):
        command = desktop.folder_dialog_command("Pick", which=lambda name: name == "zenity")
        if sys.platform == "win32":
            self.assertEqual(command[0], "powershell.exe")
        else:
            self.assertEqual(command, ["zenity", "--file-selection", "--directory",
                                       "--title", "Pick"])
            self.assertEqual(desktop.folder_dialog_command("Pick", which=lambda name: True)[0],
                             "kdialog")
            self.assertIsNone(desktop.folder_dialog_command("Pick", which=lambda name: None))

    def test_a_chosen_folder_is_returned_and_a_cancelled_dialog_is_empty(self):
        answer = [sys.executable, "-c", "print('notice'); print(' /games/Lumine2 ')"]
        cancel = [sys.executable, "-c", "raise SystemExit(1)"]
        for command, wanted in ((answer, "/games/Lumine2"), (cancel, ""), (None, None),
                                (["no-such-dialog-program"], None)):
            with mock.patch.object(desktop, "folder_dialog_command", return_value=command):
                self.assertEqual(desktop.choose_folder("Pick"), wanted)

    @unittest.skipUnless(LINUX and shutil.which("Xvfb"), "Requires Linux and Xvfb")
    def test_x11_windows_are_listed_topmost_first(self):
        x = support.XServer()
        self.addCleanup(x.stop)
        game = x.window(pid=os.getppid(), title="游戏 Game", wm_class=b"game\0Game.exe\0")
        tool = x.window(title="Tool")
        own = x.window(pid=os.getpid(), title="The panel itself")
        unnamed = x.window()
        x.stack([tool, unnamed, own, game])
        with mock.patch.dict(os.environ, {"DISPLAY": x.name}):
            windows = desktop.list_windows()
        self.assertEqual([(w["id"], w["title"], w["wm_class"], w["pid"]) for w in windows],
                         [(game, "游戏 Game", "Game.exe", os.getppid()), (tool, "Tool", "", None)])
        self.assertTrue(windows[0]["process"])

    @unittest.skipUnless(LINUX, "Requires Linux")
    def test_without_an_x_server_the_list_says_why(self):
        for display in ("", ":987"):
            with mock.patch.dict(os.environ, {"DISPLAY": display}):
                with self.assertRaises(RuntimeError):
                    desktop.list_windows()

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows")
    def test_windows_are_listed_with_their_program(self):
        windows = desktop.list_windows()
        self.assertTrue(all(w["title"] and isinstance(w["id"], int) for w in windows))
        self.assertTrue(all(w["pid"] != os.getpid() for w in windows))


class StartupTests(TemporaryFolder):
    def test_browsers_are_looked_for_where_windows_installs_them(self):
        paths = list(app.windows_browser_paths({"ProgramFiles": "P", "LocalAppData": "L"}))
        self.assertEqual(paths[0], Path("P", "Microsoft", "Edge", "Application", "msedge.exe"))
        self.assertEqual(len(paths), 4)

    def test_without_an_app_browser_the_default_browser_is_used(self):
        with mock.patch.object(app, "app_browser", return_value=None), \
                mock.patch.object(app.webbrowser, "open", return_value=True) as opened:
            self.assertEqual(app.open_panel("http://127.0.0.1:1/"), "tab")
        opened.assert_called_once()

    def test_the_window_gets_a_class_of_its_own_on_linux(self):
        # The class ties the window to its launcher (and the launcher's icon) in the taskbar.
        for os_name, expected in (("posix", True), ("nt", False)):
            with self.subTest(os_name=os_name), \
                    mock.patch.object(app, "app_browser", return_value="/usr/bin/chromium"), \
                    mock.patch.object(app, "os", types.SimpleNamespace(name=os_name)), \
                    mock.patch.object(app, "own_process_group", return_value={}), \
                    mock.patch.object(app.subprocess, "Popen") as popen:
                self.assertEqual(app.open_panel("http://127.0.0.1:1/"), "window")
            command = popen.call_args.args[0]
            self.assertIn("--app=http://127.0.0.1:1/", command)
            self.assertEqual(f"--class={app.WINDOW_CLASS}" in command, expected)

    def test_a_wrong_client_folder_is_refused_at_once(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            app.main(["--client", str(self.folder), "--no-browser"])

    def test_the_state_folder_follows_the_systems_convention(self):
        folder = client_module.state_directory({"APPDATA": "A", "XDG_CONFIG_HOME": "X"})
        self.assertEqual(folder, Path("A" if sys.platform == "win32" else "X",
                                      "lumine2-control-panel"))


if __name__ == "__main__":
    unittest.main()
