# aimode

Control a Linux computer by asking. This is step 1: the shell version, with a simulated installer.

You need Linux (or WSL2) and Python 3.9 or newer. There is nothing to install.

## Run it

    cd aimode
    ./aimode --demo     # offline, scripted AI, pretend Wi-Fi, no API key
    ./aimode            # real AI, practice mode (changes are shown, not run)
    ./aimode --real     # commands you approve really run

Get the newest version later with `git pull`.

Try `--real` in a virtual machine first. Installing the OS is simulated in every mode.

## API key

The AI runs on the Gemini API. Get a key at https://aistudio.google.com/apikey. aimode looks for it in this order:

1. The `GEMINI_API_KEY` environment variable
2. A file called `.env` in this folder, containing `GEMINI_API_KEY=your-key`
3. The key you typed at the first start, which is saved so you only type it once

`.env` is ignored by git. Never commit your key.

### NixOS

Python and git aren't there by default. Add this to `/etc/nixos/configuration.nix`, then run `sudo nixos-rebuild switch`:

    environment.systemPackages = with pkgs; [ python3 git gh ];
    services.openssh.enable = true;

`services.openssh` lets you work from your own computer's terminal, where paste works.

### Getting the key into a VM without a clipboard

If the VM runs an SSH server, send the file from your own computer:

    scp .env USER@VM-ADDRESS:aimode/.env

With QEMU's normal (user) networking, share it from your own computer instead. Create `.env` in an empty folder and run:

    python3 -m http.server 8000 --bind 127.0.0.1

Then, in the VM's `aimode` folder:

    curl -o .env http://10.0.2.2:8000/.env

Stop the server with Ctrl+C afterwards.

## Models

After the key check, aimode lists the chat models your key can use and suggests `gemma-4-26b-a4b-it`. It remembers
your choice. Type `model` to change it. Small models make more mistakes, so read plans before you approve them.

With a free key, Google may use what you send to improve its products, and people there may read it. That includes
what commands print. Don't point it at private files.

## Other options

    --disks windows|full|empty|linux|two   which pretend disk the installer sees
    --model NAME                           use a model without the picker
    --log                                  watch errors and technical details live
    --reset                                forget the saved keyboard, model and API key

## When something goes wrong

Watch errors live in a second terminal while you use aimode in the first one:

    ./aimode --log

Or type `log` inside aimode to see the last 20 lines. The file is `~/.local/state/aimode/debug.log`. It has request
times, Google's error messages, retries, the commands that ran, the end of what failed commands printed, and crashes. Your
API key and your conversation are not written to it, but read it before you share it, because commands can hold private details.

## What is real and what isn't

| Part | Status |
|---|---|
| Wi-Fi setup | Real, through `nmcli`. Pretend in `--demo` |
| API key check and AI | Real. Scripted in `--demo` |
| Permission checks | Real |
| Commands that only read | Really run |
| Commands that change things | Only run with `--real`, after your yes |
| Disks and installing | Simulated. The planned files are saved in `aimode-output/` |

## Permission levels

| Level | Example | What happens |
|---|---|---|
| Safe | `ls`, `df -h` | Runs without asking |
| Change | installing a package, reading one of your files | One yes for the whole plan |
| Danger | `rm`, `git push`, running a script from the internet | Its own yes every time |
| Blocked | formatting a disk, deleting the home folder | Refused |

`aimode_app/policy.py` decides this, not the AI. It recognises commands by pattern, so it is not a
sandbox: read what you approve. The next version should run the AI as a separate user with a small
root helper.

## Files

    aimode                    the one command
    aimode_app/cli.py         start-up, welcome message, main loop
    aimode_app/setup.py       keyboard, Wi-Fi, API key, model picker
    aimode_app/agent.py       the AI loop, its instructions and tools
    aimode_app/policy.py      permission levels
    aimode_app/installer.py   install plan, partition files, NixOS config, form
    aimode_app/provider.py    Gemini client and demo AI
    aimode_app/ui.py          shell interface (a graphical one can replace this class)
    aimode_app/state.py       settings and activity log

Settings are in `~/.config/aimode/`, and the logs are in `~/.local/state/aimode/`.

## Test

    python3 -m unittest discover tests
