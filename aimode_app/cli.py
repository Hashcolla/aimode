"""The aimode command."""
import argparse
import os
import platform
import re
import traceback

from . import installer, realdisk, reminders, setup, state, system
from .agent import Agent
from .provider import DEFAULT_MODEL, ProviderError
from .ui import Cancelled, ShellUI

NAME = "AI OS"

HELP = """Just say what you want, for example:
- what's in my computer?
- install node and docker
- open firefox
- wake me at 7
- take the rest of the space and install the os

A few words work without the AI:
  step by step   install with a simple form
  setup          connect to the internet or change the AI key
  model          pick a different AI model
  clear          start a new conversation
  log            show the commands I ran, and recent errors
  help           show this
  exit           leave"""


def welcome(ui, client, real, ours=None):
    ui.title(f"Welcome to {NAME}, a computer you control by asking.")
    ui.say("I can change settings, apps and files for you. I check with you before I download, delete, move or send files, and before "
           "other sensitive steps. The rest I just do, and I can make mistakes.")
    if client and not client.name:
        ui.say("This is the demo AI, so nothing you type leaves this computer.")
    elif client:
        ui.say(f"What you type, and what commands print, is sent to {client.name}. With a free key, Google may use it to "
               "improve its products and people there may read it, so keep private files out of it.")
    else:
        ui.warn("The AI is off. Type setup to turn it on" + (
            "." if ours and not ours.live else ", or step by step to install."))
    if ours and ours.live:
        ui.say("You're trying this from the USB, so changes disappear when you restart.")
    elif ours:
        pass
    elif real:
        ui.warn("Commands really run on this computer, most of them without asking. Installing is still simulated.")
    else:
        ui.say("Practice mode: commands that would change something are shown but not run. Start with --real to run them.")
    if ours and not ours.live:
        ui.say("\nType help for ideas.", "dim")
    else:
        ui.say("\nSay install whenever you want this on your disk. Type help for ideas.", "dim")


def show_log(ui):
    for line in state.debug_tail() or ["The log is empty."]:
        ui.say(line)
    ui.say("\nTo watch it live, run aimode --log in a second terminal.", "dim")


def manual_install(ui, agent):
    try:
        result = agent._tool_install_form()
    except (installer.PlanError, realdisk.InstallError) as e:
        ui.error(str(e))
        return
    if result.get("simulated"):
        ui.say(f"\nThe practice install worked. Nothing on your disk changed.\nThe settings it would use are in {result['files']}")
    elif not result["installed"]:
        ui.say("Okay, I didn't install anything.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="aimode", description="Control this computer by asking.")
    p.add_argument("prompt", nargs="*", help="do this one thing, then exit")
    p.add_argument("--demo", action="store_true", help="try it offline with a scripted AI and pretend Wi-Fi")
    p.add_argument("--real", action="store_true", help="really run commands (installing stays simulated)")
    p.add_argument("--practice", action="store_true", help="on AI OS: only show changes, with pretend disks")
    p.add_argument("--disks", choices=("windows", "full", "empty", "linux", "two"), default="windows",
                   help="which pretend disk the installer sees (default: windows)")
    p.add_argument("--model", help=f"use this Gemini API model (suggested: {DEFAULT_MODEL})")
    p.add_argument("--reset", action="store_true", help="forget the saved keyboard, model and AI key, then start fresh")
    p.add_argument("--log", action="store_true", help="watch errors and technical details live (Ctrl+C to leave)")
    p.add_argument("--ring", type=int, help=argparse.SUPPRESS)  # what an alarm's timer runs
    args = p.parse_args(argv)
    if args.ring is not None:
        return reminders.ring(args.ring)
    if args.log:
        state.debug("log opened")
        print(f"Watching {state.debug_path()} (Ctrl+C to leave)\n", flush=True)
        os.execvp("tail", ["tail", "-n", "30", "-F", str(state.debug_path())])
    if args.real and (args.demo or args.practice):
        p.error("--real can't be used together with --demo or --practice")
    ours = system.load()
    if not ours.ours or args.demo or args.practice:
        ours = None
    real = args.real or bool(ours)

    ui = ShellUI()
    state.debug(f"aimode started: {'demo' if args.demo else 'real' if real else 'practice'} mode, Python {platform.python_version()}")
    if args.reset:
        state.config_path().unlink(missing_ok=True)
    config = {} if args.demo else state.load()
    net = setup.DemoNetwork() if args.demo else setup.RealNetwork()
    try:
        client = setup.run(ui, net, config, args.model, args.demo)
    except (Cancelled, KeyboardInterrupt):
        ui.say("Setup stopped. Run aimode to try again.")
        return 130
    agent = Agent(client, ui, [] if ours else installer.fake_disks(args.disks), config, real=real, system=ours,
                  out_dir=state.output_path() if ours else "aimode-output")

    if args.prompt:
        if not client:
            ui.error("The AI isn't set up, so I can't do that.")
            return 1
        agent.ask(" ".join(args.prompt))
        return 0

    welcome(ui, client, real, ours)
    while True:
        try:
            text = ui.read("\n" + ui.paint("aimode> ", "bold", "green"))
        except Cancelled:
            break
        word = re.sub(r"[\s.!-]+", " ", text.lower()).strip()
        try:
            if not word:
                continue
            if word in ("exit", "quit", "bye"):
                break
            elif word in ("help", "?"):
                ui.say(HELP)
            elif word == "log":
                show_log(ui)
            elif word == "clear":
                agent.messages.clear()
                ui.ok("New conversation")
            elif word in ("step by step", "manual install") or (word == "install" and not agent.client):
                manual_install(ui, agent)
            elif word == "model" and agent.client and not args.demo:
                agent.client.model = setup.pick_model(ui, config, agent.client.models())
                agent.messages.clear()  # one model can't always read another's history
                ui.ok(f"Using {agent.client.model}, in a new conversation")
            elif word == "setup":
                config.pop("api_key", None)
                agent.client = setup.run(ui, net, config, args.model, args.demo)
            elif not agent.client:
                ui.warn("The AI is off. Type setup to turn it on, or step by step to install.")
            else:
                agent.ask(text)
        except ProviderError as e:
            ui.error(str(e))
        except (Cancelled, KeyboardInterrupt):
            ui.warn("Stopped.")
        except Exception as e:  # a bug in aimode: keep the session alive and keep the details
            state.debug("BUG\n" + traceback.format_exc())
            ui.error(f"Something went wrong inside aimode ({type(e).__name__}). Type log to see the details.")
    ui.say("Bye!")
    return 0
