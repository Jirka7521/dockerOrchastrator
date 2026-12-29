"""Log fetching, container and power control, and the command executor -- the trust boundary to the API."""

from __future__ import annotations

import subprocess
import sys
import threading
import unittest
from typing import List, Sequence

from orchestrator.status.backup_control import BackupControl
from orchestrator.status.collectors.log_fetcher import LogFetcher
from orchestrator.status.command_executor import CommandExecutor
from orchestrator.status.command_types import ALL
from orchestrator.status.container_control import ContainerControl
from orchestrator.status.power_control import PowerControl
from tests.fakes import FakeDockerCommand


class FakeSystemctl:
    """Records what would have run; the host is never touched."""

    def __init__(self, returncode: int = 0) -> None:
        self.calls: List[List[str]] = []
        self.returncode = returncode
        self.ran = threading.Event()

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        self.ran.set()
        return subprocess.CompletedProcess(list(args), self.returncode, "", "boom" if self.returncode else "")


def fake_power(systemctl: FakeSystemctl, executable: str = sys.executable) -> PowerControl:
    """Power control whose "systemctl" is a fake, with no delay. ``executable``
    only has to exist for the pre-check; it is never run."""
    return PowerControl(executable=executable, runner=systemctl, sleeper=lambda _seconds: None)


UNIT = "nightly-backup.service"


class FakeBackupUnit:
    """A systemctl that knows one service: answers ``show``, records ``start``."""

    def __init__(self, active: str = "inactive", load: str = "loaded", ended: float = 0, start: int = 0) -> None:
        self.shown = f"LoadState={load}\nActiveState={active}\nExecMainExitTimestampMonotonic={int(ended * 1_000_000)}\n"
        self.start = start
        self.calls: List[List[str]] = []

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[1] == "show":
            return subprocess.CompletedProcess(list(args), 0, self.shown, "")
        return subprocess.CompletedProcess(list(args), self.start, "", "Access denied" if self.start else "")

    @property
    def started(self) -> List[List[str]]:
        return [call for call in self.calls if call[1] == "start"]


STDOUT = (
    "2026-10-03T19:30:00.000000001Z first\n"
    "2026-10-03T19:30:02.5Z third\r\n"
)
STDERR = "2026-10-03T19:30:01.123456789Z second (an error)\n"


class LogFetcherTests(unittest.TestCase):
    def test_streams_are_merged_by_timestamp_and_labelled(self) -> None:
        command = FakeDockerCommand({"logs": (0, STDOUT, STDERR)})

        result = LogFetcher(command, max_lines=100, max_bytes=100_000).fetch("temp-fe", 500, None)

        self.assertTrue(result["ok"])
        self.assertFalse(result["truncated"])
        self.assertEqual(["first", "second (an error)", "third"], [line["text"] for line in result["lines"]])
        self.assertEqual(["stdout", "stderr", "stdout"], [line["stream"] for line in result["lines"]])
        self.assertEqual("2026-10-03T19:30:01.123456Z", result["lines"][1]["timestamp"])
        self.assertEqual(["logs", "--timestamps", "--tail", "500", "temp-fe"], command.calls[0])

    def test_the_newest_lines_are_kept_when_capping(self) -> None:
        lines = "".join(f"2026-10-03T19:30:{i:02d}Z line {i}\n" for i in range(10))
        command = FakeDockerCommand({"logs": (0, lines, "")})

        result = LogFetcher(command, max_lines=3, max_bytes=100_000).fetch("x", 10, None)

        self.assertTrue(result["truncated"])
        self.assertEqual(["line 7", "line 8", "line 9"], [line["text"] for line in result["lines"]])

    def test_since_is_passed_and_failures_are_reported(self) -> None:
        command = FakeDockerCommand({"logs": (1, "", "Error: configured logging driver does not support reading")})

        result = LogFetcher(command, 10, 10_000).fetch("x", 10, "2026-10-03T19:00:00Z")

        self.assertFalse(result["ok"])
        self.assertIn("logging driver", result["error"])
        self.assertEqual(["logs", "--timestamps", "--tail", "10", "--since", "2026-10-03T19:00:00Z", "x"], command.calls[0])


class CommandExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.command = FakeDockerCommand({"logs": (0, "2026-10-03T19:30:00Z hello\n", "")})
        fetcher = LogFetcher(self.command, max_lines=5000, max_bytes=100_000)
        self.executor = CommandExecutor(fetcher, known_containers=lambda: {"temp-fe", "status-api"}, max_lines=5000)

    def _refused(self, command: dict, executor: CommandExecutor | None = None) -> str:
        outcome = (executor or self.executor).execute(command)
        self.assertFalse(outcome.result["ok"])
        self.assertIsNone(outcome.after_delivery)
        self.assertEqual([], self.command.calls, "docker must not have been called")
        return outcome.result["error"]

    def _allowing_everything(self, systemctl: FakeSystemctl | None = None, systemctl_path: str = sys.executable) -> CommandExecutor:
        fetcher = LogFetcher(self.command, max_lines=5000, max_bytes=100_000)
        return CommandExecutor(
            fetcher,
            known_containers=lambda: {"temp-fe", "status-api"},
            max_lines=5000,
            allowed=ALL,
            containers=ContainerControl(self.command, timeout_seconds=120),
            power=fake_power(systemctl or FakeSystemctl(), systemctl_path),
        )

    def test_a_valid_log_command_runs(self) -> None:
        result = self.executor.execute({"type": "logs", "container": "temp-fe", "tail": 100}).result

        self.assertTrue(result["ok"])
        self.assertEqual("hello", result["lines"][0]["text"])

    def test_only_logs_run_unless_the_config_allows_more(self) -> None:
        for kind in ("start", "stop", "restart", "reboot", "poweroff", "backup"):
            with self.subTest(kind=kind):
                error = self._refused({"type": kind, "container": "temp-fe"})
                self.assertIn("not in status_reporter.allowed_commands", error)

    def test_a_container_action_runs_docker_with_the_name_and_nothing_else(self) -> None:
        executor = self._allowing_everything()

        outcome = executor.execute({"type": "restart", "container": "temp-fe", "tail": 5, "extra": "-t 0"})

        self.assertEqual({"ok": True, "error": None, "truncated": False, "lines": []}, outcome.result)
        self.assertIsNone(outcome.after_delivery)
        self.assertEqual([["restart", "temp-fe"]], self.command.calls)

    def test_a_failed_action_reports_dockers_message(self) -> None:
        self.command.responses["stop"] = (1, "", "Error response from daemon: cannot stop container: temp-fe: permission denied")

        result = self._allowing_everything().execute({"type": "stop", "container": "temp-fe"}).result

        self.assertFalse(result["ok"])
        self.assertIn("permission denied", result["error"])

    def test_container_actions_check_the_name_like_log_requests(self) -> None:
        executor = self._allowing_everything()

        self.assertIn("not in the current container list", self._refused({"type": "stop", "container": "other"}, executor))
        for name in ("--help", "-t", "a b", None):
            with self.subTest(name=name):
                self.assertIn("invalid container name", self._refused({"type": "start", "container": name}, executor))

    def test_power_is_accepted_first_and_carried_out_only_after_delivery(self) -> None:
        systemctl = FakeSystemctl()
        outcome = self._allowing_everything(systemctl).execute({"type": "reboot", "container": "ignored"})

        self.assertTrue(outcome.result["ok"])
        self.assertEqual([], systemctl.calls, "nothing may happen before the API has the answer")
        self.assertIsNotNone(outcome.after_delivery)

        outcome.after_delivery()
        self.assertTrue(systemctl.ran.wait(5))
        self.assertEqual([[sys.executable, "reboot"]], systemctl.calls)
        self.assertEqual([], self.command.calls)

    def test_power_is_refused_up_front_when_systemctl_is_missing(self) -> None:
        executor = self._allowing_everything(systemctl_path="definitely-not-installed-systemctl")

        self.assertIn("was not found", self._refused({"type": "poweroff"}, executor))

    def test_other_command_types_are_refused(self) -> None:
        self.assertIn("unsupported", self._refused({"type": "exec", "container": "temp-fe"}))
        self.assertIn("unsupported", self._refused({"container": "temp-fe"}))
        self.assertIn("unsupported", self._refused({"type": "exec", "container": "temp-fe"}, self._allowing_everything()))

    def test_containers_not_in_the_own_list_are_refused(self) -> None:
        self.assertIn("not in the current container list", self._refused({"type": "logs", "container": "other"}))

    def test_names_that_are_not_container_names_are_refused(self) -> None:
        for name in ("--help", "-f", "a b", "../etc", "", None, 42, "x;rm -rf /"):
            with self.subTest(name=name):
                self.assertIn("invalid container name", self._refused({"type": "logs", "container": name}))

    def test_malformed_since_is_refused(self) -> None:
        self.assertIn("invalid since", self._refused({"type": "logs", "container": "temp-fe", "since": "--until=now"}))

    def test_an_unknown_name_is_rechecked_once_against_docker(self) -> None:
        refreshed = []
        fetcher = LogFetcher(self.command, max_lines=5000, max_bytes=100_000)
        executor = CommandExecutor(
            fetcher, known_containers=set, max_lines=5000,
            refresh_containers=lambda: refreshed.append(1) or {"brand-new"},
        )

        self.assertTrue(executor.execute({"type": "logs", "container": "brand-new"}).result["ok"])
        self.assertFalse(executor.execute({"type": "logs", "container": "never-existed"}).result["ok"])
        self.assertEqual(2, len(refreshed))

    def test_the_tail_is_clamped(self) -> None:
        self.executor.execute({"type": "logs", "container": "temp-fe", "tail": 10**9})
        self.executor.execute({"type": "logs", "container": "temp-fe", "tail": -5})

        self.assertEqual("5000", self.command.calls[0][3])
        self.assertEqual("1", self.command.calls[1][3])

    def test_a_backup_is_refused_until_a_unit_is_named(self) -> None:
        self.assertIn("not set up", self._refused({"type": "backup"}, self._allowing_everything()))

    def test_a_backup_starts_the_configured_unit_whatever_the_command_says(self) -> None:
        systemctl = FakeBackupUnit()
        executor = CommandExecutor(
            LogFetcher(self.command, max_lines=10, max_bytes=1000), known_containers=set, max_lines=10,
            allowed=("backup",), backup=BackupControl(UNIT, runner=systemctl),
        )

        outcome = executor.execute({"type": "backup", "container": "ssh.service", "unit": "ssh.service"})

        self.assertEqual({"ok": True, "error": None, "truncated": False, "lines": []}, outcome.result)
        self.assertIsNone(outcome.after_delivery)
        self.assertEqual([["systemctl", "start", "--no-block", "--", UNIT]], systemctl.started)
        self.assertEqual([], self.command.calls)


