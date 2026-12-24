"""Talks to the AI. Gemini (which also hosts Gemma) is the first provider; Demo is a
small script that behaves like one, so everything can be tried without a key.

A provider needs one method: send(system, tools, messages, on_text) -> (blocks, reason).
It may call on_text(piece) with the answer's text as it arrives, and on_text(None) if that
answer broke off and a new one is coming. The blocks always hold the whole answer.
Blocks are {"type": "text", "text"} and {"type": "tool_use", "id", "name", "input"}.
Tool results come back as {"type": "tool_result", "tool_use_id", "content"}.
"""
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import state

HOST = "generativelanguage.googleapis.com"
DEFAULT_MODEL = "gemma-4-26b-a4b-it"

# Models in Google's list that can't hold a normal text conversation.
_NOT_CHAT = re.compile(r"tts|image|audio|embedding|live|robotics|computer-use|vision|transcri|translat|aqa")
# Schema words the API may not know. Our own code checks the values anyway.
# Longest silence to accept, in seconds, before giving up on an answer or on the model list.
ANSWER_TIMEOUT, LIST_TIMEOUT = 90, 20
_SKIP_SCHEMA = {"additionalProperties", "minItems", "maxItems"}


class ProviderError(Exception):
    def __init__(self, message, bad_key=False):
        super().__init__(message)
        self.bad_key = bad_key


