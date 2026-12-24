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

MIN_ROOT_GB = 20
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


@dataclass
class Disk:
    name: str
    model: str
    size_gb: int
    partitions: list = field(default_factory=list)
    largest_free_gb: int = 0
    table: str = ""    # "gpt", "dos" (the old kind) or "" when unknown

    @property
    def systems(self):
        return sorted({p.note for p in self.partitions if p.type == "windows"
                       or p.type.startswith("root")})

    def describe(self):
        return {
            "name": self.name, "model": self.model, "size_gb": self.size_gb,
            "largest_free_space_gb": self.largest_free_gb,
            "existing_systems": self.systems,
            "partitions": [{k: v for k, v in vars(p).items() if k != "id"} for p in self.partitions],
        }


def _windows(size):
    return [Partition(1, 0.1, "esp", "Windows startup files"),
            Partition(2, 0.016, "other", "Microsoft reserved"),
            Partition(3, size, "windows", "Windows")]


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
    mode: str                     # "free_space" or "whole_disk"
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
    check(r.mode in ("free_space", "whole_disk"), "mode must be free_space or whole_disk.")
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

    @property
    def esp_id(self):
        """The existing startup partition that we share with the other system."""
        return next((p.id for p in self.disk.partitions if p.type == "esp"), "") or "EXISTING-ESP-ID"

    def rows(self):
        return [f"{name:<14} {size} GB" for _, _, size, name in self.new]


def make_plan(request, disks, release="26.11"):
    disk = next((d for d in disks if d.name == request.disk.removeprefix("/dev/")), None)
    if disk is None:
        raise PlanError(f"No disk called {request.disk}. Available: {', '.join(d.name for d in disks)}.")

    if request.mode == "whole_disk":
        space, keeps_esp = disk.size_gb - 1, False
    else:
        if disk.table == "dos":
            raise PlanError(f"{disk.name} uses the old MBR partition style, so the installer can only use it by erasing "
                            "the whole disk. Ask the user first.")
        space = disk.largest_free_gb
        keeps_esp = any(p.type == "esp" for p in disk.partitions)
        # systemd-repart pairs a new definition with an existing partition of the
        # same type. With another Linux on the disk it could pick up *its* root
        # or swap instead of making a new one, so stop here.
        clash = [p.note for p in disk.partitions if p.type in ("root", "swap", "xbootldr")]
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
        if left < 0 and request.mode == "free_space" and "Windows" in disk.systems:
            help_text = (" The user can make room inside Windows: open Disk Management, right-click the C: "
                         "drive, choose Shrink Volume, leave the new space unallocated, then start this USB again.")
        raise PlanError(f"{disk.name} has {space} GB available but this needs at least {need} GB.{help_text}")
    root = request.root_gb or space - request.boot_gb - request.swap_gb
    if root < MIN_ROOT_GB:
        raise PlanError(f"The system needs at least {MIN_ROOT_GB} GB.")

    new = [("xbootldr" if keeps_esp else "esp", "vfat", request.boot_gb, "Startup files")]
    if request.swap_gb:
        new.append(("swap", "swap", request.swap_gb, "Swap"))
    new.append(("root", "btrfs", root, "System"))
    return Plan(request, disk, new, keeps_esp, [str(uuid.uuid4()) for _ in new], release)


def summary(plan):
    r, d = plan.request, plan.disk
    lines = [f"Disk          {d.name} ({d.model}, {d.size_gb} GB)"]
    if r.mode == "whole_disk":
        lost = ", ".join(d.systems) or ("existing partitions" if d.partitions else "nothing, the disk is empty")
        lines.append(f"ERASED        {'everything: ' if d.partitions else ''}{lost}")
    else:
        lines.append(f"Kept          {', '.join(d.systems) or 'all existing partitions'}")
        lines.append("ERASED        nothing, only free space is used")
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
            "hyprland": ["  programs.hyprland.enable = true;"],
            "gnome": ["  services.displayManager.gdm.enable = true;",
                      "  services.desktopManager.gnome.enable = true;"],
            "kde": ["  services.displayManager.sddm.enable = true;",
                    "  services.displayManager.sddm.wayland.enable = true;",
                    "  services.desktopManager.plasma6.enable = true;"]}[r.desktop]
    if r.docker:
        out.append("  virtualisation.docker.enable = true;")
    if r.allow_unfree:
        out.append("  nixpkgs.config.allowUnfree = true;")
    packages = r.packages + (["kitty"] if r.desktop == "hyprland" and "kitty" not in r.packages else [])
    if packages:
        out.append(f"  environment.systemPackages = with pkgs; [ {' '.join(packages)} ];")
    out += ["", "  # The release this was first installed with. Don't change it when upgrading.",
            f'  system.stateVersion = "{plan.release}";', "}", ""]
    return "\n".join(out)


# ---- confirm and run --------------------------------------------------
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
    if r.mode == "whole_disk" and plan.disk.partitions:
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


def form(ui, disks, keyboard, release="26.11"):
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
        i, _ = ui.choose(f"{disk.name} already has: {', '.join(disk.systems) or 'some partitions'}. What should I do?", [
            ("Use only the free space", f"{disk.largest_free_gb} GB free. Nothing is deleted."
             if disk.largest_free_gb > MIN_ROOT_GB else "Not enough room yet. I'll explain how to make some."),
            ("Erase the whole disk", "Deletes everything on it, including other systems.")], allow_text=False)
        data["mode"] = ("free_space", "whole_disk")[i]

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
        make_plan(make_request({**data, "username": "user", "timezone": "UTC"}), disks)
    except PlanError as e:
        raise PlanError(str(e).replace("The user can", "You can")) from None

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
        ("None", "Text only. You can add one later by asking."), ("Hyprland", "Fast, keyboard-driven tiling windows."),
        ("GNOME", "Simple and polished."), ("KDE", "Familiar if you come from Windows.")], allow_text=False)
    data["desktop"] = label.lower()
    return make_plan(make_request(data), disks, release)


def local_timezone():
    """This computer's time zone, as a suggestion."""
    try:
        name = str(Path("/etc/localtime").resolve()).split("zoneinfo/", 1)[1]
        if name in zoneinfo.available_timezones():
            return name
    except (IndexError, OSError):
        pass
    return "UTC"