class BackupControlTests(unittest.TestCase):
    def _run(self, systemctl: FakeBackupUnit, now: float = 10_000.0) -> dict:
        return BackupControl(UNIT, runner=systemctl, clock=lambda: now).run()

    def _refused(self, systemctl: FakeBackupUnit, now: float = 10_000.0) -> str:
        result = self._run(systemctl, now)
        self.assertFalse(result["ok"])
        self.assertEqual([], systemctl.started)
        return result["error"]

    def test_one_that_runs_is_left_alone(self) -> None:
        for active in ("activating", "active", "deactivating", "reloading"):
            with self.subTest(active=active):
                self.assertIn("already running", self._refused(FakeBackupUnit(active)))

    def test_there_is_a_pause_after_each_run_good_or_bad(self) -> None:
        for active in ("inactive", "failed"):
            with self.subTest(active=active):
                self.assertIn("less than 10 minutes ago", self._refused(FakeBackupUnit(active, ended=9_500)))
                self.assertTrue(self._run(FakeBackupUnit(active, ended=9_399))["ok"])

    def test_the_first_run_after_a_start_of_the_host_needs_no_pause(self) -> None:
        self.assertTrue(self._run(FakeBackupUnit(ended=0), now=60.0)["ok"])

    def test_the_pause_holds_even_if_systemd_forgot_the_last_run(self) -> None:
        now = [10_000.0]
        systemctl = FakeBackupUnit(ended=0)
        control = BackupControl(UNIT, runner=systemctl, clock=lambda: now[0])

        self.assertTrue(control.run()["ok"])
        now[0] += 599
        self.assertIn("less than 10 minutes ago", control.run()["error"])
        now[0] += 1
        self.assertTrue(control.run()["ok"])
        self.assertEqual(2, len(systemctl.started))

    def test_a_unit_that_does_not_exist_is_named(self) -> None:
        self.assertIn(f"{UNIT} is not installed", self._refused(FakeBackupUnit(load="not-found")))

    def test_a_systemctl_that_fails_says_why(self) -> None:
        result = self._run(FakeBackupUnit(start=4))
        self.assertEqual((False, "systemctl start failed: Access denied"), (result["ok"], result["error"]))

        silent = FakeBackupUnit()
        silent.shown = ""
        self.assertIn("did not report", self._refused(silent))

    def test_a_systemctl_that_does_not_answer_or_exist_is_an_answer_too(self) -> None:
        def hangs(args: Sequence[str]) -> subprocess.CompletedProcess:
            raise subprocess.TimeoutExpired(list(args), 8)

        self.assertIn("timed out", BackupControl(UNIT, runner=hangs).run()["error"])
        self.assertFalse(BackupControl(UNIT, executable="definitely-not-installed-systemctl").run()["ok"])


if __name__ == "__main__":
    unittest.main()