class Gemini:
    name = "Google (Gemini API)"

    def __init__(self, key, model=None, url=None):
        self.key = key
        self.model = model or DEFAULT_MODEL
        self.url = url or f"https://{HOST}/v1beta"
        self.count = 0
        self.notice = lambda text: None  # called with news about delays

    # ---- models -------------------------------------------------------
    def models(self):
        """Names of the chat models this key can use, best guess at a useful order.
        Costs nothing, so it is also how a key is tested."""
        found, page = [], ""
        while True:
            query = {"pageSize": 1000, **({"pageToken": page} if page else {})}
            data = self._request(f"/models?{urllib.parse.urlencode(query)}")
            for m in data.get("models", []):
                name = m.get("name", "").removeprefix("models/")
                if ("generateContent" in m.get("supportedGenerationMethods", [])
                        and name.startswith(("gemini", "gemma")) and not _NOT_CHAT.search(name)):
                    found.append(name)
            page = data.get("nextPageToken")
            if not page:
                return sort_models(found)

    # ---- chat ---------------------------------------------------------
    def send(self, system, tools, messages, on_text=None):
        body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": self._contents(messages),
                "tools": [{"functionDeclarations": [
                    {"name": t["name"], "description": t["description"],
                     **({"parameters": _schema(t["input_schema"])} if t["input_schema"]["properties"] else {})}
                    for t in tools]}]}
        path = f"/models/{urllib.parse.quote(self.model, safe='')}:streamGenerateContent?alt=sse"
        shown, arrivals = False, []

        def show(text):
            nonlocal shown
            arrivals.append(time.monotonic())
            if on_text:
                shown = True
                on_text(text)

        def read(response):
            nonlocal shown
            if shown:  # an earlier try broke off after showing something
                shown = False
                on_text(None)
            arrivals.clear()
            start = time.monotonic()
            result = _read_stream(response, show)
            if arrivals:
                state.debug(f"text came in {len(arrivals)} piece(s): first {arrivals[0] - start:.2f}s, "
                            f"last {arrivals[-1] - start:.2f}s after the answer began")
            return result

        for _ in range(3):
            content, reason, blocked = self._request(path, body, read)
            blocks = self._blocks(content)
            state.debug(f"answer ended: reason={reason or 'none'} blocked={blocked} parts={[b['type'] for b in blocks]}")
            if blocked or reason in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
                return [], "refusal"
            if reason == "MAX_TOKENS":
                # A tool call could be cut in half, so never use it.
                raise ProviderError("The AI's answer was too long. Try asking for a smaller step.")
            if blocks and reason == "STOP":
                return [{"type": "gemini", "content": content}] + blocks, reason
            # An empty or unfinished answer, or a garbled tool call. Smaller models do this now and then, so ask again.
            self.notice("The AI's answer was incomplete. Asking again...")
        raise ProviderError(f"The AI gave an answer I couldn't use ({reason or 'empty'}). "
                            "Try again, or type model to pick a stronger one.")

    def _blocks(self, content):
        blocks = []
        for part in content.get("parts") or []:
            if part.get("thought"):
                continue
            if part.get("text"):
                blocks.append({"type": "text", "text": part["text"]})
            elif call := part.get("functionCall"):
                self.count += 1
                blocks.append({"type": "tool_use", "id": f"call_{self.count}", "name": call.get("name", ""),
                               "input": _whole_numbers(call.get("args") or {}), "google_id": call.get("id")})
        return blocks

    @staticmethod
    def _contents(messages):
        contents, calls = [], {}
        for m in messages:
            if m["role"] == "assistant":
                calls.update({b["id"]: b for b in m["content"] if b["type"] == "tool_use"})
                # Send the model's own message back exactly as it came. It can hold
                # signatures that Google requires unchanged.
                contents.append(next(b["content"] for b in m["content"] if b["type"] == "gemini"))
                continue
            parts = []
            for b in m["content"]:
                if b["type"] == "text":
                    parts.append({"text": b["text"]})
                else:
                    call = calls[b["tool_use_id"]]
                    try:
                        result = json.loads(b["content"])
                    except ValueError:
                        result = {"error": b["content"]}
                    parts.append({"functionResponse": {
                        "name": call["name"], "response": result,
                        **({"id": call["google_id"]} if call.get("google_id") else {})}})
            contents.append({"role": "user", "parts": parts})
        return contents

    # ---- http ---------------------------------------------------------
    def _request(self, path, body=None, read=json.load, attempts=4):
        # Checked here because http.client would otherwise fail with a confusing error.
        if not self.key.isascii() or not self.key.isprintable() or " " in self.key:
            raise ProviderError("That doesn't look like an API key.", bad_key=True)
        request = urllib.request.Request(self.url + path, json.dumps(body).encode() if body else None,
                                         {"x-goog-api-key": self.key, "content-type": "application/json"})
        what = f"{self.model} ({len(request.data)} bytes)" if body else "model list"
        timeout = ANSWER_TIMEOUT if body else LIST_TIMEOUT
        for attempt in range(attempts):
            last = attempt == attempts - 1
            start = time.monotonic()
            state.debug(f"request {attempt + 1}/{attempts}: {what}")
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    state.debug(f"Google started answering after {time.monotonic() - start:.1f}s")
                    result = read(response)
                state.debug(f"finished after {time.monotonic() - start:.1f}s")
                return result
            except urllib.error.HTTPError as e:
                message, delay = _explain(e)
                state.debug(f"ERROR {e.code} after {time.monotonic() - start:.1f}s: {message}"
                            + (f" (Google asks to wait {delay:g}s)" if delay else ""))
                if e.code == 401 or (e.code in (400, 403) and "api key" in message.lower()):
                    raise ProviderError(f"Google didn't accept the API key: {message}", bad_key=True) from None
                if e.code == 404 and body:
                    raise ProviderError(f"Google doesn't offer {self.model} to this key. Type model to pick another.") from None
                if e.code not in (429, 500, 502, 503, 504) or last or (delay or 0) > 60:
                    raise ProviderError(f"Google said: {message} (error {e.code})") from None
                wait = delay if delay is not None else 2 ** attempt
                self.notice(f"Google {'is limiting how often you can ask' if e.code == 429 else 'is busy'} "
                            f"(error {e.code}). Trying again in {wait:g}s...")
                time.sleep(wait)
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
                state.debug(f"ERROR after {time.monotonic() - start:.1f}s: {type(e).__name__}: {e}")
                if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
                    # Waiting this long again would look like a freeze.
                    raise ProviderError(f"Google sent nothing for {timeout} seconds, so I stopped waiting. "
                                        "Try again, or type model to pick another one.") from None
                if last:
                    raise ProviderError(f"Couldn't reach Google ({getattr(e, 'reason', e)}).") from None
                self.notice(f"Google's answer failed ({getattr(e, 'reason', e)}). Trying again...")
                time.sleep(2 ** attempt)


def _events(response):
    """The JSON messages in a server-sent event stream."""
    data = []
    for line in response:
        line = line.decode().rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:])
        elif not line and data:
            yield json.loads("\n".join(data))
            data = []
    if data:
        yield json.loads("\n".join(data))


