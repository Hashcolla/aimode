"""First start: keyboard, internet, AI key. Nothing typed here reaches the AI."""
import os
import shutil
import socket
import subprocess

from . import installer, provider, state


class RealNetwork:
    def online(self):
        try:
            host = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
            if host:
                return True  # behind a proxy; the key test will tell us more
            socket.create_connection((provider.HOST, 443), timeout=4).close()
            return True
        except OSError:
            return False

    def scan(self):
        """Wi-Fi names, strongest first. None if we can't control Wi-Fi here."""
        if not shutil.which("nmcli"):
            return None
        out = subprocess.run(["nmcli", "-t", "-f", "SSID", "device", "wifi", "list", "--rescan", "yes"],
                             capture_output=True, text=True)
        if out.returncode:
            return None
        names = [line.replace("\\:", ":").replace("\\\\", "\\") for line in out.stdout.splitlines()]
        return [n for n in dict.fromkeys(names) if n]

    def connect(self, name, ui):
        # nmcli asks for the password itself, so it never passes through us
        # and never shows up in the process list.
        return subprocess.run(["nmcli", "--ask", "device", "wifi", "connect", name]).returncode == 0


class DemoNetwork:
    """Pretend Wi-Fi, so the first-boot flow can be seen on any computer."""
    connected = False

    def online(self):
        return self.connected

    def scan(self):
        return ["Home WiFi", "Cafe Guest", "Phone hotspot"]

    def connect(self, name, ui):
        self.connected = bool(ui.secret(f"Password for {name} (demo: type anything)"))
        return self.connected


def keyboard(ui, config):
    index, label = ui.choose("Which keyboard layout do you use?", [
        ("us", "English (US)"), ("uk", "English (UK)"), ("de", "German"), ("fr", "French")], recommend=False)
    while not installer.KEYMAP.fullmatch(label):
        ui.warn("Use a short layout name, such as us, es or dvorak.")
        label = ui.text("Layout", "us")
    config["keyboard"] = label
    # Only a text console on the installer uses loadkeys. A desktop has its own setting.
    if os.environ.get("TERM") == "linux" and shutil.which("loadkeys"):
        root = [] if os.geteuid() == 0 else ["sudo", "-n"]
        if subprocess.run([*root, "loadkeys", label], capture_output=True).returncode:
            ui.warn(f"Couldn't load the layout '{label}', so the current one stays active.")


def network(ui, net):
    """True when online."""
    if net.online():
        ui.ok("Internet connected")
        return True
    while True:
        names = net.scan()
        if names is None:
            ui.warn("No internet, and I can't control Wi-Fi on this computer. Plug in a cable or connect, then retry.")
            names = []
        elif not names:
            ui.warn("No Wi-Fi networks found.")
        options = [(n, "") for n in names[:9]] + [("Try again", ""), ("Continue without internet", "The AI won't work.")]
        index, _ = ui.choose("Choose a Wi-Fi network" if names else "What now?", options,
                             allow_text=False, recommend=False)
        if index == len(options) - 1:
            return False
        if index < len(options) - 2:
            ui.status("Connecting...")
            if net.connect(options[index][0], ui) and net.online():
                ui.ok(f"Connected to {options[index][0]}")
                return True
            ui.warn("That didn't work. Check the password and try again.")
        elif net.online():
            ui.ok("Internet connected")
            return True


def ai_key(ui, config, model):
    """Returns a working client, or None if the user skips."""
    key, source = state.find_key(config)
    typed = False
    while True:
        if not key:
            ui.say("\nType your Gemini API key, or press Enter to skip the AI for now.")
            ui.say("Get one at https://aistudio.google.com/apikey. To paste it instead of typing, connect to this computer "
                   "over SSH, or put it in a .env file (see README).", "dim")
            ask = ui.text if ui.confirm("Show the key while you type?") else ui.secret
            key, source, typed = ask("API key").strip(), "what you typed", True
            if not key:
                return None
        client = provider.Gemini(key, model or config.get("model"))
        ui.status(f"Testing the key from {source}...")
        try:
            names = client.models()
        except provider.ProviderError as e:
            ui.error(str(e))
            if e.bad_key:
                key = ""
                continue
            index, _ = ui.choose("What now?", [("Try again", ""), ("Use a different key", ""),
                                               ("Continue without the AI", "")],
                                 allow_text=False, recommend=False)
            if index == 2:
                return None
            key = key if index == 0 else ""
            continue
        ui.ok("The key works")
        if typed:
            config["api_key"] = key
            state.save(config)
            ui.ok("Saved, so you won't need to type it again (aimode --reset forgets it)")
        if not model and config.get("model") not in names:
            client.model = pick_model(ui, config, names)
        ui.ok(f"Using {client.model}. Type model to change it.")
        return client


def pick_model(ui, config, names):
    """Lets the user pick from the models their key can use. Typing part of a name narrows the list."""
    if not names:
        ui.warn(f"Google listed no chat models, so I'll try {provider.DEFAULT_MODEL}.")
        return provider.DEFAULT_MODEL
    shown, start, size = names, 0, 12
    while True:
        page = shown[start:start + size]
        more = len(shown) - start - len(page)
        options = [(n, "") for n in page] + ([(f"Show {more} more", "")] if more else [])
        index, label = ui.choose("Which model? You can also type part of a name.", options,
                                 recommend=page[0] == provider.DEFAULT_MODEL)
        if index is None:
            part = label.lower().removeprefix("models/")
            matches = [part] if part in names else [n for n in names if part in n]
            if len(matches) == 1:
                label = matches[0]
                break
            if matches:
                shown, start = matches, 0
            else:
                ui.warn(f"No model matches '{label}'.")
        elif more and index == len(page):
            start += size
        else:
            break
    config["model"] = label
    state.save(config)
    return label


def run(ui, net, config, model, demo):
    """Returns the AI client, or None for manual mode."""
    if "keyboard" not in config:
        ui.title("First start")
        keyboard(ui, config)
    online = network(ui, net)
    if demo:
        ui.ok("Demo AI ready (scripted, no key needed)")
        return provider.Demo()
    state.save(config)
    return ai_key(ui, config, model) if online else None
