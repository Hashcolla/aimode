"""Turns an install request into a fixed plan and config files.

Both the prompt install and the step-by-step form end here. The AI fills in a
request; this code checks it, works out the partitions and asks for the final
yes. The AI never writes the disk commands itself.

On the live USB, realdisk.py finds the disks and runs the steps. Everywhere else
the disks are made up and the install is a simulation.
"""
import re
import time
import uuid
import zoneinfo
from dataclasses import dataclass, field
from pathlib import Path

GIB = 1024 ** 3
MIB = 1024 ** 2
MIN_ROOT_GB = 20
MODES = ("free_space", "shrink", "replace", "whole_disk")
DESKTOPS = ("none", "hyprland", "gnome", "kde")
KEYMAP = re.compile(r"[a-z][a-z0-9_-]{0,30}")


class PlanError(Exception):
    """The request can't be done as asked. The message is shown to the AI/user."""


@dataclass
class Partition:
    number: int
    size_gb: float
    type: str          # systemd-repart type name, or "windows" / "other"
    note: str
    id: str = ""       # its unique ID on a real disk
    format: str = ""   # such as "ntfs"
    start: int = 0     # in bytes, on a real disk
    length: int = 0    # in bytes, on a real disk


@dataclass
class Contents:
    """What is inside a partition, found by looking into it without changing it."""
    used_gb: float = 0
    smallest_gb: int = 0         # how small it can safely become, or 0 if it can't be shrunk
    why_not: str = ""            # why it can't be shrunk
    items: list = field(default_factory=list)   # names of the files and folders at the top
    looked: bool = False         # whether items is known
    has_windows: bool = False
    paused: bool = False         # Windows was put to sleep, not shut down, and still expects its disks unchanged


@dataclass
class Disk:
    name: str
    model: str
    size_gb: int
    partitions: list = field(default_factory=list)
    largest_free_gb: int = 0
    table: str = ""    # "gpt", "dos" (the old kind) or "" when unknown
    length: int = 0    # in bytes, on a real disk

    @property
    def systems(self):
        return sorted({"Windows" if p.type == "windows" else p.note for p in self.partitions
                       if p.type in ("windows", "macos") or p.type.startswith("root")})

    def device(self, number):
        """The name of a partition, such as sda1 or nvme0n1p1."""
        return f"{self.name}{'p' if self.name[-1].isdigit() else ''}{number}"

    def partition(self, number):
        found = next((p for p in self.partitions if p.number == number), None)
        if found is None:
            raise PlanError(f"{self.name} has no partition {number}. It has: "
                            + (", ".join(f"{p.number} ({p.note}, {p.size_gb} GB)" for p in self.partitions) or "none") + ".")
        return found

    def room_without(self, partition, keep=0):
        """The largest free space in GB if the partition is deleted, or cut down to keep bytes."""
        if not self.length:  # a made-up disk, without exact positions
            return max(self.largest_free_gb, int(partition.size_gb - keep / GIB))
        return largest_gap(self.length, [(p.start, keep if p is partition else p.length) for p in self.partitions
                                         if p is not partition or keep])

    def describe(self):
        return {
            "name": self.name, "model": self.model, "size_gb": self.size_gb,
            "largest_free_space_gb": self.largest_free_gb,
            "existing_systems": self.systems,
            "partitions": [{k: v for k, v in vars(p).items() if k not in ("id", "start", "length")} for p in self.partitions],
        }


def largest_gap(size, spans):
    """Whole GB in the largest free stretch between (start, length) spans, less a little for alignment and the
    partition table."""
    edge, largest = MIB, 0
    for start, length in sorted(spans):
        largest = max(largest, start - edge)
        edge = max(edge, start + length)
    largest = max(largest, size - MIB - edge)
    return max(0, largest - 4 * MIB) // GIB


def _windows(size):
    return [Partition(1, 0.1, "esp", "Windows startup files"),
            Partition(2, 0.016, "other", "Microsoft reserved"),
            Partition(3, size, "windows", "Windows", format="ntfs")]


def fake_disks(scenario):
    return {
        "windows": [Disk("nvme0n1", "Example SSD", 512, _windows(331), 180)],
        "full": [Disk("nvme0n1", "Example SSD", 512, _windows(511), 0)],
        "empty": [Disk("nvme0n1", "Example SSD", 512, [], 511)],
        "linux": [Disk("nvme0n1", "Example SSD", 512, [
            Partition(1, 1, "esp", "Startup files"),
            Partition(2, 300, "root", "Another Linux")], 210)],
        "two": [Disk("nvme0n1", "Example SSD", 512, _windows(511), 0),
                Disk("sda", "Example HDD", 1000, [], 999)],
    }[scenario]


