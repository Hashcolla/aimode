"""Settings, the API key, the activity log and the debug log."""
import json
import os
import time
from pathlib import Path

from .ui import clean


def _base(var, fallback):
    return Path(os.environ.get(var) or Path.home() / fallback) / "aimode"


def config_path():
    return _base("XDG_CONFIG_HOME", ".config") / "config.json"


def log_path():
    return _base("XDG_STATE_HOME", ".local/state") / "log.jsonl"


def debug_path():
    return _base("XDG_STATE_HOME", ".local/state") / "debug.log"


def output_path():
    return _base("XDG_STATE_HOME", ".local/state") / "installs"


MAX_DEBUG = 1_000_000
KEY_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def find_key(config):
    """(key, where it came from): the environment, then .env, then the saved one."""
    for name in KEY_NAMES:
        if value := os.environ.get(name, "").strip():
            return value, f"${name}"
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        lines = []
    for line in lines:
        name, _, value = line.strip().removeprefix("export ").partition("=")
        value = value.strip().strip("'\"")
        if name.strip() in KEY_NAMES and value:
            return value, "the .env file"
    return config.get("api_key", ""), "your saved settings"


def _open_private(path, flags):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return os.fdopen(os.open(path, flags | os.O_WRONLY | os.O_CREAT, 0o600), "w", encoding="utf-8")


def load():
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(config):
    path = config_path()
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with _open_private(tmp, os.O_EXCL) as f:
        json.dump(config, f, indent=2)
    tmp.replace(path)


def log(event, **details):
    """One line per decision, so you can see later what was asked and approved."""
    try:
        with _open_private(log_path(), os.O_APPEND) as f:
            f.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **details}) + "\n")
    except OSError:
        pass  # a full disk must not stop the user from working


def debug(text):
    """Technical details for finding problems. Never pass the API key or the conversation."""
    try:
        path = debug_path()
        if path.exists() and path.stat().st_size > MAX_DEBUG:
            path.replace(path.with_suffix(".old.log"))
        with _open_private(path, os.O_APPEND) as f:
            f.write(time.strftime("%m-%d %H:%M:%S  ") + clean(text).replace("\n", "\n    ") + "\n")
    except OSError:
        pass


def debug_tail(lines=20):
    try:
        return debug_path().read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except OSError:
        return []
