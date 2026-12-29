"""Starts the host's own backup, as asked from the dashboard."""

from __future__ import annotations

import logging
import subprocess
import time
from typing import Callable, Dict, Sequence

#: Between the end of one run and the start of the next asked for from the
#: dashboard: whoever gets hold of it must not keep the disks busy.
MINIMUM_PAUSE_SECONDS = 600.0

#: Each systemctl call only asks or tells systemd; it never waits for the backup.
_TIMEOUT_SECONDS = 8

_PROPERTIES = ("LoadState", "ActiveState", "ExecMainExitTimestampMonotonic")


class BackupControl:
    """``systemctl start --no-block <unit>`` -- the unit named in the config, never by the caller.

    The answer means "started", not "finished": a backup takes minutes, and
    reports about itself in a status file the dashboard reads. The unit runs
    under its own limits, apart from this process. A run that is going on is
    never disturbed: a second one is refused, and so is one right after it.
    """

    def __init__(
        self,
        unit: str,
        executable: str = "systemctl",
        runner: Callable[[Sequence[str]], subprocess.CompletedProcess] | None = None,
        clock: Callable[[], float] = time.monotonic,
        minimum_pause_seconds: float = MINIMUM_PAUSE_SECONDS,
    ) -> None:
        self._unit = unit
        self._executable = executable
        self._runner = runner or _run
        # systemd's monotonic timestamps and time.monotonic() are the same clock on Linux.
        self._clock = clock
        self._pause = minimum_pause_seconds
        # systemd forgets when a service ended once nothing refers to it, such as a timer.
        self._started_at: float | None = None
        self._log = logging.getLogger(self.__class__.__name__)

    def run(self) -> dict:
        try:
            problem = self._problem()
            if problem is None:
                self._systemctl("start", "--no-block", "--", self._unit)
                self._started_at = self._clock()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            problem = str(exc)

        if problem is not None:
            self._log.warning("Dashboard request: %s not started: %s", self._unit, problem)
            return {"ok": False, "error": problem[:500], "truncated": False, "lines": []}
        self._log.info("Dashboard request: started %s", self._unit)
        return {"ok": True, "error": None, "truncated": False, "lines": []}

    def _problem(self) -> str | None:
        """Why it may not be started now, or None."""
        state = self._show()
        if state["LoadState"] != "loaded":
            return f"{self._unit} is not installed on this host"
        if state["ActiveState"] not in ("inactive", "failed"):
            return "a backup is already running"

        now = self._clock()
        # 0: it has not run since the host started, as far as systemd remembers.
        ended = int(state["ExecMainExitTimestampMonotonic"]) / 1_000_000
        if ended and now - ended < self._pause:
            return f"its last run ended less than {self._pause / 60:g} minutes ago"
        if self._started_at is not None and now - self._started_at < self._pause:
            return f"it was started less than {self._pause / 60:g} minutes ago"
        return None

    def _show(self) -> Dict[str, str]:
        output = self._systemctl("show", f"--property={','.join(_PROPERTIES)}", "--", self._unit)
        state = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        missing = [name for name in _PROPERTIES if name not in state]
        if missing:
            raise ValueError(f"systemctl show did not report {', '.join(missing)}")
        return state

    def _systemctl(self, *args: str) -> str:
        completed = self._runner([self._executable, *args])
        if completed.returncode != 0:
            error = (completed.stderr or "").strip() or f"exit code {completed.returncode}"
            raise ValueError(f"systemctl {args[0]} failed: {error}")
        return completed.stdout


def _run(args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 - fixed executable, list args
        list(args), capture_output=True, text=True, timeout=_TIMEOUT_SECONDS, check=False
    )
