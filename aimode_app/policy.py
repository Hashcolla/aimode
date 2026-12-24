"""Decides how much permission a command needs.

This runs in our code, after the AI has proposed something and before anything
happens. The AI cannot change the answer. Rules:
  - only commands on a short read-only list run without asking
  - anything we don't recognise needs a yes
  - risky commands each need their own yes
  - commands that would write to a disk are refused; only the installer may do that

Pattern matching on shell commands is a speed bump, not a sandbox. Someone who
approves a misleading command can still be hurt by it.
"""
import os
import re
import shlex
from enum import IntEnum


class Level(IntEnum):
    SAFE = 0      # just do it
    CHANGE = 1    # one yes for the whole plan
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
# Files that `cat` may show without asking. Everything else might be private,
# and whatever a command prints is sent to the AI provider.
_READABLE = {"/etc/os-release", "/etc/hostname", "/etc/timezone", "/proc/cpuinfo",
             "/proc/meminfo", "/proc/version", "/proc/loadavg", "/proc/uptime"}

_SHELL_SYNTAX = re.compile(r"[;&|<>`$(){}\[\]*?!\n\\]")

_BLOCKED = [
    (r"\b(mkfs(\.\w+)?|mkswap|wipefs|blkdiscard|fdisk|sfdisk|cfdisk|gdisk|sgdisk|parted|"
     r"cryptsetup|pvcreate|vgcreate|lvcreate|systemd-repart|disko(-install)?|nixos-install)\b",
     "changes disks, which only the installer may do"),
    (r"\bdd\b[^\n]*\bof=\s*['\"]?/dev/(?!null\b)", "writes directly to a device"),
    (r"(>|\btee\b[^\n|;]*)\s*['\"]?/dev/(sd|nvme|vd|hd|mmcblk|mapper|disk)", "writes directly to a disk"),
    (r"\.config/aimode|aimode_app|\.local/state/aimode", "touches aimode's own key, rules or log"),
    (r"/proc/[^/\s]+/environ", "reads another program's secrets"),
    (r":\(\)\s*\{", "fork bomb"),
]
_DANGER = [
    (r"\b(rm|rmdir|shred|unlink|truncate)\b", "deletes data"),
    (r"\bfind\b.*(-delete|-exec)", "can delete or change many files"),
    (r"\bgit\s+(clean|push|reset\s+--hard)\b", "discards work or sends code out"),
    (r"\b(scp|rsync|sftp|ssh|nc|ncat|sendmail|mail)\b", "connects to or sends data to another computer"),
    (r"\bcurl\b.*(\s-[A-Za-z]*[dFT]|--data|--form|--upload-file|-X\s*(POST|PUT|PATCH|DELETE))", "sends data out"),
    (r"\bwget\b.*--(post|body|method)", "sends data out"),
    (r"\b(curl|wget)\b.*(\||<\(|\$\().*\b(sh|bash|zsh|python3?|perl|node)\b", "runs code straight from the internet"),
    (r"\b(sh|bash|zsh)\b.*(<\(|\$\(|`).*\b(curl|wget)\b", "runs code straight from the internet"),
    (r"\b(shutdown|poweroff|halt|reboot)\b|\bsystemctl\s+(poweroff|reboot|halt|mask|disable)\b", "stops the computer or a service"),
    (r"\b(userdel|groupdel|(?<!/etc/)passwd|chpasswd|visudo)\b", "changes who can log in"),
    (r"\b(chmod|chown)\b.*\s(-[A-Za-z]*R|--recursive)", "changes permissions on many files"),
    (r"\.ssh\b|\.gnupg\b|\.aws\b|/etc/(shadow|sudoers)|\.env\b|\.pem\b|id_(rsa|ed25519)|system-connections|_history\b",
     "touches private keys or passwords"),
]
_BLOCKED = [(re.compile(p), why) for p, why in _BLOCKED]
_DANGER = [(re.compile(p, re.S), why) for p, why in _DANGER]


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


def classify(command):
    """Returns (Level, reason)."""
    if _wipes_everything(command):
        return Level.BLOCKED, "would delete a whole home or system folder"
    if safe_argv(command):
        return Level.SAFE, "only reads"
    for pattern, why in _BLOCKED:
        if pattern.search(command):
            return Level.BLOCKED, why
    for pattern, why in _DANGER:
        if pattern.search(command):
            return Level.DANGER, why
    return Level.CHANGE, "may change something"