# ---- the request ------------------------------------------------------
@dataclass
class Request:
    disk: str
    mode: str                     # one of MODES
    username: str
    timezone: str
    locale: str = "en_US.UTF-8"
    keyboard: str = "us"
    hostname: str = "aios"
    desktop: str = "none"
    packages: list = field(default_factory=list)
    docker: bool = False
    allow_unfree: bool = False
    boot_gb: int = 1
    swap_gb: int = -1             # -1 = decide from the space there is
    root_gb: int = 0              # 0 = everything that is left
    partition: int = 0            # shrink or replace: the number of the partition to take space from
    take_gb: int = 0              # shrink: how much to take. 0 = decide from what is unused


REQUIRED = ("disk", "mode", "username", "timezone")


def make_request(data):
    known = Request.__dataclass_fields__
    unknown = set(data) - set(known)
    if unknown:
        raise PlanError(f"Unknown fields: {', '.join(sorted(unknown))}.")
    missing = [k for k in REQUIRED if not data.get(k)]
    if missing:
        raise PlanError(f"Still needed: {', '.join(missing)}. Ask the user, or suggest a default.")
    for key, value in data.items():
        want = known[key].type
        if not isinstance(value, want) or (want is int and isinstance(value, bool)):
            raise PlanError(f"{key} must be of type {want.__name__}.")
    r = Request(**data)

    # Every value below ends up inside a config file, so check it strictly.
    def check(ok, message):
        if not ok:
            raise PlanError(message)
    check(r.mode in MODES, f"mode must be one of: {', '.join(MODES)}.")
    check((r.partition > 0) == (r.mode in ("shrink", "replace")),
          "Give the partition number for shrink and replace, and leave it out for the other modes.")
    check(r.take_gb >= 0 and (r.mode == "shrink" or not r.take_gb), "take_gb is only for shrink, and can't be negative.")
    check(re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", r.username) and r.username not in ("root", "nobody"),
          "The user name must be lowercase letters, numbers, - or _, start with a letter, and not be root.")
    check(re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?", r.hostname),
          "The computer name can only use letters, numbers and dashes.")
    check(r.timezone in zoneinfo.available_timezones(),
          f"Unknown time zone '{r.timezone}'. Use a name like Asia/Colombo.")
    check(re.fullmatch(r"[a-z]{2,3}_[A-Z]{2}\.UTF-8", r.locale), "The language must look like en_US.UTF-8.")
    check(KEYMAP.fullmatch(r.keyboard), "The keyboard layout must be a name like us or de.")
    check(r.desktop in DESKTOPS, f"desktop must be one of: {', '.join(DESKTOPS)}.")
    check(all(isinstance(p, str) and re.fullmatch(r"[A-Za-z_][\w-]*(\.[A-Za-z_][\w-]*)*", p, re.A)
              for p in r.packages), "Package names can only use letters, numbers, dashes, _ and dots.")
    check(r.boot_gb in range(1, 5), "Startup files need 1 to 4 GB.")
    check("swap_gb" not in data or 0 <= r.swap_gb <= 128, "Swap must be between 0 and 128 GB.")
    check(r.root_gb >= 0, "The system size can't be negative.")
    r.packages = list(dict.fromkeys(r.packages))
    return r


# ---- the plan ---------------------------------------------------------
@dataclass
class Plan:
    request: Request
    disk: Disk
    new: list                     # [(repart type, format, size_gb, plain name)]
    keeps_esp: bool
    ids: list                     # a new unique ID for each new partition
    release: str = "26.11"        # the NixOS release being installed
    partition: Partition = None   # shrink or replace: the one that gives its space
    inside: Contents = None       # and what is in it
    keep: int = 0                 # shrink: its new size in bytes

    @property
    def esp_id(self):
        """The existing startup partition that we share with the other system."""
        return next((p.id for p in self.disk.partitions if p.type == "esp"), "") or "EXISTING-ESP-ID"

    def rows(self):
        return [f"{name:<14} {size} GB" for _, _, size, name in self.new]


def fake_look(disk, partition):
    """What a made-up partition holds."""
    if partition.format != "ntfs":
        return Contents(why_not="only Windows (NTFS) partitions can be shrunk")
    used = round(partition.size_gb / 4)
    return Contents(used, used + 10, items=["Program Files", "Users", "Windows"], looked=True, has_windows=True)


