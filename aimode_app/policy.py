"""Decides how much permission a command needs.

This runs in our code, after the AI has proposed something and before anything
happens. The AI cannot change the answer. Rules:
  - ordinary commands run without asking: reading, copying, editing files,
    changing settings, and NixOS changes, which can be undone
  - sensitive commands each need their own yes: deleting, moving, downloading,
    sending, private keys, and so on
  - commands that would write to a disk are refused; only the installer may do that

Pattern matching on shell commands is a speed bump, not a sandbox. It catches
what an AI would normally write, not a command made to get around it.
"""
import os
import re
import shlex
from enum import IntEnum


class Level(IntEnum):
    SAFE = 0      # known to only read. Runs without a shell, and also in practice mode
    CHANGE = 1    # may change something. Runs without asking
    DANGER = 2    # its own yes, every time
    BLOCKED = 3   # never


# Read-only commands, and which arguments keep them read-only.
# None = any arguments. A set = only these arguments.
_READ_ONLY = {
    "pwd": None, "uname": None, "uptime": None, "whoami": None, "id": None,
    "nproc": None, "lscpu": None, "lsblk": None, "lsusb": None, "free": None,
    "df": None, "ls": None, "which": None, "arch": None, "groups": None,
    "date": set(), "hostnamectl": {"status"}, "timedatectl": {"status"},
    "localectl": {"status"}, "lspci": {"-k", "-nn", "-v"},
    "node": {"-v", "--version"}, "npm": {"-v", "--version"},
    "python3": {"-V", "--version"}, "docker": {"-v", "--version"},
    "git": {"--version"}, "nvim": {"--version"}, "claude": {"--version"},
    "ip": {"a", "addr", "-br", "link", "route"},
}
# Files that `cat` may also show in practice mode.
_READABLE = {"/etc/os-release", "/etc/hostname", "/etc/timezone", "/proc/cpuinfo",
             "/proc/meminfo", "/proc/version", "/proc/loadavg", "/proc/uptime"}

_SHELL_SYNTAX = re.compile(r"[;&|<>`$(){}\[\]*?!\n\\]")

_BLOCKED = [
    (r"\b(mkfs(\.\w+)?|mkntfs|mke2fs|mkdosfs|mkswap|wipefs|blkdiscard|fdisk|sfdisk|cfdisk|gdisk|sgdisk|parted|"
     r"ntfsresize|ntfsclone|ntfsfix|resize2fs|resizepart|growpart|cryptsetup|(pv|vg|lv)(create|remove|resize|reduce|extend)|systemd-repart|disko(-install)?|nixos-install)\b",
     "changes disks, which only the installer may do"),
    (r"\bdd\b[^\n]*\bof=\s*['\"]?/dev/(?!null\b)", "writes directly to a device"),
    (r"(>|\btee\b[^\n|;]*)\s*['\"]?/dev/(sd|nvme|vd|hd|mmcblk|mapper|disk)", "writes directly to a disk"),
    (r"\.config/aimode|aimode_app|\.local/state/aimode", "touches aimode's own key, rules or log"),
    (r"/proc/[^/\s]+/environ", "reads another program's secrets"),
    (r":\(\)\s*\{", "fork bomb"),
]
# Where a program's name can stand in a shell line. "rm" counts in "sudo rm x" and "a && rm x", but not in
# "docker run --rm" or in the text of a sed edit that adds "wget" to a list of packages.
_START = (r"(?:^|[;&|(`{\n!]|(?<![\w-])(?:sudo|doas|xargs|env|exec|nohup|time|then|do|else|if|while|until|command|nice|ionice|setsid|"
          r"timeout|watch|-exec|-execdir|-ok)(?:\s+(?:-\S+(?:\s+\w+)?|\d+\w?))*\s|(?<!\S)\w+=\S*\s)\s*['\"\\]?(?:[\w.~/-]*/)?")
