"""Shell front end. The rest of the app only talks to these methods, so a
graphical front end can replace this class later without touching the logic."""
import getpass
import os
import re
import shutil
import sys
import textwrap
import threading
import time

_BIDI = "\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"
_CONTROL = re.compile(f"[\x00-\x08\x0b-\x1f\x7f-\x9f{_BIDI}]")


def clean(text):
    """Make text safe to show. Escape codes could otherwise hide part of a
    command from the person who is approving it."""
    return _CONTROL.sub(lambda m: "\\x%02x" % ord(m.group()), str(text).replace("\r\n", "\n"))


class Cancelled(Exception):
    """The user pressed Ctrl+C or Ctrl+D at a question."""


class ShellUI:
    COLORS = {"dim": "2", "bold": "1", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}

    def __init__(self):
        self.color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
        self._start_stream()
        self._waiting = None

    def paint(self, text, *styles):
        if not self.color:
            return text
        return "".join(f"\x1b[{self.COLORS[s]}m" for s in styles) + text + "\x1b[0m"

    # ---- output -------------------------------------------------------
    @staticmethod
    def width():
        return max(30, min(shutil.get_terminal_size().columns, 88))

    def _mark(self, symbol, color, text):
        body = textwrap.fill(clean(text), self.width() - 4, break_long_words=False, break_on_hyphens=False)
        print(self.paint(f"  {symbol} ", color) + body.replace("\n", "\n    "))

    def say(self, text="", style=None):
        width = self.width()
        for line in clean(text).split("\n"):
            indent = re.match(r"\s*(?:[-*•]\s|\d+[.)]\s)?", line).group()
            wrapped = textwrap.fill(line, width, subsequent_indent=" " * len(indent),
                                    break_long_words=False, break_on_hyphens=False)
            print(self.paint(wrapped, style) if style else wrapped)

    def _start_stream(self):
        self._tail = ""         # a word that may not be complete yet
        self._space = "\n"      # spaces and line breaks not printed yet
        self._column = 0
        self._indent = None     # for wrapped lines, known once a line's first real word arrives
        self._streaming = False

    def stream(self, text):
        """Show part of an answer right away, wrapped like say(). Whole words only, so that
        wrapping and escape codes are handled correctly even when a piece ends mid-word."""
        *words, self._tail = re.split(r"(?<=[ \t\n])", self._tail + text)
        # Fast models send whole sentences at once. Spread a big piece out so it can be read as it
        # appears, but never spend more than about half a second on one piece.
        pause = min(0.02, 0.5 / len(words)) if words and sys.stdout.isatty() else 0
        for word in words:
            self._stream_word(word)
            if pause:
                sys.stdout.flush()
                time.sleep(pause)
        sys.stdout.flush()

    def stream_end(self):
        self._stream_word(self._tail)
        if self._streaming:
            print(flush=True)
        self._start_stream()

    def _stream_word(self, text):
        text = clean(text)
        word = text.rstrip(" \t\n")
        if word:
            if not self._streaming:
                self._space, self._streaming = "\n", True  # one empty line above, however the answer starts
            before = self._space
            if "\n" in before:
                self._column, self._indent = 0, None
                sys.stdout.write("\n" * before.count("\n"))
                before = before.rpartition("\n")[2]
            if self._indent is None and not (self._column == 0 and re.fullmatch(r"[-*•]|\d+[.)]", word)):
                self._indent = self._column + len(before)
            if self._indent is not None and self._column > self._indent and self._column + len(before) + len(word) > self.width():
                sys.stdout.write("\n")
                before, self._column = " " * self._indent, 0
            sys.stdout.write(before + word)
            self._column += len(before) + len(word)
            self._space = ""
        self._space += text[len(word):].expandtabs(4)

    def title(self, text):
        print("\n" + self.paint(clean(text), "bold", "cyan"))

    def status(self, text):
        self.say(f"  {text}", "dim")

    def thinking(self, on):
        """A note that counts the seconds and disappears again when the answer arrives."""
        if not sys.stdout.isatty():
            return
        if self._waiting:
            stop, thread = self._waiting
            stop.set()
            thread.join()
            self._waiting = None
        if on:
            stop = threading.Event()
            thread = threading.Thread(target=self._count, args=(stop,), daemon=True)
            self._waiting = stop, thread
            thread.start()
        else:
            print("\r\x1b[K", end="", flush=True)

    def _count(self, stop):
        start = time.monotonic()
        while True:
            seconds = int(time.monotonic() - start)
            note = f" {seconds}s (Ctrl+C to stop)" if seconds >= 3 else ""
            print("\r\x1b[K" + self.paint(f"  Thinking...{note}", "dim"), end="", flush=True)
            if stop.wait(1):
                return

    def progress(self, text):
        """One line that replaces itself, for long steps. Empty text removes it."""
        if sys.stdout.isatty():
            line = textwrap.shorten(clean(text), self.width() - 4, placeholder="...") if text else ""
            print("\r\x1b[K" + (self.paint(f"  {line}", "dim") if line else ""), end="", flush=True)

    def ok(self, text):
        self._mark("✓", "green", text)

    def warn(self, text):
        self._mark("!", "yellow", text)

    def error(self, text):
        self._mark("✗", "red", text)

    # ---- input --------------------------------------------------------
    def read(self, prompt):
        try:
            return input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise Cancelled from None

    def text(self, question, default=None):
        hint = f" [{default}]" if default else ""
        return self.read(f"{clean(question)}{hint}: ") or (default or "")

    def secret(self, question):
        """Hidden input. Never sent to the AI and never logged."""
        try:
            return getpass.getpass(f"{clean(question)}: ")
        except (EOFError, KeyboardInterrupt):
            print()
            raise Cancelled from None

    def choose(self, question, options, allow_text=True, recommend=True):
        """options: [(label, detail)], recommended first.
        Returns (index, label), or (None, typed text)."""
        print()
        self.say(question, "bold")
        for i, (label, detail) in enumerate(options, 1):
            tag = self.paint(" (recommended)", "green") if i == 1 and recommend else ""
            print(f"  {self.paint(str(i), 'cyan')}. {clean(label)}{tag}")
            if detail:
                self.say(f"     {detail}", "dim")
        hint = "Number, or type what you want" if allow_text else "Number"
        while True:
            answer = self.read(f"{hint} [1]: ") or "1"
            if answer.isdecimal() and 1 <= int(answer) <= len(options):
                return int(answer) - 1, options[int(answer) - 1][0]
            for i, (label, _) in enumerate(options):
                if answer.lower() == label.lower():
                    return i, label
            if allow_text and not answer.isdecimal():
                return None, answer
            self.warn(f"Please enter a number from 1 to {len(options)}.")

    def confirm(self, question):
        """Only an explicit yes counts. Pressing Enter means no."""
        *lines, last = clean(question).split("\n")
        for line in lines:
            print(self.paint(line, "yellow"))
        return self.read(f"{last} [y/N]: ").lower() in ("y", "yes")

    def confirm_word(self, question, word):
        return self.read(f"{clean(question)}\nType {self.paint(clean(word), 'bold')} to continue: ") == word