def make_plan(request, disks, release="26.11", look=fake_look):
    """look(disk, partition) tells what is inside a partition."""
    disk = find_disk(request.disk, disks)
    partition = inside = None
    keep = 0
    if request.mode == "whole_disk":
        space, keeps_esp = disk.size_gb - 1, False
    else:
        if disk.table == "dos":
            raise PlanError(f"{disk.name} uses the old MBR partition style, so the installer can only use it by erasing "
                            "the whole disk. Ask the user first.")
        space = disk.largest_free_gb
        if request.partition:
            partition = disk.partition(request.partition)
            if partition.type == "esp":
                raise PlanError(f"Partition {partition.number} holds the files that start this computer, so it has to stay.")
            inside = look(disk, partition)
        if request.mode == "shrink":
            keep = _keep(request, disk, partition, inside)
        if partition:
            space = disk.room_without(partition, keep)
        others = [p for p in disk.partitions if p is not partition or keep]
        keeps_esp = any(p.type == "esp" for p in others)
        # systemd-repart pairs a new definition with an existing partition of the
        # same type. With another Linux on the disk it could pick up *its* root
        # or swap instead of making a new one, so stop here.
        clash = [p.note for p in others if p.type in ("root", "swap", "xbootldr")]
        if clash:
            raise PlanError(f"This disk already has another Linux system ({', '.join(clash)}). Installing next "
                            "to it isn't supported yet, because its partitions could be mistaken for ours.")

    left = space - request.boot_gb - (request.root_gb or MIN_ROOT_GB)  # what swap could use
    if request.swap_gb < 0:
        roomy = left >= 8 and (request.root_gb or left >= 8 + MIN_ROOT_GB)
        request.swap_gb = 8 if roomy else max(0, min(4, left))
    need = space - left + request.swap_gb
    if space < need:
        help_text = f" It fits with {left} GB of swap." if left >= 0 else ""
        if left < 0 and request.mode == "free_space":
            help_text = _ways_to_make_room(disk, need)
        raise PlanError(f"{disk.name} has {space} GB available but this needs at least {need} GB.{help_text}")
    root = request.root_gb or space - request.boot_gb - request.swap_gb
    if root < MIN_ROOT_GB:
        raise PlanError(f"The system needs at least {MIN_ROOT_GB} GB.")

    new = [("xbootldr" if keeps_esp else "esp", "vfat", request.boot_gb, "Startup files")]
    if request.swap_gb:
        new.append(("swap", "swap", request.swap_gb, "Swap"))
    new.append(("root", "btrfs", root, "System"))
    return Plan(request, disk, new, keeps_esp, [str(uuid.uuid4()) for _ in new], release,
                partition, inside, keep)


def find_disk(name, disks):
    disk = next((d for d in disks if d.name == name.removeprefix("/dev/")), None)
    if disk is None:
        raise PlanError(f"No disk called {name}. Available: {', '.join(d.name for d in disks) or 'none'}. A disk that is "
                        "in use isn't listed, so unmount its partitions first.")
    return disk


def _keep(request, disk, partition, inside):
    """How many bytes a partition keeps when it is shrunk."""
    where = f"Partition {partition.number}"
    if inside.why_not:
        raise PlanError(f"{where} can't be shrunk: {inside.why_not}.")
    spare = int(partition.size_gb) - inside.smallest_gb
    need = request.boot_gb + (request.root_gb or MIN_ROOT_GB) + max(0, request.swap_gb)
    if spare < need:
        raise PlanError(f"{where} can only give {max(0, spare)} GB, because {inside.used_gb} GB of its {partition.size_gb} GB is "
                        f"in use and it needs some room itself. This needs at least {need} GB. Another partition may have more.")
    take = request.take_gb or max(need, _suggested_take(spare))
    if take > spare:
        raise PlanError(f"{where} can give at most {spare} GB, so {take} GB is too much.")
    # A little more than asked for, because partitions start and end on whole MB.
    return ((partition.length or int(partition.size_gb * GIB)) - take * GIB - 8 * MIB) // MIB * MIB