# Lines like these hand text to another program that may run it, so there a name counts anywhere.
_INDIRECT = re.compile(r"\b(eval|python3?|perl|node|ruby|awk|su)\b|\b(ba|z|da|fi)?sh\s+-\w*c\b|\bsh\b\s*(<<|$)")
_NIX_TEXT = re.compile(r"^(?=[^\n]*\.nix\b)(?![^\n]*(?:\b(?:ba|z|da|fi)?sh\b|python|perl|node))"
                       r"([^\n]*\b(?:cat|tee)\b[^\n]*<<-?\s*['\"]?(\w+)['\"]?[^\n]*)\n.*?\n\s*\2\b", re.S | re.M)


def _run(names, then=""):
    """Matches running one of these programs, followed by a pattern."""
    return lambda command: re.search(
        ("(?<![\\w.-])" if _INDIRECT.search(command) else _START) + rf"(?:{names})(?![\w.=-]){then}", command, re.S)


_DANGER = [
    # Delete
    (_run("rm|rmdir|shred|unlink|truncate|trash|dropdb"), "deletes data"),
    (r"\bfind\b.*-delete|\brsync\b.*--(delete|remove-source)|\bgio\s+trash\b|\bcrontab\s+-r", "deletes data"),
    (r"\b(docker|podman)\b.*\b(rmi|prune|down\b.*\s-v)\b|(?i:\b(drop\s+(table|database)|delete\s+from)\b)", "deletes data"),
    (r"\bnix-collect-garbage\b|\bnix(-store|\s+store)\b.*\b(gc|delete)\b|delete-generations|\bwipe-history\b",
     "deletes old versions, so you can't go back to them"),
    (_run("git", r"[^;&|\n]*\s(clean|reset\s+--hard|checkout\s+(--|\.)|restore|stash\s+(drop|clear)|branch\s+-D)"), "discards work"),
    # Move
    (_run("mv|rename"), "moves or renames files"),
    # Run what came from the internet, or what can't be read
    (r"\b(curl|wget)\b.*(\||<\(|\$\().*\b(sh|bash|zsh|python3?|perl|node)\b", "runs code straight from the internet"),
    (r"\b(sh|bash|zsh)\b.*(<\(|\$\(|`).*\b(curl|wget)\b", "runs code straight from the internet"),
    (r"\bnix(-\w+)?\b.*\b(github|gitlab|sourcehut|git\+\w+|https?):", "runs or installs code from the internet"),
    (r"(\bbase64\s+(-\w*d|--decode)|\bxxd\s+-\w*r).*\|.*\b(sh|bash|zsh|python3?|perl|node)\b", "runs hidden code"),
    # Send
    (_run("scp|rsync|sftp|ssh|nc|ncat|socat|telnet|sendmail|mail|rclone|aws|gsutil|gcloud|gh"),
     "connects to or sends data to another computer"),
    (_run("git", r"[^;&|\n]*\spush\b"), "sends code out"),
    (r"\bcurl\b.*(\s-[A-Za-z]*[dFT]|--data|--form|--upload-file|-X\s*(POST|PUT|PATCH|DELETE))", "sends data out"),
    (r"\bwget\b.*--(post|body|method)", "sends data out"),
    (r"\bhttp\.server\b", "shares files on the network"),
    # Download. Apps from NixOS' own collection aren't here: they are signed, and installing them can be undone.
    (_run("curl|wget|aria2c|yt-dlp|npx|uvx"), "downloads from the internet"),
    (r"/dev/(tcp|udp)/", "connects to another computer"),
    (_run("git", r"[^;&|\n]*\s(clone|pull|fetch|submodule)\b"), "downloads from the internet"),
    (_run("npm|pnpm|yarn|pip3?|pipx|uv|cargo|gem|go|flatpak|snap|apt|apt-get|dnf|pacman|zypper",
          r"[^;&|\n]*\s(i|ci|install|add|get|update|upgrade|sync|-S\w*)\b"), "downloads and installs from the internet"),
    (_run("docker|podman", r"[^;&|\n]*\s(pull|run|build|up)\b"), "may download from the internet"),
    # The same things from inside a small program
    (r"\b(rmtree|removedirs|unlinkSync|rmSync|os\.(remove|unlink|rename|replace)|shutil\.move)\b|\bunlink\b", "deletes or moves files"),
    (r"\b(urllib|urlopen|requests\.\w+|http\.client|socket\.\w+|fetch\s*\()", "uses the internet"),
    # Other sensitive things
    (_run("shutdown|poweroff|halt|reboot|systemctl\\s+(?:poweroff|reboot|halt|suspend|hibernate)"), "restarts or turns off the computer"),
    (_run("userdel|useradd|usermod|gpasswd|groupdel|passwd|chpasswd|visudo"), "changes who can log in"),
    (r"\b(chmod|chown)\b.*\s(-[A-Za-z]*R|--recursive)", "changes permissions on many files"),
    (r"(?<!\w)\.(ssh|gnupg|aws|kube|env|netrc|git-credentials|password-store)\b|/etc/(shadow|sudoers|aios)|\.pem\b|"
     r"id_(rsa|ed25519)|system-connections|_history\b|keyrings?/|logins\.json|Login Data|\bCookies\b|cookies\.sqlite",
     "touches private keys, passwords or history"),
    (r"/etc/nixos/aimode(?![\w.]|/nix/module\.nix)", "touches aimode's own files"),
]
# These forms of the disk tools only show something. Each must be the whole command, up to the next one in the line.
_DISK = r"(?:\s+['\"]?/dev/[\w/-]+['\"]?)"
_ONLY_LOOKS = re.compile(
    r"(?<![\w./-])(?:"
    rf"parted(?:\s+(?:-s|-m|--script|--machine))*{_DISK}(?:\s+unit\s+\w+)?\s+print(?:\s+free)?"
    r"|parted(?:\s+(?:-s|-m|--script|--machine))*\s+(?:-l|--list)"
    rf"|s?fdisk\s+(?:-l|--list|-d|--dump|-J|--json|-F|--list-free){_DISK}*"
    rf"|sgdisk\s+(?:-p|--print|-i\s*\d+){_DISK}"
    rf"|ntfsresize(?:\s+(?:-i|--info|-f|--force|-P|--no-progress-bar))*\s+(?:-i|--info)(?:\s+(?:-f|--force|-P|--no-progress-bar))*{_DISK}"
    r")(?=\s*(?:$|[;&|\n)]|\d?>))")
