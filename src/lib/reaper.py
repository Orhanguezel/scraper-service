"""Orphaned-browser reaper.

Two layers of cleanup for Chromium / Playwright-driver processes that
survive a job (hung ``browser.close()`` under memory pressure, killed
worker, scrapling subprocess.Popen never waitpid'd, etc.). Pure stdlib,
Linux ``/proc`` based — no extra dependency.

  1. ``_reap_zombies()`` — calls ``os.waitpid(-1, WNOHANG)`` in a loop to
     drain defunct child processes of the current worker. Required because
     SIGKILL does nothing to a zombie: only the parent waitpid()'ing
     removes the entry from the kernel process table. Without this,
     scrapling/playwright subprocesses accumulate as ``<defunct>`` until
     the worker is restarted.

  2. ``_kill_old_orphans()`` — old behaviour: scan ``/proc``, find live
     Chromium processes that match Playwright markers AND are older than
     ``REAPER_MAX_AGE_SECONDS`` (default 900s, comfortably longer than
     the 600s arq ``job_timeout``), SIGKILL them.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import shutil
import signal
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_BROWSER_MARKERS = (
    "playwright_chromiumdev_profile",
    "ms-playwright",
)
_TMP_PROFILE_GLOBS = (
    "playwright_chromiumdev_profile-*",
    ".org.chromium.Chromium.*",
)

_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _uptime_seconds() -> float | None:
    try:
        with open("/proc/uptime", encoding="ascii") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError):
        return None


def _proc_age_seconds(pid: str, uptime: float) -> float | None:
    """Process age from /proc/<pid>/stat field 22 (starttime, clock ticks)."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            data = fh.read()
        # comm may contain ')'; split on the last ')' to stay correct.
        after = data[data.rfind(")") + 2 :].split()
        starttime_ticks = float(after[19])  # field 22 -> index 19 post-comm
    except (OSError, ValueError, IndexError):
        return None
    return uptime - (starttime_ticks / _CLK_TCK)


def _cmdline(pid: str) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def _reap_zombies() -> int:
    """Drain defunct child processes of the current worker.

    Why: scrapling/playwright spawn Chromium subprocesses inside
    ``asyncio.to_thread``; when the Popen wrapper is GC'd without an
    explicit ``.wait()`` (or the browser close path bails on an
    exception), the kernel keeps the child as ``<defunct>`` until the
    parent waitpid()s it. Loop ``waitpid(-1, WNOHANG)`` until no more
    reapable children remain.
    """
    reaped = 0
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except OSError as exc:
            if exc.errno == errno.ECHILD:
                break  # no child processes at all
            logger.debug("reaper waitpid error: %s", exc)
            break
        if pid == 0:
            break  # children exist but none have exited
        reaped += 1
    return reaped


def reap_orphan_browsers(max_age_seconds: int, *, drain_children: bool = True) -> dict[str, int]:
    """Kill stale Playwright browsers, drain zombie children, clean tmp profiles.

    Returns counts for observability/logging. Safe to call when /proc is
    unavailable (non-Linux / restricted): it simply no-ops.

    ``drain_children=False`` is for the API process: it awaits its own
    ``asyncio`` subprocesses (PDF worker), and ``waitpid(-1)`` here would steal
    their exit status. Browsers there are children of the Playwright driver,
    which reaps them itself.
    """
    zombies = _reap_zombies() if drain_children else 0

    killed = 0
    scanned = 0
    proc_root = Path("/proc")
    uptime = _uptime_seconds()
    if uptime is not None and proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = entry.name
            if pid == str(os.getpid()):
                continue
            cmd = _cmdline(pid)
            if "chrome" not in cmd and "chromium" not in cmd:
                continue
            if not any(marker in cmd for marker in _BROWSER_MARKERS):
                continue
            scanned += 1
            age = _proc_age_seconds(pid, uptime)
            if age is None or age < max_age_seconds:
                continue
            try:
                os.kill(int(pid), signal.SIGKILL)
                killed += 1
                logger.warning("reaper killed orphan browser pid=%s age=%ds", pid, int(age))
            except (OSError, ValueError) as exc:
                logger.debug("reaper could not kill pid=%s: %s", pid, exc)

    # Second waitpid sweep: SIGKILL'd browsers above need reaping too.
    if drain_children:
        zombies += _reap_zombies()

    cleaned = _clean_tmp_profiles(max_age_seconds)
    if killed or cleaned or zombies:
        logger.info(
            "reaper sweep: scanned=%d killed=%d zombies_reaped=%d tmp_dirs_removed=%d",
            scanned, killed, zombies, cleaned,
        )
    return {
        "scanned": scanned,
        "killed": killed,
        "zombies_reaped": zombies,
        "tmp_removed": cleaned,
    }


async def reap_periodically(max_age_seconds: int, interval_seconds: int) -> None:
    """Enforce a wall-clock limit on browsers started by this container.

    Scrapling's Cloudflare solver recurses without a limit and runs in a thread,
    so it cannot be cancelled; killing its browser is what makes it return. The
    arq cron cannot do this for the API: containers do not share ``/proc``.
    """
    while True:
        try:
            await asyncio.to_thread(reap_orphan_browsers, max_age_seconds, drain_children=False)
        except Exception:
            logger.exception("reaper sweep failed")
        await asyncio.sleep(interval_seconds)


def _clean_tmp_profiles(max_age_seconds: int) -> int:
    removed = 0
    tmp = Path("/tmp")
    now = time.time()
    if not tmp.is_dir():
        return 0
    for pattern in _TMP_PROFILE_GLOBS:
        for path in tmp.glob(pattern):
            try:
                if now - path.stat().st_mtime < max_age_seconds:
                    continue
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
    return removed
