"""Finds this computer's real disks and runs a confirmed install plan on one.

Only used when aimode is part of the live system (see system.py). Everything here
is a fixed list of steps: the AI can fill in a request, but it can't change what runs.
"""
import contextlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from . import state
from .installer import GIB, MIB, Contents, Disk, Partition, PlanError, largest_gap, nix_config, repart_files

SECTOR = 512            # lsblk always reports START in these
_STORE = re.compile(r"/nix/store/[a-z0-9]{32}-")  # only noise in a progress line
MIN_DISK_GB = 8         # hides card readers and tiny USB sticks
MOUNT = "/mnt"
CHANNEL = "/nix/var/nix/profiles/per-user/root/channels/nixos"

_ESP = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
_XBOOTLDR = "bc13c2ff-59e6-4262-a352-b275fd6f7172"
_APFS = "7c3457ef-0000-11aa-aa11-00306543ecac"
_SWAP = "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f"
_ROOT = {"4f68bce3-e8cd-4db1-96e7-fbcaf984b709", "b921b045-1df0-41c3-af44-4c6f280d3fae"}
_WINDOWS_PARTS = {"e3c9e316-0b5c-4db8-817d-f92df00215ae": "Microsoft reserved",
                  "de94bba4-06d1-4d40-a16a-bfd50179d6ac": "Windows recovery"}
_LINUX_FORMATS = {"ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "bcachefs", "zfs_member", "crypto_LUKS",
                  "LVM2_member", "linux_raid_member"}


