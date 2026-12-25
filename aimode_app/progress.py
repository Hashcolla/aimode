"""Says in plain words what a command is doing, and how far along it is.

The label comes from the command itself, not from the AI, so it can't claim
something else than what runs."""
import os
import re
import shlex
from pathlib import Path

from .policy import without_settings_text

# (command names, a pattern the whole step must match or None, while it runs, when it's done). First match wins, so
# the most important work in a line decides what it's called.
_LABELS = [
    ("nixos-rebuild", r"\b(dry-build|dry-activate|build)\b", "Checking the new settings", "Checked the new settings"),
    ("nixos-rebuild", r"--rollback", "Going back to the previous system", "Went back to the previous system"),
    ("nixos-rebuild", None, "Updating the system", "Updated the system"),
    ("scp sftp rclone sendmail mail", None, "Uploading", "Uploaded"),
    ("rsync", r"\s[\w.@-]+:", "Uploading", "Uploaded"),
    ("git", r"\bgit\b.*\bpush\b", "Uploading", "Uploaded"),
    ("curl", r"\s-[A-Za-z]*[dFT]\b|--data|--form|--upload-file", "Uploading", "Uploaded"),
    ("curl wget aria2c yt-dlp", None, "Downloading", "Downloaded"),
    ("git", r"\bgit\b.*\b(clone|pull|fetch)\b", "Downloading", "Downloaded"),
    ("nix-collect-garbage", None, "Deleting old versions", "Deleted old versions"),
    ("nix npm pip pip3 pipx cargo flatpak apt apt-get dnf pacman docker podman", r"\b(add|install|i|pull|update|upgrade)\b",
     "Installing", "Installed"),
    ("nix nix-shell npx uvx", None, "Running a program", "Ran a program"),
    ("rm rmdir shred unlink trash gio", None, "Deleting", "Deleted"),
    ("unzip gunzip unxz unzstd bunzip2 unrar", None, "Unzipping", "Unzipped"),
    ("tar bsdtar", r"tar\s+(-{0,2}[A-Za-z]*x|.*\s-[A-Za-z]*x|.*--extract)", "Unzipping", "Unzipped"),
    ("7z 7za", r"\s[xe]\s", "Unzipping", "Unzipped"),
    ("tar bsdtar zip gzip xz zstd bzip2 7z 7za", None, "Compressing", "Compressed"),
    ("mv rename", None, "Moving", "Moved"),
    ("cp rsync install dd", None, "Copying", "Copied"),
    ("reboot", None, "Restarting", "Restarting"),
    ("shutdown poweroff halt", None, "Shutting down", "Shutting down"),
    ("systemctl", r"\breboot\b", "Restarting", "Restarting"),
    ("systemctl", r"\b(poweroff|halt|suspend|hibernate)\b", "Shutting down", "Shutting down"),
    ("ssh", None, "Working on another computer", "Worked on another computer"),
    ("pkill kill", None, "Stopping a program", "Stopped a program"),
    ("ffmpeg ffprobe convert magick sox gs pandoc libreoffice", None, "Processing", "Processed"),
    ("make cmake gcc g++ cargo go npm ninja docker", r"\b(make|gcc|g\+\+|ninja|build)\b", "Building", "Built"),
    ("systemctl", r"\b(start|stop|restart|reload|enable|disable)\b", "Changing a service", "Changed a service"),
    ("wpctl pactl amixer playerctl brightnessctl gsettings dconf xdg-settings xdg-mime hyprctl nmcli bluetoothctl rfkill "
     "timedatectl localectl hostnamectl powerprofilesctl loadkeys setfont", r"\s(set|write|apply|dispatch|reload|keyword|toggle|on|off|"
     r"connect|modify|up|down|play|pause|play-pause|next|previous|power|pair|block|unblock|default)\b|\sset-|\s\d+%",
     "Changing settings", "Changed settings"),
    ("tee", None, "Writing files", "Wrote files"),
    ("sed perl", r"\s-[A-Za-z]*i", "Editing files", "Edited files"),
    ("cat echo printf", r"(?<![\d&>])>>?\s*(?!/dev/null|&)", "Writing files", "Wrote files"),
    ("mkdir touch ln", None, "Creating files", "Created files"),
    ("chmod chown setfacl", None, "Changing permissions", "Changed permissions"),
    ("find", r"-delete|-exec\w*\s+rm\b", "Deleting", "Deleted"),
    ("find grep rg fd locate which whereis", None, "Searching", "Searched"),
    ("cat head tail less ls stat file tree wc diff readlink realpath", None, "Reading files", "Read files"),
    ("uname uptime lscpu lsblk lsusb lspci free df du ip ps top id whoami date nproc journalctl systemctl hostnamectl "
     "timedatectl localectl nmcli wpctl pactl hyprctl sensors nixos-version dmesg bluetoothctl", None,
     "Checking this computer", "Checked this computer"),
]
_LABELS = [(set(names.split()), re.compile(p, re.S) if p else None, doing, done) for names, p, doing, done in _LABELS]
_WRAPPERS = {"sudo", "env", "nohup", "time", "exec", "command", "nice", "ionice", "xargs", "then", "do", "else", "if", "!", "{"}


