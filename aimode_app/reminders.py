"""Alarms and reminders that really ring.

Each one is a systemd timer of the user, so it works after aimode is closed and after a restart. One that was
missed because the computer was off rings at the next sign-in."""
import datetime
import io
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path

PREFIX = "aimode-reminder-"
FORMAT = "%Y-%m-%d %H:%M"


class ReminderError(Exception):
    """Why it couldn't be set, in words for the AI."""


def _folder():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"


def _systemctl(*args):
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ReminderError(f"Alarms need systemd, and it can't be reached: {e}") from None


def _command():
    """How the timer starts aimode. The system's path stays valid when aimode is updated."""
    system = Path("/run/current-system/sw/bin/aimode")
    script = Path(sys.argv[0]).resolve()
    return [str(system)] if system.exists() else [sys.executable, str(script)]


def when(at=None, minutes=None, now=None):
    now = now or datetime.datetime.now()
    if (at is None) == (minutes is None):
        raise ReminderError("Give either at or minutes.")
    if minutes is not None:
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not 0 < minutes <= 60 * 24 * 366:
            raise ReminderError("minutes must be a number above 0.")
        return (now + datetime.timedelta(minutes=minutes)).replace(microsecond=0)
    try:
        moment = datetime.datetime.strptime(str(at).strip().replace("T", " ")[:16], FORMAT)
    except ValueError:
        raise ReminderError("at must look like 2026-12-31 20:00.") from None
    if moment <= now:
        raise ReminderError(f"{at} is in the past. It is now {now.strftime(FORMAT)}.")
    return moment


def add(text, at=None, minutes=None):
    moment, text = when(at, minutes), " ".join(str(text).split())[:200] or "Alarm"
    number = 1 + max([r["id"] for r in everything()], default=0)
    name, folder = f"{PREFIX}{number}", _folder()
    folder.mkdir(parents=True, exist_ok=True)
    start = " ".join(f'"{w}"' for w in [*_command(), "--ring", str(number)])
    (folder / f"{name}.json").write_text(json.dumps({"text": text, "at": moment.isoformat(sep=" ")}))
    (folder / f"{name}.service").write_text(f"[Unit]\nDescription=aimode reminder\n\n[Service]\nType=oneshot\nExecStart={start}\n")
    (folder / f"{name}.timer").write_text(
        f"[Unit]\nDescription=aimode reminder\n\n[Timer]\nOnCalendar={moment:%Y-%m-%d %H:%M:%S}\nAccuracySec=1s\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n")
    _systemctl("daemon-reload")
    result = _systemctl("enable", "--now", f"{name}.timer")
    # Believe systemd, not ourselves: only an active timer will ring.
    if _systemctl("is-active", f"{name}.timer").stdout.strip() != "active":
        remove(number)
        raise ReminderError(f"The alarm couldn't be set: {result.stderr.strip()[-300:] or 'the timer did not start'}")
    return {"id": number, "text": text, "rings_at": moment.strftime("%Y-%m-%d %H:%M:%S")}


def everything():
    found = []
    for path in _folder().glob(f"{PREFIX}*.json"):
        try:
            data = json.loads(path.read_text())
            found.append({"id": int(path.stem.removeprefix(PREFIX)), "text": data["text"], "rings_at": data["at"]})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda r: r["rings_at"])


def remove(number):
    """Returns whether there was one."""
    name = f"{PREFIX}{int(number)}"
    there = (_folder() / f"{name}.json").exists()
    _systemctl("disable", "--now", f"{name}.timer")
    for kind in ("json", "timer", "service"):
        (_folder() / f"{name}.{kind}").unlink(missing_ok=True)
    _systemctl("daemon-reload")
    return there


# ---- ringing -----------------------------------------------------------
def tone(seconds=2.0, rate=22050):
    """Two short beeps and a pause, as a WAV file."""
    samples = []
    for i in range(int(seconds * rate)):
        t = i / rate
        on = t % 0.3 < 0.18 and t < 0.6
        samples.append(int(9000 * math.sin(2 * math.pi * 880 * t)) if on else 0)
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return out.getvalue()


def ring(number, repeat=15):
    """What the timer runs: show the text, and beep for half a minute."""
    os.environ["PATH"] = os.environ.get("PATH", "") + ":/run/current-system/sw/bin:/usr/bin:/bin"
    entry = next((r for r in everything() if r["id"] == number), None)
    if entry is None:
        return 1
    late = datetime.datetime.now() - datetime.datetime.fromisoformat(entry["rings_at"])
    title = "Reminder" if late.total_seconds() < 120 else f"Missed at {entry['rings_at'][:16]}"
    for _ in range(100):  # a missed one rings at sign-in, when the desktop may need a while to start
        shown = subprocess.run(  # urgency 2 stays on the screen until the user closes it
            ["busctl", "--user", "call", "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
             "org.freedesktop.Notifications", "Notify", "susssasa{sv}i", "aimode", "0", "alarm-symbolic", title, entry["text"],
             "0", "1", "urgency", "y", "2", "0"], capture_output=True, text=True)
        if shown.returncode == 0:
            break
        time.sleep(3)
    print(f"notification: {'shown' if shown.returncode == 0 else shown.stderr.strip()}")
    player = next((p for p in ("pw-play", "paplay", "aplay") if shutil.which(p)), None)
    if player:
        path = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / f"{PREFIX}{number}.wav"
        path.write_bytes(tone())
        for _ in range(repeat):
            if subprocess.run([player, str(path)], capture_output=True).returncode:
                break
            time.sleep(0.1)
        path.unlink(missing_ok=True)
    # Not remove(): that would stop the service that is running this.
    for kind in ("json", "timer", "service"):
        (_folder() / f"{PREFIX}{number}.{kind}").unlink(missing_ok=True)
    (_folder() / f"timers.target.wants/{PREFIX}{number}.timer").unlink(missing_ok=True)
    return 0