# ---- looking ----------------------------------------------------------
def list_disks():
    columns = "NAME,TYPE,SIZE,MODEL,RO,FSTYPE,LABEL,PARTTYPE,PARTUUID,PTTYPE,MOUNTPOINTS,START,PARTN"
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
        found = [_partition(p.get("partn") or i, p) for i, p in enumerate(parts, 1)]
        if not parts and (d["fstype"] or d.get("children")):  # a whole disk formatted without partitions
            found = [Partition(1, _gb(size), _kind(d), _note(d))]
        gaps = largest_gap(size, [(p.start, p.length) for p in found]) if d["pttype"] != "dos" and (parts or not found) else 0
        disks.append(Disk(d["name"], (d["model"] or "Disk").strip(), size // GIB, found, gaps, table=d["pttype"] or "", length=size))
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
    if fmt == "apfs" or kind == _APFS:
        return "macos"
    return "other"


def _note(p):
    names = {"esp": "Startup files", "xbootldr": "Linux startup files", "swap": "Swap", "root": "Another Linux",
             "macos": "macOS"}
    if _kind(p) == "windows":  # a second drive in Windows looks the same as Windows' own, so show its name
        return f'Windows drive "{p["label"]}"' if p["label"] else "Windows drive"
    return (names.get(_kind(p)) or _WINDOWS_PARTS.get((p["parttype"] or "").lower()) or p["label"] or p["fstype"]
            or "Unknown contents")


def _partition(number, p):
    return Partition(number, _gb(int(p["size"])), _kind(p), _note(p), p["partuuid"] or "",
                     p["fstype"] or "", int(p["start"]) * SECTOR, int(p["size"]))


# ---- looking inside a partition ---------------------------------------
_RESIZE = ("ntfsresize", "--no-progress-bar")


def _read(*argv, limit=1 << 20, errors=subprocess.DEVNULL):
    """Runs a command that only reads. Returns (exit code, the start of what it printed)."""
    argv = _as_root(argv)
    state.debug("look: " + " ".join(argv))
    try:
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors) as process:
            out = process.stdout.read(limit)
            process.stdout.close()  # a program that still has more to say stops here
            return process.wait(), out
    except OSError as e:
        return 127, str(e).encode()


def _as_root(argv):
    argv = [str(a) for a in argv]
    argv[0] = shutil.which(argv[0]) or argv[0]  # sudo may look for programs in fewer places than we do
    return ["sudo", *argv] if os.geteuid() else argv


def look(disk, partition):
    """What is inside a partition, and how small it can become. Changes nothing."""
    if partition.format != "ntfs":
        locked = ", and this one is locked with BitLocker" if partition.format == "BitLocker" else ""
        return Contents(why_not="only Windows (NTFS) partitions can be shrunk" + locked)
    device = f"/dev/{disk.device(partition.number)}"
    code, out = _read(*_RESIZE, "--info", device, errors=subprocess.STDOUT)
    text = out.decode(errors="replace")
    why_not = ""
    if code and "scheduled for check" in text:
        # Windows wants to check this partition first. ntfsresize also sets that mark itself, and then going on is safe. It was
        # ntfsresize if the files area is already smaller than the partition, because Windows always keeps the two the same.
        code, out = _read(*_RESIZE, "--info", "--force", device, errors=subprocess.STDOUT)
        text = out.decode(errors="replace")
        sizes = [int(n) for n in re.findall(r"^Current (?:volume|device) size\s*: (\d+) bytes", text, re.M)]
        if len(sizes) != 2 or sizes[1] - sizes[0] < MIB:
            why_not = ("Windows has marked it for a check. Start Windows, run \"chkdsk /f\" on that drive, shut down with Shift "
                       "held, and try again")
    smallest = re.search(r"You might resize at (\d+) bytes", text)
    names = _names(device)
    result = Contents(items=names or [], looked=names is not None, paused=_paused(disk),
                      has_windows="windows" in (n.lower() for n in names or []))
    if smallest:
        used = int(smallest[1])
        result.used_gb = _gb(used)
        result.smallest_gb = -(-(used + max(GIB, used // 10)) // GIB)  # and some room to keep working
    if result.paused:
        why_not = ("Windows is asleep instead of shut down, and changing its disks now would damage files. Start Windows, hold "
                   "Shift while you click Shut down, and try again")
    elif not why_not and (code or not smallest):
        errors = re.findall(r"^ERROR: (.+)", text, re.M)
        why_not = f"checking it failed ({errors[-1].rstrip('.') if errors else 'no details'})"
    if why_not:
        result.why_not, result.smallest_gb = why_not, 0
    return result


_HIDDEN = {"system volume information", "$recycle.bin"}  # Windows makes these on every drive


def _names(device):
    code, out = _read("ntfsls", "--force", device)
    if code:
        return None
    lines = [line.strip() for line in out.decode(errors="replace").splitlines()]
    return sorted((n for n in lines if n and n not in (".", "..") and n.lower() not in _HIDDEN), key=str.lower)


def _paused(disk):
    """Whether a Windows on this disk was put to sleep or "shut down" with Fast Startup, which is a kind of sleep."""
    return any(_read("ntfscat", "--force", f"/dev/{disk.device(p.number)}", "hiberfil.sys", limit=4)[1].lower() == b"hibr"
               for p in disk.partitions if p.format == "ntfs")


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
        name, argv = argv[0], _as_root(argv)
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
            if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:  # see _unstoppable
                process.terminate()
            process.wait()
            raise
        finally:
            if note:
                self.ui.progress("")
        if code:
            raise InstallError(f"{name} failed: " + " / ".join(list(last)[-5:]))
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
    if plan.partition:
        _rehearse(run, plan, device, files_dir)
        ui.ok("Tried the partition changes on a copy of the partition table")
        _make_room(run, plan, device)
        ui.ok(f"{'Shrank' if plan.keep else 'Deleted'} partition {plan.partition.number}")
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
        if not done and r.mode != "whole_disk":
            _remove_new_partitions(run, device, plan.ids)


def _change_table(run, plan, target, size):
    """Deletes the plan's partition from a partition table, or moves its end so that it is size bytes long."""
    number = plan.partition.number
    if not plan.keep:
        run("sfdisk", "--delete", target, number)
    else:
        run("sfdisk", "--partno", number, target, stdin=f",{size // _sector(plan.disk.name)}\n")


def _sector(name):
    try:
        return int(Path(f"/sys/block/{name}/queue/logical_block_size").read_text())
    except (OSError, ValueError):
        return SECTOR


def _rehearse(run, plan, device, folder):
    """Does all partition changes on an empty file with the same partition table, to find problems while nothing has changed."""
    copy, table, sector = folder / "rehearsal.img", folder / "partitions-before.txt", _sector(plan.disk.name)
    # The saved table is also kept, in case someone has to put the partitions back by hand.
    code, saved = _read("sfdisk", "--dump", device)
    if code:
        raise InstallError("Couldn't read the partition table, so nothing was changed.")
    table.write_bytes(saved)
    try:
        with open(copy, "wb") as f:
            f.truncate(plan.disk.length)
        run("sfdisk", "--sector-size", sector, copy, stdin=saved.decode())
        _change_table(lambda name, *a, **k: run(name, "--sector-size", sector, *a, **k), plan, copy, plan.keep)
        run("systemd-repart", f"--definitions={folder / 'repart.d'}", "--empty=refuse", "--pretty=no",
            f"--sector-size={sector}", "--dry-run=yes", copy)
    except InstallError as e:
        raise InstallError(f"The partition changes didn't work on a copy, so nothing was changed. {e}") from None
    finally:
        copy.unlink(missing_ok=True)


def _make_room(run, plan, device):
    """Deletes or shrinks the partition that the user chose. First the files area is made smaller, then the partition."""
    if not plan.keep:
        with _unstoppable():
            _change_table(run, plan, device, 0)
            run("udevadm", "settle")
        return
    part, resize = f"/dev/{plan.disk.device(plan.partition.number)}", (*_RESIZE, "--force")
    size = ("--size", plan.keep)
    run(*resize, "--no-action", *size, part, note="Checking")
    with _unstoppable():  # stopping halfway would damage files
        try:
            run(*resize, *size, part, stdin="y\n", note="Shrinking, please don't turn off the computer")
            _change_table(run, plan, device, plan.keep)
            run("udevadm", "settle")
            run(*resize, "--info", part)
        except InstallError as e:
            raise InstallError(f"Shrinking partition {plan.partition.number} didn't finish, and nothing was installed. Don't try "
                               f"again before checking that partition. {e}") from None


@contextlib.contextmanager
def _unstoppable():
    """Ctrl+C, Ctrl+Z and a lost SSH connection don't interrupt what runs in here, or the programs it starts."""
    signals = (signal.SIGINT, signal.SIGTSTP, signal.SIGHUP)
    before = [signal.signal(s, signal.SIG_IGN) for s in signals]
    try:
        yield
    finally:
        for s, handler in zip(signals, before):
            signal.signal(s, handler)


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