_BLOCKED = [(re.compile(p), why) for p, why in _BLOCKED]
_DANGER = [(p if callable(p) else re.compile(p, re.S).search, why) for p, why in _DANGER]


def _wipes_everything(command):
    """rm -r on the root, a home folder or a top-level system folder."""
    try:
        words = shlex.split(command.replace(";", " ; ").replace("&", " & ").replace("|", " | "))
    except ValueError:
        words = command.split()
    home = os.path.expanduser("~")
    for i, word in enumerate(words):
        if os.path.basename(word) != "rm":
            continue
        for target in words[i + 1:]:
            if target in (";", "&", "|"):
                break
            if target.startswith("-"):
                continue
            path = re.sub(r"^(~|\$HOME|\$\{HOME\})(?=/|$)", lambda _: home, target)
            path = re.sub(r"/[.*]*$", "", path) or "/"
            path = os.path.normpath(path)
            if path in ("/", home) or os.path.dirname(path) == "/":
                return True
    return False


def safe_argv(command):
    """The argument list if this is a known read-only command, else None.
    Safe commands are run without a shell, so nothing in them is expanded."""
    if _SHELL_SYNTAX.search(command):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words:
        return None
    name, args = words[0], words[1:]
    if name == "cat":
        return words if args and all(a in _READABLE for a in args) else None
    if name not in _READ_ONLY:
        return None
    allowed = _READ_ONLY[name]
    if allowed is not None and not set(args) <= allowed:
        return None
    return [name] + [os.path.expanduser(a) for a in args]


def without_settings_text(command):
    """The command without the text that it writes into a .nix file, which isn't a list of commands."""
    return _NIX_TEXT.sub(r"\1", command)


def classify(command):
    """Returns (Level, reason)."""
    if _wipes_everything(command):
        return Level.BLOCKED, "would delete a whole home or system folder"
    if safe_argv(command):
        return Level.SAFE, "only reads"
    looking = _ONLY_LOOKS.sub("true", command)
    for pattern, why in _BLOCKED:
        if pattern.search(looking):
            return Level.BLOCKED, why
    command = without_settings_text(command)
    for found, why in _DANGER:
        if found(command):
            return Level.DANGER, why
    return Level.CHANGE, "may change something"
