# aimode

Control a Linux computer by asking. There are two ways to use it:

- **AI OS**, a bootable NixOS system with aimode built in. Changes and installs are real.
- **A git clone** on any Linux (or WSL2) with Python 3.9 or newer. This is for trying things out: it starts in practice
  mode, and installing is simulated.

## AI OS

### Get the image

Every change on GitHub builds two images. Open the newest run under [Actions](https://github.com/Hashcolla/aimode/actions),
scroll to **Artifacts** (you need to be signed in to GitHub) and unzip the one you need:

- `aios-arm`: virtual machines on Apple Silicon Macs (M1 and newer), and ARM computers with UEFI
- `aios-intel`: ordinary PCs, and Intel Macs' virtual machines

Or build it yourself on Linux with [Nix](https://nixos.org/download): `nix build .#iso`. The image ends up in `result/iso/`.

### Start it

In a virtual machine, attach the `.iso` as a CD, give the machine at least 4 GB of memory and an empty disk of 30 GB or more, and
use UEFI. On a real PC, write the image to a USB stick and turn off Secure Boot. It starts to a shell. Then:

1. Type `aimode`. It asks for your keyboard, Wi-Fi (if there is no cable) and API key.
2. Say `install` when you want it on the disk, or type `step by step` for a form that works without the AI.
3. Type `exit`, then `sudo poweroff`. Take out the USB, or clear the ISO from the virtual machine's CD drive: otherwise it
   starts the live system again. Then turn it on, sign in with the user name and password you chose, and type `aimode`. Your
   Wi-Fi and API key are already there.

To paste your API key from another computer, use SSH: run `passwd` to set a password, find the address with `ip -br a`, connect
with `ssh nixos@ADDRESS` and run `aimode` there.

### The desktop

Choose Hyprland in the installer, or add this to `/etc/nixos/configuration.nix`, run `sudo nixos-rebuild switch` and restart:

    programs.aimode.desktop.enable = true;

You sign in on a text screen, and aimode opens. The dock has aimode, a terminal, your files and all apps. The top bar has the
network, the volume and a power menu. The shortcuts:

| Keys | What they do |
|---|---|
| Alt+Enter | Terminal |
| Alt+A | aimode |
| Alt+Space | All apps |
| Alt+F4 or Super+Q | Close the window |
| Super+arrows, Super+1 to 9 | Move between windows and workspaces |

Alt is Option on a Mac keyboard. Super is Command or the Windows key, and a virtual machine may not pass it on. The
desktop's own files are in `nix/desktop/`. Put your changes in `~/.config/hypr/custom.lua`, which is loaded last; your
`~/.config/hypr/hyprland.lua` isn't used.

### What the installer does

- It installs in one of four ways:
  - **Free space**: uses only space that belongs to no partition.
  - **Shrink**: takes unused space from a Windows (NTFS) partition and keeps its files.
  - **Replace**: deletes one partition that you choose and uses its space.
  - **Whole disk**: erases everything on the disk.
- In the first three, the other partitions stay as they are, except that the small startup partition gets our boot menu next
  to the files of Windows or macOS. **Back up first**: this is new and has only been tested in
  virtual machines.
- Before it shrinks or deletes a partition, it shows what is in it, tries the change on a copy of the partition table and asks
  you. It won't shrink a partition while Windows is asleep (Fast Startup counts as asleep) or wants to check it for errors.
- If an install fails, it removes the partitions it added, so you can try again. A partition that was shrunk stays shrunk, and
  a deleted one stays deleted.
- It needs UEFI and internet. It refuses to install next to another Linux, unless that is the partition it replaces.
- `aimode_app/realdisk.py` holds the fixed steps. The AI fills in a request, and you confirm the final plan. To erase a disk
  or delete a partition you have to type its name.
- The new system's settings are in `/etc/nixos/configuration.nix`, and aimode itself is in `/etc/nixos/aimode`.

## Run it from a clone

    cd aimode
    ./aimode --demo     # offline, scripted AI, pretend Wi-Fi, no API key
    ./aimode            # real AI, practice mode (changes are shown, not run)
    ./aimode --real     # commands really run (installing stays simulated)

Get the newest version later with `git pull`.

Try `--real` in a virtual machine first. On AI OS, changes are real by default and `aimode --practice` turns practice mode on.

## API key

The AI runs on the Gemini API. Get a key at https://aistudio.google.com/apikey. aimode looks for it in this order:

1. The `GEMINI_API_KEY` environment variable
2. A file called `.env` in this folder, containing `GEMINI_API_KEY=your-key`
3. The key you typed at the first start, which is saved so you only type it once

`.env` is ignored by git. Never commit your key.

### NixOS without AI OS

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
your choice. Type `model` to change it. Small models make more mistakes, so read what it asks you to approve.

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
| Commands that change things | Run on AI OS or with `--real`. Sensitive ones need your yes |
| Disks and installing | Real on the AI OS live USB. Simulated everywhere else, with the planned files saved in `aimode-output/` |

## What it asks before doing

| Level | Example | What happens |
|---|---|---|
| Ordinary | reading, copying and editing files, settings, media, NixOS changes, installing apps from NixOS | Runs right away |
| Sensitive | deleting, moving, downloading, sending files, `git push`, private keys, users and passwords, restarting | Its own yes every time |
| Blocked | formatting a disk, changing partitions outside the installer, deleting the home folder | Refused |

While it works, you see what it's doing, such as `Copying photos... ██████░░░░ 62% 0:14`. The percentage appears when the
program reports one, or when aimode can work it out. To see the exact commands that ran, type `log`.

Reading a file sends it to the AI provider, and aimode doesn't ask first. It does ask for private keys, saved passwords and
`.env` files.

`aimode_app/policy.py` decides this, not the AI. It recognises commands by pattern, so it is not a
sandbox: it catches what an AI would normally write, not a command or a script made to get around it. The next version should
run the AI as a separate user with a small root helper.

## Files

    aimode                    the one command
    aimode_app/cli.py         start-up, welcome message, main loop
    aimode_app/setup.py       keyboard, Wi-Fi, API key, model picker
    aimode_app/agent.py       the AI loop, its instructions and tools
    aimode_app/policy.py      which commands need your yes
    aimode_app/progress.py    the status line and its percentage
    aimode_app/installer.py   install plan, partition files, NixOS config, form
    aimode_app/realdisk.py    finds real disks and installs on them
    aimode_app/system.py      tells whether this is AI OS, live or installed
    aimode_app/provider.py    Gemini client and demo AI
    aimode_app/ui.py          shell interface (a graphical one can replace this class)
    aimode_app/state.py       settings and activity log
    nix/                      the NixOS module, the live image and the package
    nix/desktop/              how the desktop looks, and its shortcuts

Settings are in `~/.config/aimode/`, and the logs are in `~/.local/state/aimode/`.

## Test

    python3 -m unittest discover tests