def _suggested_take(spare):
    """Half of the unused space, but at least enough for a system with room to grow, if there is that much."""
    return max(spare // 2, min(spare, 40))


def _ways_to_make_room(disk, need):
    ways = [f"{p.number} ({p.note}, {p.size_gb} GB)" for p in disk.partitions if p.type != "esp" and p.size_gb >= need]
    if not ways:
        return ""
    return (f" Space can come from one of these partitions: {', '.join(ways)}. Use mode shrink to take the unused part of a "
            "Windows one and keep its files, or mode replace to delete one with everything in it. Let the user choose.")


def summary(plan):
    r, d = plan.request, plan.disk
    lines = [f"Disk          {d.name} ({d.model}, {d.size_gb} GB)"]
    if r.mode == "whole_disk":
        lost = ", ".join(d.systems) or ("existing partitions" if d.partitions else "nothing, the disk is empty")
        lines.append(f"ERASED        {'everything: ' if d.partitions else ''}{lost}")
    elif r.mode == "free_space":
        lines.append(f"Kept          {', '.join(d.systems) or 'all existing partitions'}")
        lines.append("ERASED        nothing, only free space is used")
    else:
        lines += ["", "Partitions that are there now"]
        for p in d.partitions:
            fate = "kept"
            if p is plan.partition:
                fate = f"SHRUNK to {plan.keep / GIB:.1f} GB, its files are kept" if plan.keep else "DELETED with everything in it"
            lines.append(f"  {p.number:<3} {p.size_gb:>6} GB  {p.note:<28} {fate}")
    lines += ["", "New partitions"] + [f"  {row}" for row in plan.rows()]
    lines += ["", f"User          {r.username}", f"Computer      {r.hostname}", f"Time zone     {r.timezone}",
              f"Language      {r.locale}", f"Keyboard      {r.keyboard}", f"Desktop       {r.desktop}",
              f"Software      {', '.join(r.packages + ['docker'] * r.docker) or 'nothing extra'}"]
    return "\n".join(lines)


# ---- the files --------------------------------------------------------
def repart_files(plan):
    """Partition definitions for systemd-repart, which adds partitions to free
    space and doesn't delete, move or shrink existing ones in normal use."""
    files = {}
    for i, (kind, fmt, size, _) in enumerate(plan.new, 1):
        files[f"repart.d/{i}0-{kind}.conf"] = (
            f"[Partition]\nType={kind}\nLabel=aios-{kind}\nUUID={plan.ids[i - 1]}\nFormat={fmt}\n"
            f"SizeMinBytes={size}G\nSizeMaxBytes={size}G\n")
    return files


def nix_config(plan):
    r = plan.request
    ids = {kind: partition for (kind, *_), partition in zip(plan.new, plan.ids)}
    mount = '  fileSystems."{}" = {{ device = "/dev/disk/by-partuuid/{}"; fsType = "{}"; options = [ "{}" ]; }};'
    out = ["# Written by aimode. Rebuild with: sudo nixos-rebuild switch",
           "{ config, pkgs, ... }:", "{",
           "  imports = [ ./hardware-configuration.nix ./aimode/nix/module.nix ];", "",
           "  programs.aimode.enable = true;", "",
           "  boot.loader.systemd-boot.enable = true;",
           "  boot.loader.efi.canTouchEfiVariables = true;"]
    if plan.keeps_esp:
        out += ["  # Windows' small startup partition stays as it is. Our files go in /boot.",
                '  boot.loader.efi.efiSysMountPoint = "/efi";',
                '  boot.loader.systemd-boot.xbootldrMountPoint = "/boot";',
                mount.format("/efi", plan.esp_id, "vfat", "umask=0077")]
    out += [mount.format("/boot", ids[plan.new[0][0]], "vfat", "umask=0077"),
            mount.format("/", ids["root"], "btrfs", "compress=zstd")]
    if r.swap_gb:
        out.append(f'  swapDevices = [ {{ device = "/dev/disk/by-partuuid/{ids["swap"]}"; }} ];')
    out += ["", f'  networking.hostName = "{r.hostname}";', "  networking.networkmanager.enable = true;",
            f'  time.timeZone = "{r.timezone}";', f'  i18n.defaultLocale = "{r.locale}";',
            f'  console.keyMap = "{r.keyboard}";', ""]
    groups = '"wheel" "networkmanager"' + (' "docker"' if r.docker else "")
    out += [f"  users.users.{r.username} = {{", "    isNormalUser = true;",
            f"    extraGroups = [ {groups} ];",
            f'    hashedPasswordFile = "/etc/aios/{r.username}.passwd";', "  };", ""]
    out += {"none": [],
            "hyprland": ["  programs.aimode.desktop.enable = true;  # The AI OS desktop, built on Hyprland"],
            "gnome": ["  services.displayManager.gdm.enable = true;",
                      "  services.desktopManager.gnome.enable = true;"],
            "kde": ["  services.displayManager.sddm.enable = true;",
                    "  services.displayManager.sddm.wayland.enable = true;",
                    "  services.desktopManager.plasma6.enable = true;"]}[r.desktop]
    if r.docker:
        out.append("  virtualisation.docker.enable = true;")
    if r.allow_unfree:
        out.append("  nixpkgs.config.allowUnfree = true;")
    if r.packages:
        out.append(f"  environment.systemPackages = with pkgs; [ {' '.join(r.packages)} ];")
    out += ["", "  # The release this was first installed with. Don't change it when upgrading.",
            f'  system.stateVersion = "{plan.release}";', "}", ""]
    return "\n".join(out)


# ---- confirm and run --------------------------------------------------
def _confirm_partition(plan, ui):
    """Deleting or shrinking a partition is always the user's own decision, made here."""
    p, inside, name = plan.partition, plan.inside, plan.disk.device(plan.partition.number)
    if plan.keep:
        ui.warn(f"{name} ({p.note}) becomes smaller. Its files should stay, but a power cut or a bad disk while this runs can "
                "damage them. Copy anything important to another disk first, and keep a laptop plugged in.")
        return ui.confirm(f"Shrink {name} and install with this plan?")
    if inside.has_windows:
        ui.warn(f"{name} holds Windows itself. Windows won't start any more.")
    if inside.paused:
        ui.warn("Windows was put to sleep instead of shut down. If you start it again it may damage the new system. To be safe, "
                "start Windows, hold Shift while you click Shut down, and then come back.")
    if not inside.looked:
        ui.warn(f"I can't look inside {name}, so I don't know what is in it.")
    elif inside.items:
        more = len(inside.items) - 12
        ui.warn(f"{name} has {inside.used_gb} GB in use. It holds: {', '.join(inside.items[:12])}{f' and {more} more' if more > 0 else ''}")
    else:
        ui.say(f"{name} has no files of yours that I can see.", "dim")
    ui.warn(f"Everything in {name} will be deleted. This can not be undone.")
    return ui.confirm_word("", name)


def confirm_and_install(plan, ui, out_dir, pause=0.4, system=None):
    """Returns (installed, folder or None). The user must agree here, in code.
    Without a system the install is a simulation."""
    from . import realdisk
    if system:
        realdisk.check(plan, system)
    r = plan.request
    ui.title("Final check")
    ui.say(summary(plan))
    print()
    if plan.partition:
        agreed = _confirm_partition(plan, ui)
    elif r.mode == "whole_disk" and plan.disk.partitions:
        ui.warn(f"Everything on {plan.disk.name} {'will' if system else 'would'} be erased. This {'can' if system else 'could'} not be undone.")
        agreed = ui.confirm_word("", plan.disk.name)
    else:
        agreed = ui.confirm("Install with this plan?")
    if not agreed:
        return False, None

    if system:
        ui.say("Choose a password for the new system. The AI doesn't see it.", "dim")
    else:
        ui.say("Choose a password. This is a simulation, so don't use a real one. It isn't saved.", "dim")
    while True:
        first = ui.secret(f"Password for {r.username}")
        if first and first == ui.secret("Same password again"):
            break
        ui.warn("They were empty or didn't match. Try again.")

    folder = Path(out_dir) / time.strftime("install-%Y%m%d-%H%M%S")
    files = {**repart_files(plan), "configuration.nix": nix_config(plan)}
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if system:
        hashed = realdisk.hash_password(first)
        ui.title("Installing")
        realdisk.install(plan, hashed, ui, folder.resolve(), system)
        return True, folder
    ui.title("Installing (simulated, no disk is touched)")
    for step in ("Previewed the partition changes", "Created and formatted partitions", "Copied the system",
                 "Set up startup files", f"Created user {r.username}", "Checked that the system can start"):
        time.sleep(pause)
        ui.ok(step)
    return True, folder


def form(ui, disks, keyboard, release="26.11", look=fake_look):
    """The manual, step-by-step install. Works without the AI."""
    ui.title("Step-by-step install")
    ui.say("Press Enter to accept a suggestion. Ctrl+C cancels.", "dim")
    index = 0
    if len(disks) > 1:
        index, _ = ui.choose("Which disk?", [(d.name, f"{d.model}, {d.size_gb} GB, {d.largest_free_gb} GB free")
                                             for d in disks], allow_text=False)
    disk = disks[index]
    data = {"disk": disk.name, "mode": "whole_disk", "keyboard": keyboard}
    if disk.partitions:
        ways = [("free_space", "Use only the free space", f"{disk.largest_free_gb} GB free. Nothing is deleted."),
                ("shrink", "Shrink a Windows partition", "Takes unused space from it and keeps its files."),
                ("replace", "Delete one partition and use its space", "Everything in that partition is lost. The others stay."),
                ("whole_disk", "Erase the whole disk", "Deletes everything on it, including other systems.")]
        if disk.table == "dos":
            ways = ways[3:]
        elif disk.largest_free_gb <= MIN_ROOT_GB:
            ways = ways[1:]
        if not any(p.format == "ntfs" and p.size_gb > MIN_ROOT_GB for p in disk.partitions):
            ways = [w for w in ways if w[0] != "shrink"]
        i, _ = ui.choose(f"{disk.name} already has: {', '.join(disk.systems) or 'some partitions'}. What should I do?",
                         [w[1:] for w in ways], allow_text=False, recommend=ways[0][0] in ("free_space", "shrink"))
        data["mode"] = ways[i][0]
        if data["mode"] in ("shrink", "replace"):
            able = [p for p in disk.partitions if p.size_gb > MIN_ROOT_GB and p.type != "esp"
                    and (data["mode"] == "replace" or p.format == "ntfs")]
            if not able:
                raise PlanError(f"No partition on {disk.name} is large enough. This needs at least {MIN_ROOT_GB + 1} GB.")
            i, _ = ui.choose("Which partition?", [(f"Partition {p.number}: {p.note}", f"{p.size_gb} GB") for p in able],
                             allow_text=False, recommend=False)
            data["partition"] = able[i].number
            if data["mode"] == "shrink":
                ui.status(f"Looking at partition {able[i].number}. This can take a minute")
                spare = int(able[i].size_gb) - look(disk, able[i]).smallest_gb
                if spare > MIN_ROOT_GB:
                    while not (answer := ui.text(f"How many GB should I take? At most {spare}",
                                                 str(_suggested_take(spare)))).isdecimal():
                        ui.warn("Please enter a whole number.")
                    data["take_gb"] = int(answer)

    i, _ = ui.choose("How should the space be divided?", [
        ("Decide for me", "Startup files 1 GB, up to 8 GB of swap, the rest for the system."),
        ("Let me choose the sizes", "")], allow_text=False)
    if i == 1:
        ui.say("Startup files: what the computer reads first. Swap: overflow space for when memory is full. "
               "System: your apps and files.", "dim")
        for key, label, default in (("boot_gb", "Startup files in GB", "1"), ("swap_gb", "Swap in GB", "8"),
                                    ("root_gb", "System in GB (0 = all the rest)", "0")):
            while not (answer := ui.text(label, default)).isdecimal():
                ui.warn("Please enter a whole number.")
            data[key] = int(answer)
    try:  # find out now, not after five more questions
        make_plan(make_request({**data, "username": "user", "timezone": "UTC"}), disks, look=look)
    except PlanError as e:
        raise PlanError(str(e).split(" Use mode")[0]) from None

    def ask(key, label, default):
        while True:
            value = ui.text(label, default)
            try:
                make_request({**data, "username": "user", "timezone": "UTC", key: value})
            except PlanError as e:
                ui.warn(str(e))
                continue
            data[key] = value
            return
    ask("username", "Your user name", "user")
    ask("hostname", "Name for this computer", "aios")
    ask("timezone", "Time zone", local_timezone())
    ask("locale", "Language", "en_US.UTF-8")
    _, label = ui.choose("Which desktop?", [
        ("None", "Text only. You can add one later by asking."), ("Hyprland", "The AI OS desktop: a dock, an app launcher and aimode open at the start."),
        ("GNOME", "Simple and polished."), ("KDE", "Familiar if you come from Windows.")], allow_text=False)
    data["desktop"] = label.lower()
    return make_plan(make_request(data), disks, release, look)


def local_timezone():
    """This computer's time zone, as a suggestion."""
    try:
        name = str(Path("/etc/localtime").resolve()).split("zoneinfo/", 1)[1]
        if name in zoneinfo.available_timezones():
            return name
    except (IndexError, OSError):
        pass
    return "UTC"