def _read_stream(response, show):
    """Joins a streamed answer. Returns (content, finish reason, whether the request was blocked)."""
    parts, reason, blocked = [], "", False
    for event in _events(response):
        if "error" in event:
            raise ValueError(event["error"].get("message", "unknown error"))
        blocked = blocked or bool(event.get("promptFeedback", {}).get("blockReason"))
        candidate = (event.get("candidates") or [{}])[0]
        reason = candidate.get("finishReason") or reason
        for part in (candidate.get("content") or {}).get("parts") or []:
            if part.get("text") and not part.get("thought"):
                show(part["text"])
            # Join plain text only. A part with anything else, such as a signature, must stay as it came.
            if parts and _is_plain(part) and _is_plain(parts[-1]) and part.get("thought") == parts[-1].get("thought"):
                parts[-1] = {**parts[-1], "text": parts[-1]["text"] + part["text"]}
            elif part != {"text": ""}:
                parts.append(part)
    return {"role": "model", "parts": parts}, reason, blocked


def _is_plain(part):
    return "text" in part and part.keys() <= {"text", "thought"}


def _explain(error):
    """(message, seconds to wait or None) from an error reply."""
    try:
        info = json.load(error)["error"]
        delay = next((float(d["retryDelay"].rstrip("s")) for d in info.get("details", []) if "retryDelay" in d), None)
        return info["message"], delay
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return str(error.reason), None


def _schema(schema):
    if isinstance(schema, dict):
        # "properties" maps names we chose to schemas, so its keys are never schema words.
        return {k: {n: _schema(v) for n, v in value.items()} if k == "properties" else _schema(value)
                for k, value in schema.items() if k not in _SKIP_SCHEMA}
    return schema


