"""Whether aimode is running as part of its own OS.

The NixOS module writes /etc/aimode/system.json. Without that file (a git clone on
any other Linux) aimode stays in practice mode and the installer uses pretend disks.
"""
import json
from dataclasses import dataclass
from pathlib import Path

FILE = Path("/etc/aimode/system.json")


@dataclass
class System:
    ours: bool = False    # aimode is part of this system, so changes are real
    live: bool = False    # started from the USB, nothing is installed yet
    source: str = ""      # aimode's own files, which the installer copies to the new system
    release: str = "26.11"


def load(path=FILE):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return System(True, bool(data["live"]), data["source"], data["release"])
    except (OSError, ValueError, KeyError, TypeError):
        return System()
