"""`bolo schedule`: run `bolo collect` automatically twice a day.

Windows: one Task Scheduler task with a trigger per collection time. It runs
under your account while you are logged in (no password stored), catches up
after the laptop was asleep or off, and needs a network connection.
It starts pythonw.exe, so no console window pops up.
Linux / Raspberry Pi: prints crontab lines to install by hand.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from bolo.config import PROJECT_ROOT

TASK_NAME = "bolo collect prices"


def venv_python(windowless: bool = True) -> Path:
    scripts = PROJECT_ROOT / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    name = ("pythonw.exe" if windowless else "python.exe") if sys.platform == "win32" else "python"
    return scripts / name


def task_xml(times: tuple[str, ...], *, python: Path, workdir: Path, start: date) -> str:
    triggers = "".join(
        f"""
    <CalendarTrigger>
      <StartBoundary>{start.isoformat()}T{t}:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>"""
        for t in times
    )
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Snapshot supermarket prices for bolo (bolo collect).</Description>
  </RegistrationInfo>
  <Triggers>{triggers}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
    <RestartOnFailure>
      <Interval>PT15M</Interval>
      <Count>2</Count>
    </RestartOnFailure>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(python))}</Command>
      <Arguments>-m bolo.cli collect --quiet</Arguments>
      <WorkingDirectory>{escape(str(workdir))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def cron_lines(times: tuple[str, ...]) -> str:
    py = venv_python(windowless=False)
    lines = []
    for t in times:
        hh, mm = t.split(":")
        lines.append(
            f"{int(mm)} {int(hh)} * * * cd {PROJECT_ROOT} && {py} -m bolo.cli collect --quiet"
        )
    return "\n".join(lines)


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, check=False)


def install(times: tuple[str, ...]) -> str:
    if sys.platform != "win32":
        return "Add these lines with `crontab -e`:\n" + cron_lines(times)
    python = venv_python()
    if not python.exists():
        raise FileNotFoundError(f"{python} not found; run `uv sync` first")
    xml = task_xml(
        times, python=python, workdir=PROJECT_ROOT, start=date.today() + timedelta(days=0)
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "task.xml"
        path.write_text(xml, encoding="utf-16")
        result = _schtasks("/Create", "/TN", TASK_NAME, "/XML", str(path), "/F")
    if result.returncode != 0:
        raise RuntimeError(f"schtasks failed: {result.stderr.strip() or result.stdout.strip()}")
    return f"Scheduled task '{TASK_NAME}' runs `bolo collect` daily at {', '.join(times)}."


def remove() -> str:
    if sys.platform != "win32":
        return "Remove the bolo lines with `crontab -e`."
    result = _schtasks("/Delete", "/TN", TASK_NAME, "/F")
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return f"Removed scheduled task '{TASK_NAME}'."


def show() -> str:
    if sys.platform != "win32":
        return "Check with `crontab -l`. Expected lines:\n" + cron_lines(("07:30", "18:30"))
    result = _schtasks("/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST")
    if result.returncode != 0:
        return f"No scheduled task '{TASK_NAME}'. Create it with: uv run bolo schedule install"
    keep = (
        "TaskName",
        "Next Run Time",
        "Status",
        "Last Run Time",
        "Last Result",
        "Start Time",
        "Schedule Type",
        "Task To Run",
    )
    return "\n".join(line for line in result.stdout.splitlines() if line.strip().startswith(keep))