def _whole_numbers(value):
    """Some replies write 8 as 8.0."""
    if isinstance(value, dict):
        return {k: _whole_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_whole_numbers(v) for v in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


def sort_models(names):
    """The default first, then other Gemma models, then Gemini from new to old."""
    def key(name):
        version = re.search(r"-(\d+(?:\.\d+)?)", name)
        return (name != DEFAULT_MODEL, "26b" not in name, not name.startswith("gemma"),
                -float(version[1]) if version else 99, name)
    return sorted(set(names), key=key)


# ----------------------------------------------------------------------
class Demo:
    """Understands a handful of sentences. Uses the same tools, permission
    checks and installer as the real AI."""
    name = None  # nothing is sent anywhere

    def __init__(self):
        self.script = None
        self.count = 0

    def send(self, system, tools, messages, on_text=None):
        last = messages[-1]["content"]
        try:
            if not any(b["type"] == "tool_result" for b in last):
                self.script = self._script(last[-1]["text"])
                step = next(self.script)
            else:
                result = next(b for b in last if b["type"] == "tool_result")
                step = self.script.send(json.loads(result["content"]))
        except StopIteration as done:
            return [{"type": "text", "text": done.value}], "end_turn"
        self.count += 1
        name, data = step
        return [{"type": "tool_use", "id": f"demo_{self.count}", "name": name, "input": data}], "tool_use"

    def _script(self, text):
        low = text.lower()
        # "install it / the os / on the free space" is about the OS; "install node" is not.
        about_os = re.search(r"\b(os|system|disk|space|ssd|partition|erase|yourself)\b", low)
        if re.search(r"\binstall\b", low) and (about_os or re.fullmatch(r"(please |plz )?install( it| this)?( now)?[.!]?", low)):
            return (yield from self._install(text))
        if re.search(r"\b(node|docker)\b", low):
            names = [n for n in ("node", "docker") if n in low]
            info = yield "get_system_info", {}
            if "nixos" in info["system"].lower():
                config = "/etc/nixos/configuration.nix"
                lines = {"node": "environment.systemPackages = [ pkgs.nodejs ];", "docker": "virtualisation.docker.enable = true;"}
                commands = [f"sudo cp {config} {config}.bak"]
                commands += [f"sudo sed -i '$i {lines[n]}' {config}" for n in names]
                commands += ["sudo nixos-rebuild dry-build", "sudo nixos-rebuild switch"]
            else:
                commands = [f"sudo apt-get install -y {'nodejs' if n == 'node' else 'docker.io'}" for n in names]
            commands += ["node --version" if n == "node" else "docker --version" for n in names]
            r = yield "run_commands", {"summary": f"Install {' and '.join(names)} and check that they work",
                                       "commands": commands}
            if r.get("declined"):
                return "Okay, I didn't change anything."
            return "This was a practice run, so nothing was installed. With --real, I would run those commands after your yes."
        if re.search(r"\b(delete|remove)\b", low):
            r = yield "run_commands", {"summary": "Delete the old-logs folder", "commands": ["ls /tmp", "rm -r /tmp/old-logs"]}
            return "Okay, I left it alone." if r.get("declined") else "This was a practice run, so nothing was deleted."
        if re.search(r"\b(system|computer|pc|specs?|memory|ram|disk)\b", low):
            i = yield "get_system_info", {}
            return (f"You're running {i['system']} with {i['cpu']} and {i['memory_gb']} GB of memory.\n"
                    f"The installer sees: {', '.join(d['name'] + ' (' + str(d['size_gb']) + ' GB)' for d in i['install_disks'])}.")
        return ("I'm the demo AI, so I only know a few things. Try:\n"
                "- what's in my computer?\n- install node and docker\n- delete the old logs\n"
                "- take the rest of the space and install the os")

    def _install(self, text):
        low = text.lower()
        info = yield "get_system_info", {}
        if len(low.split()) < 4:
            a = yield "ask_user", {"question": "How would you like to install?", "options": [
                {"label": "Describe it", "detail": "One sentence is enough. I'll ask about anything missing."},
                {"label": "Step by step", "detail": "A simple form with suggested answers."}]}
            if a.get("choice") == "Step by step":
                r = yield "install_form", {}
                return self._install_result(r)
            if "choice" in a:
                return ("Tell me what you want. You can mention:\n- where: free space, or erase the disk\n- your user name\n"
                        "- language and time zone\n- a desktop: Hyprland, GNOME, KDE or none\n- apps, like Docker or Node\n\n"
                        'Example: "Use the free space, user zen, Colombo time, with Hyprland and Docker, install the os"')
            text, low = a["typed"], a["typed"].lower()
        disk = max(info["install_disks"], key=lambda d: d["largest_free_space_gb"])
        request = {"disk": disk["name"], "keyboard": info["keyboard"], "timezone": info["timezone"],
                   "docker": "docker" in low, "packages": ["nodejs"] if "node" in low else []}
        if "colombo" in low:
            request["timezone"] = "Asia/Colombo"
        for d in ("hyprland", "gnome", "kde"):
            if d in low:
                request["desktop"] = d
        if re.search(r"\b(erase|wipe|whole|entire)\b", low) or not disk["partitions"]:
            request["mode"] = "whole_disk"
        elif re.search(r"\b(free|rest|alongside|keep)\b", low):
            request["mode"] = "free_space"
        else:
            a = yield "ask_user", {"question": f"This disk already has {', '.join(disk['existing_systems'])}. What should I do?",
                                   "options": [{"label": "Use only the free space", "detail": "Nothing is deleted."},
                                               {"label": "Erase the whole disk", "detail": "Deletes everything on it."}]}
            request["mode"] = "whole_disk" if "erase" in str(a).lower() else "free_space"
        space = disk["size_gb"] - 1 if request["mode"] == "whole_disk" else disk["largest_free_space_gb"]
        if space >= 29:
            question = "How should I divide the space?"
            while True:
                a = yield "ask_user", {"question": question, "options": [
                    {"label": "Decide for me", "detail": f"Startup files 1 GB, swap 8 GB, system {space - 9} GB."},
                    {"label": "Let me choose the sizes", "detail": "You type them."},
                    {"label": "Explain what these mean", "detail": ""}]}
                if a.get("choice") != "Explain what these mean":
                    break
                question = ("Startup files are what the computer reads first. Swap is overflow space for when memory is "
                            "full. System holds your apps and files.\nHow should I divide the space?")
            typed = a.get("typed", "")
            if a.get("choice") == "Let me choose the sizes":
                a = yield "ask_user", {"question": "Which sizes?", "options": [
                    {"label": "swap 8", "detail": "The rest goes to the system."},
                    {"label": "swap 16", "detail": "Better if you want to hibernate."}]}
                typed = a.get("typed") or a["choice"]
            if m := re.search(r"swap\D{0,5}(\d+)|(\d+)\s*(?:gb)?\s*swap", typed.lower()):
                request["swap_gb"] = int(m[1] or m[2])
        if m := re.search(r"\buser(?:name)?(?: is)? ([a-z_][a-z0-9_-]*)", low):
            request["username"] = m[1]
        else:
            a = yield "ask_user", {"question": "What user name do you want?", "options": [{"label": "user", "detail": "Or type your own, in lowercase."}]}
            request["username"] = a.get("typed") or a["choice"]
        return self._install_result((yield "install_os", request))

    @staticmethod
    def _install_result(r):
        if r.get("installed"):
            return ("The practice install worked. Nothing on your disk changed.\n"
                    f"You can look at the settings it would use here: {r['files']}")
        return r.get("error") or "Okay, I didn't install anything."