def _programs(command):
    """The names of the programs in a shell line. Rough, because it only picks a label."""
    names = set()
    for part in re.split(r"[;&|\n()`]+", command):
        for word in part.split():
            if word.startswith("-") or re.match(r"\w+=", word):
                continue
            name = os.path.basename(word.strip("'\""))
            if name not in _WRAPPERS:
                names.add(name)
                break
    return names


def _subject(command, doing):
    """What a simple command works on, such as "photos" or "3 items". Empty when that isn't clear."""
    if doing not in ("Copying", "Moving", "Deleting", "Downloading", "Unzipping") or re.search(r"[;&|<>`$\n]", command):
        return ""
    try:
        words = shlex.split(command)
    except ValueError:
        return ""
    words = words[1:] if words[0] == "sudo" else words
    things = [w for w in words[1:] if not w.startswith("-")]
    if doing == "Downloading":
        things = [w for w in things if "://" in w]
    elif doing == "Unzipping":
        things = [w for w in things if re.search(r"\.(zip|rar|7z|t?gz|t?xz|zst|t?bz2|tar)$", w)][:1]
    elif words[0] not in ("cp", "mv", "rm") or re.search(r"\s(-t|--target)", command):
        return ""
    elif doing != "Deleting":
        things = things[:-1]
    if len(things) != 1 or (doing != "Downloading" and re.search(r"[*?\[{]", things[0])):
        return f" {len(things)} items" if len(things) > 1 else ""
    name = re.sub(r"[?#].*", "", things[0]).rstrip("/").rpartition("/")[2]
    return f" {name if len(name) <= 40 else name[:37] + '...'}" if name.strip(".") else ""


def describe(command):
    """The label with what it's about, such as ("Copying photos", "Copied photos")."""
    doing, done = label(command)
    subject = _subject(command, doing)
    return doing + subject, done + subject


def label(command):
    """(while it runs, when it's done), such as ("Copying", "Copied")."""
    command = without_settings_text(command)
    names = _programs(command)
    for programs, pattern, doing, done in _LABELS:
        if programs & names and (pattern is None or pattern.search(command)):
            return doing, done
    return "Running a command", "Ran a command"


