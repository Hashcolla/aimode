"""Finds this computer's real disks and runs a confirmed install plan on one.

Only used when aimode is part of the live system (see system.py). Everything here
is a fixed list of steps: the AI can fill in a request, but it can't change what runs.
"""
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from . import state
from .installer import Disk, Partition, PlanError, nix_config, repart_files

GIB = 1024 ** 3
MIB = 1024 ** 2
SECTOR = 512            # lsblk always reports START in these
_STORE = re.compile(r"/nix/store/[a-z0-9]{32}-")  # only noise in a progress line
MIN_DISK_GB = 8         # hides card readers and tiny USB sticks
MOUNT = "/mnt"
CHANNEL = "/nix/var/nix/profiles/per-user/root/channels/nixos"

_ESP = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
_XBOOTLDR = "bc13c2ff-59e6-4262-a352-b275fd6f7172"
_SWAP = "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f"
_ROOT = {"4f68bce3-e8cd-4db1-96e7-fbcaf984b709", "b921b045-1df0-41c3-af44-4c6f280d3fae"}
_LINUX_FORMATS = {"ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "bcachefs", "zfs_member", "crypto_LUKS",
                  "LVM2_member", "linux_raid_member"}


# ---- looking ----------------------------------------------------------
def list_disks():
    columns = "NAME,TYPE,SIZE,MODEL,RO,FSTYPE,LABEL,PARTTYPE,PARTUUID,PTTYPE,MOUNTPOINTS,START"
    try:
        out = subprocess.run(["lsblk", "--json", "--bytes", "--output", columns],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        state.debug(f"lsblk failed: {e}")
        return []
    return parse_disks(json.loads(out))


def parse_disks(data):
    """Disks from lsblk's JSON, without the ones that are in use, such as the USB we started from."""
    disks = []
    for d in data["blockdevices"]:
        if d["type"] != "disk" or d["ro"] or d["name"].startswith(("zram", "ram")) or _in_use(d):
            continue
        size = int(d["size"] or 0)
        if size < MIN_DISK_GB * GIB:
            continue
        parts = [p for p in d.get("children", []) if p["type"] == "part"]
        found = [_partition(i, p) for i, p in enumerate(parts, 1)]
        if not parts and (d["fstype"] or d.get("children")):  # a whole disk formatted without partitions
            found = [Partition(1, _gb(size), _kind(d), _note(d))]
        gaps = _largest_gap(size, parts) if d["pttype"] != "dos" and (parts or not found) else 0
        disks.append(Disk(d["name"], (d["model"] or "Disk").strip(), size // GIB, found, gaps, table=d["pttype"] or ""))
    return disks


def _in_use(device):
    return any(device.get("mountpoints") or []) or any(_in_use(c) for c in device.get("children", []))


def _gb(size):
    return round(size / GIB, 3) if size < GIB else round(size / GIB, 1)


def _kind(p):
    kind, fmt = (p["parttype"] or "").lower(), p["fstype"] or ""
    if kind == _ESP:
        return "esp"
    if kind == _XBOOTLDR:
        return "xbootldr"
    if kind == _SWAP or fmt == "swap":
        return "swap"
    if kind in _ROOT or fmt in _LINUX_FORMATS:
        return "root"
    if fmt in ("ntfs", "BitLocker"):
        # Small NTFS partitions are Windows' recovery tools, not Windows itself.
        return "windows" if int(p["size"]) > 10 * GIB else "other"
    return "other"


def _note(p):
    names = {"esp": "Startup files", "xbootldr": "Linux startup files", "swap": "Swap", "root": "Another Linux",
             "windows": "Windows"}
    return names.get(_kind(p)) or p["label"] or p["fstype"] or "Unknown contents"


def _partition(number, p):
    return Partition(number, _gb(int(p["size"])), _kind(p), _note(p), p["partuuid"] or "")


def _largest_gap(size, parts):
    """Whole GB in the largest free stretch, less a little for alignment and the partition table."""
    edge, largest = MIB, 0
    for start, length in sorted((int(p["start"]) * SECTOR, int(p["size"])) for p in parts):
        largest = max(largest, start - edge)
        edge = max(edge, start + length)
    largest = max(largest, size - MIB - edge)
    return max(0, largest - 4 * MIB) // GIB


# ---- installing -------------------------------------------------------
class InstallError(Exception):
    """A step failed. The message is shown to the AI and the user."""


def hash_password(password):
    out = subprocess.run(["mkpasswd", "--method=yescrypt", "--stdin"], input=password, capture_output=True, text=True)
    if out.returncode or not out.stdout.startswith("$"):
        raise InstallError("Couldn't prepare the password, so nothing was changed.")
    return out.stdout.strip()


def _read_lines(stream, lines):
    with stream:
        for line in stream:
            lines.put(line)
    lines.put(None)


class Runner:
    """Runs the install steps as root, with everything they print going to the debug log."""
    def __init__(self, ui):
        self.ui = ui

    def __call__(self, *argv, stdin=None, note=None):
        argv = [str(a) for a in argv]
        if os.geteuid():
            argv = ["sudo", *argv]
        state.debug("install: " + " ".join(argv))
        last, start = deque(maxlen=15), time.monotonic()
        process = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        try:
            if stdin is not None:
                process.stdin.write(stdin)
                process.stdin.close()
            lines = queue.Queue()
            threading.Thread(target=_read_lines, args=(process.stdout, lines), daemon=True).start()
            while True:
                try:
                    line = lines.get(timeout=1)
                except queue.Empty:  # a quiet step: keep the clock moving so it doesn't look stuck
                    line = ""
                if line is None:
                    break
                if line := line.strip():
                    last.append(line)
                    state.debug(line)
                if note:
                    minutes, seconds = divmod(int(time.monotonic() - start), 60)
                    self.ui.progress(f"{note} {minutes}:{seconds:02}  {_STORE.sub('', last[-1]) if last else ''}")
            code = process.wait()
        except BaseException:
            process.terminate()
            process.wait()
            raise
        finally:
            if note:
                self.ui.progress("")
        if code:
            raise InstallError(f"{argv[1] if argv[0] == 'sudo' else argv[0]} failed: " + " / ".join(list(last)[-5:]))
        return "\n".join(last)

    def write(self, path, text, mode="0644"):
        self("install", "-D", "-m", mode, "/dev/stdin", path, stdin=text)


def check(plan, system):
    """Reasons an install can't work here, found before asking for the final yes."""
    if not system.live:
        raise PlanError("Installing only works from the live USB, and this system is already installed.")
    if not Path("/sys/firmware/efi").exists():
        raise PlanError("This computer started in the old BIOS mode, which the installer doesn't support. The user can "
                        "turn on UEFI in the computer's (or virtual machine's) firmware settings and start the USB again.")
    if os.path.ismount(MOUNT):
        raise PlanError(f"Something is already mounted at {MOUNT}, maybe from an earlier try. Restart the USB and try again.")


def install(plan, password_hash, ui, files_dir, system):
    """Carries out a plan that the user has agreed to."""
    r, run = plan.request, Runner(ui)
    current = next((d for d in list_disks() if d.name == plan.disk.name), None)
    if current != plan.disk:
        raise InstallError("The disk changed since the plan was made, so nothing was touched. Make a new plan.")
    device = f"/dev/{plan.disk.name}"
    ids = {kind: uuid for (kind, *_), uuid in zip(plan.new, plan.ids)}
    empty = "force" if r.mode == "whole_disk" else "refuse" if plan.disk.partitions else "allow"
    repart = ["systemd-repart", f"--definitions={files_dir / 'repart.d'}", f"--empty={empty}", "--pretty=no"]

    run(*repart, "--dry-run=yes", device)
    ui.ok("Checked the partition changes")

    mounted = done = False
    try:
        run(*repart, "--dry-run=no", device, note="Creating partitions")
        run("udevadm", "settle")
        ui.ok("Created and formatted partitions")

        def part(uuid):
            return f"/dev/disk/by-partuuid/{uuid}"
        mounted = True
        run("mount", "--mkdir", "-o", "compress=zstd", part(ids["root"]), MOUNT)
        # Startup files can hold secrets, so only root may read them.
        run("mount", "--mkdir", "-o", "umask=0077", part(ids["xbootldr" if plan.keeps_esp else "esp"]), f"{MOUNT}/boot")
        if plan.keeps_esp:
            run("mount", "--mkdir", "-o", "umask=0077", part(plan.esp_id), f"{MOUNT}/efi")
        if "swap" in ids:
            run("swapon", part(ids["swap"]))

        run("nixos-generate-config", "--root", MOUNT, "--no-filesystems")
        run.write(f"{MOUNT}/etc/nixos/configuration.nix", nix_config(plan))
        run("cp", "-rT", "--no-preserve=mode,ownership", system.source, f"{MOUNT}/etc/nixos/aimode")
        run.write(f"{MOUNT}/etc/aios/{r.username}.passwd", password_hash + "\n", "0600")
        ui.ok("Wrote the system settings")

        ui.say("Now downloading and copying the system. This usually takes a few minutes, or longer with a desktop.", "dim")
        # Build with the NixOS version on the USB, without looking up newer ones online.
        run("nixos-install", "--root", MOUNT, "--no-root-passwd", "-I", f"nixpkgs={CHANNEL}", note="Installing")
        ui.ok("Installed the system and its startup files")
        _bring_settings(run, r.username)
        ui.ok(f"Created user {r.username} and copied your Wi-Fi and AI settings")
        run("sync")
        done = True
    finally:
        if mounted:
            _unmount(run, ids.get("swap"))
        if not done and r.mode == "free_space":
            _remove_new_partitions(run, device, plan.ids)


def _remove_new_partitions(run, device, ids):
    """After a failed install next to another system: give the free space back, so that a second try can use it.
    Only partitions with the random IDs from this plan are removed."""
    try:
        out = subprocess.run(["lsblk", "--json", "--output", "PARTN,PARTUUID", device], capture_output=True, text=True).stdout
        numbers = [p["partn"] for p in _flat(json.loads(out)["blockdevices"]) if p["partuuid"] in ids]
        if numbers:
            run("sfdisk", "--delete", device, *numbers)
            run("udevadm", "settle")
    except (InstallError, OSError, ValueError, KeyError) as e:
        state.debug(f"couldn't remove the new partitions: {e}")


def _flat(devices):
    for d in devices:
        yield d
        yield from _flat(d.get("children", []))


def _bring_settings(run, username):
    """The new system starts with the internet and AI already set up, so nothing has to be typed twice."""
    networks = "/etc/NetworkManager/system-connections"
    run("mkdir", "-p", f"{MOUNT}{networks}")
    run("cp", "-aT", networks, f"{MOUNT}{networks}")
    entry = next(line.split(":") for line in Path(f"{MOUNT}/etc/passwd").read_text().splitlines()
                 if line.startswith(username + ":"))
    owner, home = f"{entry[2]}:{entry[3]}", f"{MOUNT}/home/{username}"
    run("install", "-d", "-m", "0700", "-o", entry[2], "-g", entry[3], home)
    if state.config_path().exists():
        run("mkdir", "-p", f"{home}/.config/aimode")
        run("install", "-m", "0600", state.config_path(), f"{home}/.config/aimode/config.json")
        run("chmod", "0700", f"{home}/.config", f"{home}/.config/aimode")
        run("chown", "-R", owner, f"{home}/.config")


def _unmount(run, swap):
    for argv in ([["swapoff", f"/dev/disk/by-partuuid/{swap}"]] if swap else []) + [["umount", "-R", MOUNT]]:
        try:
            run(*argv)
        except InstallError as e:
            state.debug(f"cleaning up: {e}")
