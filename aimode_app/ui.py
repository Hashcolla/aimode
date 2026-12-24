"""Shell front end. The rest of the app only talks to these methods, so a
graphical front end can replace this class later without touching the logic."""
import getpass
import os
import re
import shutil
import sys
import textwrap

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

    def title(self, text):
        print("\n" + self.paint(clean(text), "bold", "cyan"))

    def status(self, text):
        self.say(f"  {text}", "dim")

    def thinking(self, on):
        """A note that disappears again when the answer arrives."""
        if sys.stdout.isatty():
            print(self.paint("  Thinking...", "dim") if on else "\r\x1b[K", end="", flush=True)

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
        return self.read(f"{clean(question)} [y/N]: ").lower() in ("y", "yes")

    def confirm_word(self, question, word):
        return self.read(f"{clean(question)}\nType {self.paint(clean(word), 'bold')} to continue: ") == word