class Watcher:
    """Follows one running command and turns it into a line of text."""
    _PERCENT = re.compile(r"(?<![\d.])(\d{1,3})(?:\.\d+)?\s?%")
    # Without a terminal, curl prints a table whose first column is the percentage.
    _CURL = re.compile(r"^\s*(\d{1,3})\s+[\d.]+[kMGTP]?\s+\d{1,3}\s+[\d.]+[kMGTP]?\s+\d", re.M)
    _NIX_TOTAL = re.compile(r"^(?:this|these (\d+)) (?:path|derivation)s? will be (?:fetched|built)", re.M)
    _NIX_STEP = re.compile(r"^(copying path|building) '/nix/store/\w{32}-([^']+)'", re.M)

    def __init__(self, command):
        self.kind, self.doing = label(command)[0], describe(command)[0]
        self.total = self.steps = 0      # what Nix said it will do, and what it has started
        self.said = None                 # a percentage that the program printed
        self.copying = _copy_size(command) if self.kind == "Copying" else None
        self._rest = ""

    def feed(self, text):
        """New output of the command."""
        *lines, self._rest = re.split(r"[\r\n]+", self._rest + text)
        done = "\n".join(lines)
        # Progress bars redraw with \r and may not have ended their line yet.
        numbers = [int(n) for n in self._PERCENT.findall(done) + self._PERCENT.findall(self._rest)]
        if self.kind in ("Downloading", "Uploading"):
            numbers = [int(n) for n in self._CURL.findall(done)] or numbers
        if numbers and self.kind not in ("Reading files", "Searching", "Checking this computer") and numbers[-1] <= 100:
            self.said = numbers[-1]
        self.total += sum(int(n or 1) for n in self._NIX_TOTAL.findall(done))
        for kind, name in self._NIX_STEP.findall(done):
            self.steps += 1
            self.doing = f"{'Downloading' if kind == 'copying path' else 'Building'} {name.removesuffix('.drv')}"
        if "activating the configuration" in done:
            self.doing, self.total = "Applying the new settings", 0

    def percent(self, pid):
        if self.total:
            return min(99, 100 * max(0, self.steps - 1) // self.total)
        if self.said is not None:
            return self.said
        if self.copying:
            return _share(sum(_bytes_read(p) for p in _family(pid)), self.copying)
        if self.kind in ("Unzipping", "Compressing", "Copying"):
            return _file_position(pid)
        return None

    def line(self, pid, seconds):
        percent = self.percent(pid)
        bar = ""
        if percent is not None:
            full = percent // 10
            bar = f" {'█' * full}{'░' * (10 - full)} {percent}%"
        return f"{self.doing}...{bar} {int(seconds) // 60}:{int(seconds) % 60:02}"


# ---- progress of programs that don't report any ------------------------
def _share(part, whole):
    return min(99, 100 * part // whole) if whole else None


def _family(pid):
    """A process and everything it started."""
    found, todo = [], [pid]
    while todo:
        p = todo.pop()
        found.append(p)
        try:
            todo += [int(c) for c in Path(f"/proc/{p}/task/{p}/children").read_text().split()]
        except (OSError, ValueError):
            pass
    return found


def _bytes_read(pid):
    try:
        return int(re.search(r"rchar: (\d+)", Path(f"/proc/{pid}/io").read_text()).group(1))
    except (OSError, AttributeError):
        return 0  # it just ended, or it belongs to root


def _file_position(pid):
    """How far a program has read into the largest file it has open."""
    best = (0, 0)
    for p in _family(pid):
        try:
            for fd in os.listdir(f"/proc/{p}/fd"):
                info = Path(f"/proc/{p}/fdinfo/{fd}").read_text()
                reading = int(re.search(r"flags:\s*(\d+)", info).group(1), 8) & 3 == os.O_RDONLY
                path = Path(f"/proc/{p}/fd/{fd}")
                if reading and path.is_file():
                    best = max(best, (path.stat().st_size, int(re.search(r"pos:\s*(\d+)", info).group(1))))
        except (OSError, AttributeError):
            continue
    size, position = best
    return _share(position, size) if size > 1 << 20 else None


def _copy_size(command, limit=20000):
    """The size of what a plain cp will copy, or None if that isn't clear."""
    if re.search(r"[;&|<>`$*?\[{\n]", command):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if len(words) < 3 or words[0] != "cp" or any(re.match(r"-t|--target", w) for w in words):
        return None
    total = seen = 0
    for word in [w for w in words[1:] if not w.startswith("-")][:-1]:
        source = Path(word).expanduser()
        source = source if source.is_absolute() else Path.home() / source
        for folder, _, files in os.walk(source) if source.is_dir() else [(source.parent, None, [source.name])]:
            seen += len(files)
            if seen > limit:  # counting would take too long
                return None
            for name in files:
                try:
                    total += os.lstat(os.path.join(folder, name)).st_size
                except OSError:
                    pass
    return total or None
