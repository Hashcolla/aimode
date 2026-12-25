"""Opens and closes apps, and checks that it really worked.

Starting an app with "vlc &" always looks like a success, even when vlc isn't installed. So the AI
gets these functions instead, and hears what actually happened."""
import configparser
import difflib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from . import state

_SESSION = ("WAYLAND_DISPLAY", "DISPLAY", "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE", "HYPRLAND_INSTANCE_SIGNATURE")
_INTERPRETER = re.compile(r"(python|perl|ruby|node|bash|sh|gjs)[\d.]*$")


class AppError(Exception):
    """Why an app couldn't be opened, in words for the AI."""


def session():
    """The variables that lead to the user's desktop. Over SSH they are missing, so ask the user's systemd."""
    found = {k: os.environ[k] for k in _SESSION if os.environ.get(k)}
    if "WAYLAND_DISPLAY" in found or "DISPLAY" in found:
        return found
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return found
    for line in out.splitlines():
        name, _, value = line.partition("=")
        if name in _SESSION and value:
            found[name] = value.strip("\"'")
    return found


def environment():
    """What programs get: everything but the API key, plus the way to the desktop."""
    return {**{k: v for k, v in os.environ.items() if k not in state.KEY_NAMES}, **session()}


def desktop():
    """Such as "Hyprland", "GNOME" or "KDE". Empty in a text console."""
    found = session()
    if "WAYLAND_DISPLAY" not in found and "DISPLAY" not in found:
        return ""
    return found.get("XDG_CURRENT_DESKTOP", "").split(":")[-1] or "unknown"


# ---- finding apps ------------------------------------------------------
def installed():
    """{id: (name, command)} of the apps in the app menu."""
    apps = {}
    folders = [os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share",
               *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"),
               "/run/current-system/sw/share", f"/etc/profiles/per-user/{os.environ.get('USER', '')}/share"]
    for folder in folders:
        for path in sorted(Path(folder, "applications").glob("*.desktop")):
            if path.stem in apps:
                continue
            parser = configparser.RawConfigParser(strict=False, interpolation=None)
            try:
                parser.read_string(path.read_text(encoding="utf-8", errors="replace"))
                entry = parser["Desktop Entry"]
                words = [w for w in shlex.split(entry.get("Exec", "")) if not re.fullmatch(r"%\w", w)]
            except (OSError, configparser.Error, KeyError, ValueError):
                continue
            if words and entry.get("NoDisplay", "").lower() != "true":
                apps[path.stem] = (entry.get("Name", path.stem), words)
    return apps


def find(app):
    """The command that starts an app, from its command, its name in the menu, or part of that name."""
    if path := shutil.which(os.path.expanduser(app), path=environment().get("PATH")):
        return [path]
    menu, wanted = installed(), app.lower().strip()
    names = {key: {key.lower(), key.lower().rpartition(".")[2], name.lower(), os.path.basename(words[0]).lower()}
             for key, (name, words) in menu.items()}
    matches = [k for k, n in names.items() if wanted in n] or [k for k, n in names.items() if any(wanted in x for x in n)]
    if matches:
        return menu[matches[0]][1]
    close = difflib.get_close_matches(wanted, {x: 1 for n in names.values() for x in n}, 3, 0.7)
    raise AppError(f"{app} isn't installed." + (f" Similar: {', '.join(close)}." if close else "")
                   + f" Apps in the menu: {', '.join(sorted(name for name, _ in menu.values())[:60]) or 'none'}.")


# ---- opening -----------------------------------------------------------
def windows():
    """Hyprland's open windows, or None on other desktops, which don't tell."""
    found = session()
    if "HYPRLAND_INSTANCE_SIGNATURE" not in found:
        return None
    try:
        out = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=5, env=environment()).stdout
        return {w["address"]: {"app": w["class"], "title": w["title"], "workspace": w["workspace"]["id"]} for w in json.loads(out)}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def launch(command, wait=3.0, window_wait=12.0):
    """Start an app on its own, so that it stays open after aimode. Returns what happened."""
    if not desktop():
        raise AppError("There is no desktop running, only a text console, so apps with windows can't open.")
    before, end = windows(), time.monotonic() + wait
    with tempfile.TemporaryFile() as out:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=environment(),
                                       cwd=Path.home(), start_new_session=True)
        except OSError as e:
            raise AppError(f"It couldn't start: {e.strerror}.") from None
        code = None
        try:
            code = process.wait(wait)
        except subprocess.TimeoutExpired:
            pass
        if code:
            size = os.fstat(out.fileno()).st_size
            printed = os.pread(out.fileno(), 1500, max(0, size - 1500)).decode(errors="replace").strip()
            raise AppError(f"It closed right away with code {code}. It printed: {printed or 'nothing'}")
    result = {"opened": True}
    if before is None:
        result["checked"] = "It's running." if code is None else "It handed over to a copy that was already open."
        return result
    end += window_wait
    while True:
        new = [w for address, w in (windows() or {}).items() if address not in before]
        if new:
            return {**result, "window": new[0]}
        if process.poll():
            raise AppError(f"It closed with code {process.returncode} before it showed a window.")
        if time.monotonic() > end:
            return {**result, "checked": "It's running, but no new window has appeared yet." if process.poll() is None else
                    "It handed over to a copy that was already open."}
        time.sleep(0.3)


# ---- closing -----------------------------------------------------------
def _name(word):
    """NixOS starts many apps through a wrapper, so vlc runs as .vlc-wrapped."""
    return re.sub(r"^\.(.+)-wrapped$", r"\1", os.path.basename(word)).lower()


def running(app):
    """This user's processes that are this app, not just ones that mention it. Never aimode or the terminal it runs in."""
    wanted, mine, pid = _name(app), set(), os.getpid()
    while pid > 1:
        mine.add(pid)
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            break
    found = []
    for folder in Path("/proc").glob("[0-9]*"):
        try:
            words = folder.joinpath("cmdline").read_bytes().decode(errors="replace").split("\0")
            if folder.stat().st_uid != os.getuid() or int(folder.name) in mine or not words[0]:
                continue
            script = next((w for w in words[1:] if not w.startswith("-")), "") if _INTERPRETER.match(_name(words[0])) else ""
            if wanted in (_name(words[0]), _name(script)):
                found.append(int(folder.name))
        except (OSError, ValueError):
            continue
    return found


def close(app, wait=6.0):
    """Ask an app to close, like closing its window does. Returns whether it's gone."""
    names = {_name(app)}
    try:
        names.add(_name(find(app)[0]))
    except AppError:
        pass
    targets = {pid for name in names for pid in running(name)}
    if not targets:
        return {"closed": False, "reason": f"{app} isn't open, or it runs under another name."}
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    end = time.monotonic() + wait
    while left := {pid for name in names for pid in running(name)} & targets:
        if time.monotonic() > end:
            return {"closed": False, "reason": "It was asked to close but is still open. It may be asking the user something.",
                    "still_running": sorted(left)}
        time.sleep(0.2)
    return {"closed": True}
