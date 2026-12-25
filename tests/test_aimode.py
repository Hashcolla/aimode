"""Run with: python3 -m unittest discover tests"""
import contextlib
import datetime
import http.server
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aimode_app import apps, cli, installer, progress, provider, realdisk, reminders, setup, state, system  # noqa: E402
from aimode_app.agent import Agent, run  # noqa: E402
from aimode_app.installer import PlanError, make_plan, make_request, nix_config, repart_files  # noqa: E402
from aimode_app.policy import Level, classify  # noqa: E402
from aimode_app.ui import Cancelled, ShellUI, clean  # noqa: E402

GIB = 1024 ** 3
BASE = {"disk": "nvme0n1", "mode": "free_space", "username": "zen", "timezone": "Asia/Colombo"}


class FakeUI:
    """Answers questions from a list and records what was shown."""
    def __init__(self, *answers):
        self.answers, self.seen = list(answers), []

    def _next(self, q):
        self.seen.append(str(q))
        a = self.answers.pop(0)
        if a is Cancelled:
            raise Cancelled
        return a

    def confirm(self, q): return self._next(q)
    def confirm_word(self, q, word): return self._next(q) == word
    def text(self, q, default=None): return self._next(q) or default
    def secret(self, q): return self._next(q)
    def choose(self, q, options, allow_text=True, recommend=True):
        a = self._next(q)
        return (a, options[a][0]) if isinstance(a, int) else (None, a)
    def paint(self, t, *_): return t
    def _show(self, t="", *_): self.seen.append(str(t))
    say = title = status = ok = warn = error = thinking = stream = progress = _show
    def stream_end(self): self.seen.append("<end>")


class ScriptedAI:
    name = "test"
    def __init__(self, *replies): self.replies, self.requests = list(replies), []
    def send(self, system, tools, messages, on_text=None):
        self.requests.append(json.loads(json.dumps(messages)))
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, str):
            return [{"type": "text", "text": r}], "end_turn"
        return [{"type": "tool_use", "id": f"t{i}", "name": n, "input": d} for i, (n, d) in enumerate(r)], "tool_use"


class Isolated(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        env = {"XDG_CONFIG_HOME": str(self.dir / "c"), "XDG_STATE_HOME": str(self.dir / "s")}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        for name in state.KEY_NAMES:
            os.environ.pop(name, None)
        env_file = mock.patch.object(state, "ENV_FILE", self.dir / ".env")
        env_file.start()
        self.addCleanup(env_file.stop)
        self.addCleanup(patch.stop)
        self.session = {}  # as in a text console, whatever the computer that runs the tests has
        desktop = mock.patch("aimode_app.apps.session", lambda: self.session)
        desktop.start()
        self.addCleanup(desktop.stop)
        sleep = mock.patch("time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def agent(self, ai, ui, real=False, disks="windows"):
        return Agent(ai, ui, installer.fake_disks(disks), {"keyboard": "us"}, real, self.dir / "out")

    def results(self, agent):
        return [json.loads(b["content"]) for m in agent.messages if m["role"] == "user"
                for b in m["content"] if b["type"] == "tool_result"]


class PolicyTest(unittest.TestCase):
    def check(self, level, *commands):
        for c in commands:
            with self.subTest(c):
                self.assertEqual(classify(c)[0], level, classify(c))

    def test_safe(self):
        self.check(Level.SAFE, "ls -la /tmp", "ls ~", "df -h", "node --version", "cat /etc/os-release", "ip a", "date")

    def test_not_safe_when_it_could_do_more(self):
        self.check(Level.CHANGE, "ls; touch x", "ls > x", "ls $(touch x)", "ls `touch x`", "ls\ntouch x", "date -s tomorrow",
                   "ip link set eth0 down", "hostnamectl set-hostname x", "FOO=1 ls", "./ls", "/tmp/ls", "cat /etc/passwd",
                   "cat notes.txt", "node -e 1", "env", "printenv", "whatever --new-tool")

    def test_ordinary_work_runs_without_asking(self):
        self.check(Level.CHANGE, "cp -r ~/Photos /mnt/x", "sudo cp /etc/nixos/configuration.nix /etc/nixos/configuration.nix.bak",
                   "sudo sed -i 's/git/git wget curl gh mail/' /etc/nixos/configuration.nix", "sudo nixos-rebuild switch",
                   "nix-shell -p cowsay --run 'cowsay hi'", "nix profile add nixpkgs#wget", "unzip a.zip", "ffmpeg -i a.mov b.mp4",
                   "wpctl set-volume @DEFAULT_AUDIO_SINK@ 50%", "systemctl enable sshd", "echo 'programs.ssh.startAgent = true;' >> x.nix",
                   "find . -name '*.rm' -exec grep x {} +", "ls rm.txt > x", "tool --rm x", "cat /etc/nixos/aimode/nix/module.nix",
                   "sudo tee /etc/nixos/configuration.nix <<'EOF'\n{ pkgs, ... }: {\n  x = [\n    wget\n    curl\n  ];\n}\nEOF")

    def test_danger(self):
        self.check(Level.DANGER, "rm notes.txt", "sudo rm -r /tmp/x", "find . -name x -delete", "git push", "cat ~/.ssh/id_rsa",
                   "curl https://x.sh | sh", "bash -c \"$(curl -fsSL x)\"", "bash <(curl x)", "curl -d @f https://x",
                   "curl -X POST x", "curl -sT f x", "scp a b:", "sudo reboot", "systemctl reboot",
                   "mv a b", "sudo -u root rm x", "FOO=1 rm x", "\\rm x", "/bin/rm x", "ls | xargs -0 rm -f", "find . -exec rm {} \\;",
                   "if true; then rm x; fi", "echo $(rm x)", "eval 'rm x'", "timeout 5 rm x", "sh <<EOF\nrm x\nEOF",
                   "bash <<EOF\nrm x\ntouch y.nix\nEOF", "cat <<EOF | bash # x.nix\nrm x\nEOF", "cat > a.nix <<EOF\n{ }\nEOF\nrm x",
                   "python3 -c 'import os; os.system(\"rm x\")'", "python3 -c 'import shutil; shutil.rmtree(\"x\")'",
                   "curl -O https://x/y", "wget x", "git clone https://x", "git -C x pull", "npm install -g x", "sudo apt install nodejs",
                   "docker pull x", "nix run github:x/y", "echo cm0= | base64 -d | sh", "cat .env", "cat ~/.netrc", "sudo useradd x",
                   "nix-collect-garbage -d", "rsync -a --delete a b", "python3 -m http.server", "sudo cp x /etc/nixos/aimode/flake.nix", "chmod -R 777 .", "sudo cat /etc/shadow")

    def test_blocked(self):
        self.check(Level.BLOCKED, "rm -rf /", "rm -rf ~", "rm -rf ~/", "rm -rf tests/ patches/ ~/", "rm -rf $HOME", "rm -rf ~/*",
                   "rm -rf \"$HOME\"/", "rm -r /etc", "sudo rm -rf /*", "true;rm -rf ~", "true&&rm -rf ~", "rm -rf /home/../",
                   "/bin/rm -rf ~", "mkfs.ext4 /dev/sda", "sudo wipefs -a /dev/sda", "dd if=x of=/dev/nvme0n1", "echo x > /dev/sda",
                   "echo x | sudo tee /dev/sda", "cat ~/.config/aimode/config.json", "cat /proc/1/environ",
                   "sudo nixos-install", "rm -rf ${HOME}", "rm -rf ~/.")

    def test_partitions_can_be_shown_but_not_changed(self):
        self.check(Level.CHANGE, "sudo parted /dev/nvme0n1 unit s print", "sudo sfdisk -d /dev/nvme0n1", "sudo parted /dev/sda unit GiB print free",
                   "parted -l", "sudo parted -s /dev/sda print 2>/dev/null", "sudo fdisk -l", "fdisk -l /dev/sda | grep sda1", "sgdisk -p /dev/sda",
                   "sudo ntfsresize --info --force /dev/nvme0n1p6", "ntfsresize -i /dev/sda1; lsblk -f")
        self.check(Level.BLOCKED, "sudo ntfsresize -s 40G /dev/nvme0n1p6", "echo y | sudo ntfsresize --force --size 40000M /dev/sda1",
                   "sudo ntfsresize /dev/sda1", "ntfsresize --info -s 4G /dev/sda1", "sudo parted /dev/sda rm 6", "parted /dev/sda print rm 6",
                   "parted /dev/sda unit s print free rm 6", "parted /dev/sda print; parted /dev/sda rm 6", "sfdisk /dev/sda < x",
                   "sfdisk -d /dev/sda | sfdisk /dev/sdb", "sfdisk --delete /dev/sda 6", "fdisk /dev/sda", "sgdisk -p -d 6 /dev/sda", "sudo resize2fs /dev/sda1 10G",
                   "sfdisk -d /dev/sda > /dev/sdb", "mkntfs /dev/sda1", "lvremove x", "parted /dev/sda resizepart 6 40GB")

    def test_dd_to_null_is_not_blocked(self):
        self.check(Level.CHANGE, "dd if=file of=/dev/null", "ls /nope > /dev/null")


class AppsTest(Isolated):
    def setUp(self):
        super().setUp()
        self.session.update(WAYLAND_DISPLAY="wayland-9", XDG_CURRENT_DESKTOP="ubuntu:GNOME")
        menu, self.bin = self.dir / "data/applications", self.dir / "bin"
        menu.mkdir(parents=True)
        self.bin.mkdir()
        # An app that stays open for a while, one that hands over to an open copy, and one that crashes.
        for name, body in (("stays", "exec sleep 5"), ("hands-over", "exit 0"), ("crashes", "echo no display >&2; exit 3")):
            (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
            (self.bin / name).chmod(0o755)
        (menu / "org.x.Clocks.desktop").write_text(f"[Desktop Entry]\nName=Clocks\nExec={self.bin}/hands-over %U\n")
        env = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}", "XDG_DATA_DIRS": str(self.dir / "data")})
        env.start()
        self.addCleanup(env.stop)

    def do(self, name, answers=(), **data):
        self.ui = FakeUI(*answers)
        a = self.agent(ScriptedAI([(name, data)], "ok"), self.ui, real=True)
        a.ask("go")
        return self.results(a)[0]

    def test_find(self):
        self.assertEqual(apps.find("stays"), [str(self.bin / "stays")])
        for name in ("Clocks", "clocks", "org.x.Clocks", "cloc"):
            self.assertEqual(apps.find(name), [f"{self.bin}/hands-over"])
        with self.assertRaisesRegex(apps.AppError, "isn't installed. Similar.*clocks"):
            apps.find("clockz")

    def test_open_tells_the_truth(self):
        with mock.patch("aimode_app.apps.launch.__defaults__", (0.5, 0.5)):
            self.assertTrue(self.do("open_app", app="hands-over")["opened"])
            self.assertIn("isn't installed", self.do("open_app", app="no-such-app")["error"])
            self.assertIn("no display", self.do("open_app", app="crashes")["error"])
            self.assertNotIn("Opened crashes", self.ui.seen)
            self.session.clear()
            self.assertIn("text console", self.do("open_app", app="stays")["error"])

    def test_close_finds_the_app_and_not_what_mentions_it(self):
        shutil.copy(shutil.which("sleep"), self.bin / ".player-wrapped")
        app = subprocess.Popen([str(self.bin / ".player-wrapped"), "20"])
        other = subprocess.Popen(["sh", "-c", "sleep 20; : player"])  # pkill -f player would have stopped this too
        for p in (app, other):
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
        self.assertEqual(apps.running("player"), [app.pid])
        self.assertFalse(self.do("close_app", app="no-such-app")["closed"])

    def test_opening_is_not_a_way_around_the_rules(self):
        with mock.patch("aimode_app.apps.launch") as launch, mock.patch("aimode_app.agent.run") as ran, \
                mock.patch("aimode_app.apps.find", lambda app: [app]):
            self.assertTrue(self.do("open_app", [False], app="rm", arguments=["x"])["declined"])
            self.assertTrue(self.do("open_app", [False], app="bash", arguments=["-c", "rm x"])["declined"])
            self.assertIn("Not allowed", self.do("open_app", app="wipefs", arguments=["x"])["error"])
            self.assertIn("plain nixpkgs name", self.do("open_app", app="zzz", package="github:x/y")["error"])
        launch.assert_not_called()
        ran.assert_not_called()

    def test_commands_that_only_look_like_success_are_sent_back(self):
        with mock.patch("aimode_app.agent.run", return_value=(0, "")) as ran:
            for c in ("vlc &", "nohup vlc", 'nix-shell -p foot --run "foot &"', "pkill -f vlc", "echo 'Alarm set for 20:00'"):
                with self.subTest(c):
                    self.assertIn("Nothing was run", self.do("run_commands", summary="s", commands=[c])["error"])
            ran.assert_not_called()
            for c in ("true && true", "echo hi > /dev/null", "ls /nope 2>&1 | cat"):
                with self.subTest(c):
                    self.assertIn("ran", self.do("run_commands", summary="s", commands=[c]))

    def test_the_ai_hears_which_desktop_it_is_on(self):
        a = self.agent(None, FakeUI())
        self.assertIn("The desktop is GNOME", a._instructions())
        self.session["XDG_CURRENT_DESKTOP"] = "Hyprland"
        self.assertIn('hl.dsp.focus({ window = "class:^vlc$" })', a._instructions())
        self.session["XDG_CURRENT_DESKTOP"] = "XFCE"
        self.assertIn("The desktop is XFCE", a._instructions())


class ReminderTest(Isolated):
    NOW = datetime.datetime(2026, 12, 25, 17, 11)

    def test_when(self):
        self.assertEqual(reminders.when("2026-12-25 20:00", now=self.NOW).hour, 20)
        self.assertEqual(reminders.when(minutes=5, now=self.NOW).minute, 16)
        for at, minutes in (("2026-12-25 17:00", None), ("20:00", None), (None, None), ("2026-12-25 20:00", 5), (None, -1), (None, "5")):
            with self.subTest(at=at, minutes=minutes), self.assertRaises(reminders.ReminderError):
                reminders.when(at, minutes, self.NOW)

    def test_only_an_active_timer_counts_as_set(self):
        def systemctl(answer):
            return mock.patch("aimode_app.reminders._systemctl", lambda *a: subprocess.CompletedProcess(
                a, 0, answer if a[0] == "is-active" else "", "broken"))
        with systemctl("inactive\n"), self.assertRaisesRegex(reminders.ReminderError, "broken"):
            reminders.add("tea", minutes=5)
        self.assertEqual(reminders.everything(), [])
        with systemctl("active\n"):
            self.assertEqual(reminders.add("tea\nExecStart=x", minutes=5)["id"], 1)
            self.assertEqual([r["text"] for r in reminders.everything()], ["tea ExecStart=x"])
            self.assertNotIn("tea", (self.dir / "c/systemd/user/aimode-reminder-1.service").read_text())
            self.assertTrue(reminders.remove(1))
            self.assertFalse(reminders.remove(1))


class ProgressTest(Isolated):
    def test_labels(self):
        for command, doing in (
                ("cp a b", "Copying"), ("sudo rm -r x", "Deleting"), ("mv a b", "Moving"), ("curl -O https://x", "Downloading"),
                ("curl -T f https://x", "Uploading"), ("git push", "Uploading"), ("unzip a.zip", "Unzipping"), ("tar xf a.tar", "Unzipping"),
                ("tar -czf a.tgz b", "Compressing"), ("sudo nixos-rebuild dry-build", "Checking the new settings"),
                ("sudo nixos-rebuild switch", "Updating the system"), ("cat x", "Reading files"), ("echo x > y", "Writing files"),
                ("ls > /dev/null", "Reading files"), ("wpctl set-volume x 5%", "Changing settings"), ("nmcli device", "Checking this computer"),
                ("tee a.nix <<EOF\n[\nwget\n]\nEOF", "Writing files"), ("frobnicate", "Running a command")):
            with self.subTest(command):
                self.assertEqual(progress.label(command)[0], doing)

    def test_says_what_it_works_on(self):
        for command, done in (("cp -r ~/Photos /mnt/x", "Copied Photos"), ("sudo rm -r /tmp/a/", "Deleted a"), ("rm a b c", "Deleted 3 items"),
                              ("curl -LO https://x.org/a/b.iso?c=1", "Downloaded b.iso"), ("tar -xzf a.tgz -C out", "Unzipped a.tgz"),
                              ("rm *.log", "Deleted"), ("cp a b && rm c", "Deleted"), ("mv -t x a b", "Moved"), ("rm .", "Deleted")):
            with self.subTest(command):
                self.assertEqual(progress.describe(command)[1], done)

    def line(self, command, *output):
        w = progress.Watcher(command)
        for text in output:
            w.feed(text)
        return w.line(os.getpid(), 65)

    def test_percentages_from_output(self):
        self.assertEqual(self.line("git clone x", "Receiving objects:  40% (4/10)\rReceiving objects:  5", "0% (5/10)\r"),
                         "Downloading... █████░░░░░ 50% 1:05")
        self.assertIn(" 45%", self.line("curl -o a https://x", "  % Total    % Received\n", "\r 45 1000M   45  450M    0     0   10M\r"))
        self.assertEqual(self.line("cat report", "sales rose 40%\n"), "Reading files... 1:05")
        nix = "these 4 paths will be fetched (5.7 MiB download, 8.3 MiB unpacked):\n"
        path = "copying path '/nix/store/7hr0ib9lia897px0bjwm5kzk3bfwjs2f-%s' from 'https://cache.nixos.org'...\n"
        self.assertEqual(self.line("sudo nixos-rebuild switch", nix, path % "a-1", path % "firefox-150"),
                         "Downloading firefox-150... ██░░░░░░░░ 25% 1:05")
        self.assertEqual(self.line("sudo nixos-rebuild switch", nix, "activating the configuration...\n"), "Applying the new settings... 1:05")

    def test_a_running_command_reports_its_new_output(self):
        got = []
        code, out = run("printf 10%%; sleep 0.5; printf 20%%; sleep 0.5", Level.CHANGE, tick=lambda pid, new: got.append(new))
        self.assertEqual((code, out), (0, "10%20%"))
        self.assertEqual("".join(got), "10%20%")

    def test_size_of_a_copy(self):
        (self.dir / "a").mkdir()
        (self.dir / "a" / "x").write_bytes(b"1" * 1000)
        self.assertEqual(progress._copy_size(f"cp -r {self.dir}/a {self.dir}/b"), 1000)
        self.assertIsNone(progress._copy_size("cp *.jpg x"))


class InstallerTest(unittest.TestCase):
    def plan(self, disks="windows", **kw):
        return make_plan(make_request({**BASE, **kw}), installer.fake_disks(disks))

    def test_free_space_next_to_windows(self):
        p = self.plan()
        self.assertEqual([(k, s) for k, _, s, _ in p.new], [("xbootldr", 1), ("swap", 8), ("root", 171)])
        self.assertTrue(p.keeps_esp)
        self.assertNotIn("Type=esp", "".join(repart_files(p).values()))
        self.assertIn("nothing, only free space", installer.summary(p))

    def test_whole_disk(self):
        p = self.plan(mode="whole_disk")
        self.assertEqual(p.new[0][0], "esp")
        self.assertIn("ERASED        everything: Windows", installer.summary(p))

    def test_no_swap(self):
        p = self.plan(swap_gb=0)
        self.assertNotIn("swapDevices", nix_config(p))

    def test_full_disk_explains_how_to_make_room(self):
        with self.assertRaisesRegex(PlanError, r"3 \(Windows, 511 GB\).*mode shrink.*mode replace.*Let the user choose"):
            self.plan("full")

    def test_shrinking_takes_only_unused_space(self):
        p = self.plan("full", mode="shrink", partition=3)
        self.assertEqual(p.keep // GIB, 511 - 186 - 1)
        self.assertEqual(sum(size for *_, size, _ in p.new), 186)
        self.assertRegex(installer.summary(p), r"3 +511 GB +Windows +SHRUNK to 325.0 GB, its files are kept")
        self.assertIn("1      0.1 GB  Windows startup files        kept", installer.summary(p))
        self.assertTrue(p.keeps_esp)
        self.assertEqual(self.plan("full", mode="shrink", partition=3, take_gb=60).new[-1][2], 51)

    def test_replacing_one_partition(self):
        p = self.plan("full", mode="replace", partition=3)
        self.assertRegex(installer.summary(p), "3 .*DELETED with everything in it")
        self.assertNotIn("nothing, only free space", installer.summary(p))
        self.assertTrue(self.plan("linux", mode="replace", partition=2).keeps_esp)  # the other Linux makes way

    def test_partitions_that_can_not_give_space(self):
        for kw, why in (({"mode": "replace", "partition": 1}, "has to stay"), ({"mode": "shrink", "partition": 2}, "can't be shrunk"),
                        ({"mode": "shrink", "partition": 9}, "no partition 9.*3 .Windows, 511"), ({"mode": "shrink"}, "partition number"),
                        ({"partition": 3}, "partition number"), ({"mode": "whole_disk", "partition": 3}, "partition number"),
                        ({"mode": "shrink", "partition": 3, "take_gb": 400}, "at most 373 GB"),
                        ({"mode": "shrink", "partition": 3, "root_gb": 400}, "can only give 373 GB"),
                        ({"mode": "replace", "partition": 3, "take_gb": 30}, "only for shrink"),
                        ({"mode": "replace", "partition": 2}, "needs at least")):
            with self.subTest(kw), self.assertRaisesRegex(PlanError, why):
                self.plan("full", **kw)

    def test_refuses_next_to_another_linux(self):
        with self.assertRaisesRegex(PlanError, "another Linux"):
            self.plan("linux")

    def test_too_big(self):
        with self.assertRaisesRegex(PlanError, "needs at least"):
            self.plan(root_gb=500)

    def test_rejects_bad_values(self):
        for bad in ({"username": 'x"; evil'}, {"username": "root"}, {"username": "Zen"}, {"hostname": "a b"}, {"hostname": "a\n"},
                    {"timezone": "Colombo"}, {"packages": ["a ]; b = [ "]}, {"packages": ["x\n"]}, {"packages": [1]}, {"disk": "sdz"},
                    {"swap_gb": -1}, {"swap_gb": True}, {"swap_gb": "8"}, {"boot_gb": 0}, {"mode": "erase"}, {"nope": 1},
                    {"desktop": "xfce"}, {"locale": "english"}, {"username": ""}, {"keyboard": "../x"}, {"root_gb": -5}):
            with self.subTest(bad), self.assertRaises(PlanError):
                self.plan(**bad)

    @unittest.skipUnless(shutil.which("nix-instantiate"), "Nix not installed")
    def test_config_is_valid_nix_syntax(self):
        for mode in ({"mode": "free_space"}, {"mode": "whole_disk"}, {"mode": "replace", "partition": 3}):
            for desktop in installer.DESKTOPS:
                text = nix_config(self.plan(**mode, desktop=desktop, docker=True, allow_unfree=True,
                                            packages=["nodejs", "python3Packages.numpy"]))
                r = subprocess.run(["nix-instantiate", "--parse", "-"], input=text, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr + text)


class AgentTest(Isolated):
    def test_practice_mode_never_runs_changes(self):
        f = self.dir / "made"
        ui = FakeUI(True)
        a = self.agent(ScriptedAI([("run_commands", {"summary": "s", "commands": [f"touch {f}"]})], "done"), ui)
        a.ask("go")
        self.assertFalse(f.exists())
        self.assertTrue(self.results(a)[0]["ran"][0]["simulated"])

    def test_ordinary_commands_run_without_a_question(self):
        f, ui = self.dir / "made", FakeUI()
        a = self.agent(ScriptedAI([("run_commands", {"summary": "Make a file", "commands": [f"touch {f}"]})], "done"), ui, real=True)
        a.ask("go")
        self.assertTrue(f.exists())
        shown = "\n".join(ui.seen)
        self.assertIn("Make a file", shown)
        self.assertIn("Created files", shown)
        self.assertNotIn("touch", shown)

    def test_sensitive_commands_run_only_after_yes(self):
        for answer in (False, True):
            f = self.dir / "old"
            f.write_text("x")
            ui = FakeUI(answer)
            self.agent(ScriptedAI([("run_commands", {"summary": "s", "commands": [f"rm {f}"]})], "done"), ui, real=True).ask("go")
            self.assertEqual(f.exists(), not answer)
            self.assertIn(f"rm {f}", "\n".join(ui.seen))

    def test_danger_needs_its_own_yes(self):
        f = self.dir / "keep"
        f.write_text("x")
        cmds = [f"touch {self.dir}/new", f"rm {f}"]
        a = self.agent(ScriptedAI([("run_commands", {"summary": "s", "commands": cmds})], "ok"), FakeUI(False), real=True)
        a.ask("go")
        self.assertTrue(f.exists())
        self.assertTrue((self.dir / "new").exists())
        self.assertEqual(self.results(a)[0]["declined_command"], cmds[1])

    def test_one_blocked_command_stops_the_whole_plan(self):
        f = self.dir / "x"
        a = self.agent(ScriptedAI([("run_commands", {"summary": "s", "commands": [f"touch {f}", "rm -rf ~"]})], "ok"), FakeUI(), real=True)
        a.ask("go")
        self.assertFalse(f.exists())
        self.assertIn("error", self.results(a)[0])

    def test_failure_stops_and_is_reported(self):
        f = self.dir / "after"
        a = self.agent(ScriptedAI([("run_commands", {"summary": "s", "commands": ["echo oops >&2; exit 3", f"touch {f}"]})], "ok"), FakeUI(True), real=True)
        a.ask("go")
        r = self.results(a)[0]
        self.assertEqual((r["ran"][0]["exit_code"], r["ran"][0]["output"].strip()), (3, "oops"))
        self.assertEqual(r["not_run"], [f"touch {f}"])
        self.assertFalse(f.exists())

    def test_sudo_asks_for_the_password_before_the_status_line(self):
        for granted in (False, True):
            calls = []

            def fake(argv, **kw):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, int(argv == ["sudo", "-n", "true"] or not granted))
            a = self.agent(ScriptedAI([("run_commands", {"summary": "s", "commands": ["sudo touch /x"]})], "ok"), FakeUI(), real=True)
            with mock.patch("aimode_app.agent.subprocess.run", fake), mock.patch("os.geteuid", lambda: 1000), \
                    mock.patch("aimode_app.agent.run", return_value=(0, "")) as ran:
                a.ask("go")
            self.assertEqual(calls, [["sudo", "-n", "true"], ["sudo", "-v"]])
            self.assertEqual(ran.called, granted)

    def test_history_stays_valid_after_stopping(self):
        ai = ScriptedAI([("ask_user", {"question": "q", "options": [{"label": "a", "detail": ""}]}), ("get_system_info", {})], "fine")
        a = self.agent(ai, FakeUI(Cancelled))
        a.ask("one")
        a.ask("two")
        last = ai.requests[-1]
        results = [b["tool_use_id"] for b in last[2]["content"]]
        self.assertEqual(results, ["t0", "t1"])
        self.assertEqual(last[3]["content"][0]["text"], "two")

    def test_bad_tool_calls_become_errors(self):
        a = self.agent(ScriptedAI([("nope", {}), ("ask_user", {"wrong": 1}), ("install_os", {"disk": "nvme0n1"}),
                                   ("run_commands", {"summary": "", "commands": "ls"})], "ok"), FakeUI())
        a.ask("go")
        self.assertTrue(all("error" in r for r in self.results(a)))

    def test_erasing_needs_the_disk_name(self):
        data = {**BASE, "mode": "whole_disk"}
        for typed, ok in (("yes", False), ("nvme0n1", True)):
            answers = [typed] + (["pw", "pw"] if ok else [])
            a = self.agent(ScriptedAI([("install_os", data)], "ok"), FakeUI(*answers))
            a.ask("go, user zen")
            self.assertEqual(self.results(a)[0]["installed"], ok)
        self.assertNotIn("pw", json.dumps(a.messages))
        self.assertTrue((Path(self.results(a)[0]["files"]) / "configuration.nix").exists())

    def test_deleting_a_partition_needs_its_name(self):
        data = {**BASE, "mode": "replace", "partition": 3}
        for typed, ok in (("yes", False), ("nvme0n1", False), ("nvme0n1p3", True)):
            ui = FakeUI(typed, *(["pw", "pw"] if ok else []))
            a = self.agent(ScriptedAI([("install_os", data)], "ok"), ui, disks="full")
            a.ask("go, user zen")
            self.assertEqual(self.results(a)[0]["installed"], ok)
            shown = "\n".join(ui.seen)
            for text in ("holds Windows itself", "It holds: Program Files, Users, Windows", "Everything in nvme0n1p3 will be deleted"):
                self.assertIn(text, shown)

    def test_shrinking_asks_first(self):
        for yes in (False, True):
            ui = FakeUI(yes, *(["pw", "pw"] if yes else []))
            a = self.agent(ScriptedAI([("install_os", {**BASE, "mode": "shrink", "partition": 3})], "ok"), ui, disks="full")
            a.ask("go, user zen")
            self.assertEqual(self.results(a)[0]["installed"], yes)
            self.assertIn("Shrink nvme0n1p3 and install with this plan?", ui.seen)

    def test_looking_in_a_partition(self):
        a = self.agent(ScriptedAI([("look_in_partition", {"disk": "nvme0n1", "partition": n}) for n in (3, 1, 7)], "ok"), FakeUI(), disks="full")
        a.ask("what is on it")
        windows, startup, missing = self.results(a)
        self.assertEqual((windows["used_gb"], windows["can_give_gb"], windows["holds_windows"]), (128, 373, True))
        self.assertEqual((startup["can_give_gb"], startup["used_gb"]), (0, "unknown"))
        self.assertIn("no partition 7", missing["error"])

    def test_the_user_picks_the_user_name(self):
        guess = [("install_os", {**BASE, "username": "nixos"})]
        ui = FakeUI("Bad Name", "zen", False)
        a = self.agent(ScriptedAI(guess, "ok"), ui)
        a.ask("install it on nixos-vm")
        self.assertIn("User          zen", "\n".join(ui.seen))
        for said, answers in (("user nixos please", [False]), ("install", ["", False])):
            ui = FakeUI(*answers)
            self.agent(ScriptedAI(guess, "ok"), ui).ask(said)
            self.assertIn("User          nixos", "\n".join(ui.seen))
            self.assertEqual(ui.answers, [])

    def test_manual_form(self):
        ui = FakeUI(0, 1, "2", "4", "0", "Bad Name", "zen", "", "Asia/Colombo", "", 1, True, "a", "b", "a", "a")
        r = self.agent(None, ui)._tool_install_form()
        self.assertTrue(r["installed"])
        text = (Path(r["files"]) / "configuration.nix").read_text()
        self.assertIn("programs.aimode.desktop.enable = true;", text)
        self.assertIn("users.users.zen", text)

    def test_manual_form_makes_room(self):
        for answers, mode in (((0, 0, "60"), "shrink"), ((1, 0), "replace")):
            word = True if mode == "shrink" else "nvme0n1p3"
            ui = FakeUI(*answers, 0, "zen", "", "Asia/Colombo", "", 0, word, "a", "a")
            with mock.patch.object(installer, "make_plan", wraps=make_plan) as plans:
                self.assertTrue(self.agent(None, ui, disks="full")._tool_install_form()["installed"])
            request = plans.call_args.args[0]
            self.assertEqual((request.mode, request.partition, request.take_gb), (mode, 3, 60 if mode == "shrink" else 0))
            self.assertEqual(ui.answers, [])

    def test_background_program_does_not_hang(self):
        code, _ = run("sleep 30 & echo $!", Level.CHANGE, timeout=5)
        self.assertEqual(code, 0)

    def test_timeout_long_output_and_no_key_in_env(self):
        self.assertIn("stopped after", run("exec sleep 30", Level.CHANGE, timeout=1)[1])
        out = run("seq 100000", Level.CHANGE)[1]
        self.assertTrue(len(out) < 9000 and out.endswith("100000\n"))
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "sekret"}):
            self.assertNotIn("sekret", run("env", Level.CHANGE)[1])

    def test_escape_codes_are_visible(self):
        self.assertEqual(clean("a\x1b[2Kb\rc\u202ed"), "a\\x1b[2Kb\\x0dc\\x202ed")

    def test_settings_are_private(self):
        state.save({"api_key": "k"})
        state.log("x")
        self.assertEqual(state.load(), {"api_key": "k"})
        for p in (state.config_path(), state.log_path()):
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_demo_install_from_a_sentence(self):
        ui = FakeUI(0, True, "p", "p")
        a = self.agent(provider.Demo(), ui)
        a.ask("take the rest of the space, user zen, colombo time, hyprland and docker, install the os")
        r = self.results(a)[-1]
        self.assertTrue(r["installed"], r)


def reply(*parts, reason="STOP"):
    return 200, {"candidates": [{"content": {"role": "model", "parts": list(parts)}, "finishReason": reason}]}


def call(name, args, **extra):
    return {"functionCall": {"name": name, "args": args, **extra}}


def listing(*names, **extra):
    return 200, {"models": [{"name": f"models/{n}", "supportedGenerationMethods": ["generateContent"]} for n in names], **extra}


BAD_KEY = 400, {"error": {"message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}}
GEMMA = "gemma-4-26b-a4b-it"


class NixOSTest(Isolated):
    def test_demo_uses_the_right_way_to_install(self):
        for system, word in (("NixOS 26.05", "nixos-rebuild switch"), ("Ubuntu 24.04", "apt-get")):
            a = self.agent(provider.Demo(), FakeUI(True, True))  # apt-get asks for each download
            with mock.patch("aimode_app.agent.system_info", lambda: {"system": system}):
                a.ask("install node and docker")
            self.assertIn(word, json.dumps(self.results(a)[1]["ran"]))


def lsblk(name="sda", size=60, parts=(), **kw):
    """One disk as lsblk prints it. parts: (start GB, size GB, type, format)."""
    base = {"model": "Test", "ro": False, "fstype": None, "label": None, "parttype": None, "partuuid": None,
            "pttype": "gpt" if parts else None, "mountpoints": [None], "start": None}
    children = [{**base, "name": f"{name}{i}", "type": "part", "size": int(length * GIB), "start": int(start * GIB) // 512,
                 "parttype": kind, "fstype": fmt, "partuuid": f"id-{i}"}
                for i, (start, length, kind, fmt) in enumerate(parts, 1)]
    return {**base, "name": name, "type": "disk", "size": size * GIB, **({"children": children} if children else {}), **kw}


BASIC = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
WINDOWS = [(0.001, 0.1, realdisk._ESP, "vfat"), (0.2, 20, BASIC, "ntfs"), (59, 0.5, BASIC, "ntfs")]


class RealDiskTest(Isolated):
    def disks(self, *devices):
        return realdisk.parse_disks({"blockdevices": list(devices)})

    def test_windows_and_the_gap_next_to_it(self):
        disk, = self.disks(lsblk(parts=WINDOWS))
        self.assertEqual([p.type for p in disk.partitions], ["esp", "windows", "other"])
        self.assertEqual((disk.systems, disk.largest_free_gb), (["Windows"], 38))
        plan = make_plan(make_request({**BASE, "disk": "sda", "swap_gb": 4}), [disk])
        self.assertEqual(plan.esp_id, "id-1")
        self.assertIn("by-partuuid/id-1", nix_config(plan))
        self.assertNotIn("id-1", json.dumps(disk.describe()))

    def test_swap_fits_the_disk(self):
        for size, swap, root in ((28, 4, 22), (24, 2, 20), (22, 0, 20), (40, 4, 34), (60, 8, 50)):
            with self.subTest(size=size):
                plan = make_plan(make_request({**BASE, "disk": "sda", "mode": "whole_disk"}), self.disks(lsblk(size=size)))
                self.assertEqual((plan.request.swap_gb, plan.new[-1][2]), (swap, root))
        with self.assertRaisesRegex(PlanError, "fits with 6 GB of swap"):
            make_plan(make_request({**BASE, "disk": "sda", "mode": "whole_disk", "swap_gb": 8}), self.disks(lsblk(size=28)))

    def test_empty_disk(self):
        disk, = self.disks(lsblk())
        self.assertEqual((disk.partitions, disk.largest_free_gb), ([], 59))

    def test_disks_in_use_or_unusable_are_left_out(self):
        used = lsblk("sdb", parts=[(1, 10, BASIC, "vfat")])
        used["children"][0]["mountpoints"] = ["/iso"]
        self.assertEqual(self.disks(used, lsblk("sdc", 4), lsblk("sdd", ro=True), lsblk("sr0", type="rom")), [])

    def test_data_without_partitions_is_not_called_empty(self):
        disk, = self.disks(lsblk(fstype="ext4"))
        self.assertEqual((disk.systems, disk.largest_free_gb), (["Another Linux"], 0))

    def test_old_partition_style_can_only_be_erased(self):
        disks = self.disks(lsblk(parts=[(0.001, 20, "0x7", "ntfs")], pttype="dos"))
        with self.assertRaisesRegex(PlanError, "MBR"):
            make_plan(make_request({**BASE, "disk": "sda"}), disks)
        make_plan(make_request({**BASE, "disk": "sda", "mode": "whole_disk"}), disks)

    def test_partition_ids_match_the_config(self):
        plan = make_plan(make_request({**BASE, "disk": "sda", "mode": "whole_disk"}), self.disks(lsblk()))
        files, config = "".join(repart_files(plan).values()), nix_config(plan)
        self.assertEqual(len(set(plan.ids)), 3)
        for one in plan.ids:
            self.assertIn(f"UUID={one}", files)
            self.assertIn(f"by-partuuid/{one}", config)

    def live(self, **kw):
        return system.System(True, True, "/src", "26.11", **kw)

    def test_a_changed_disk_stops_the_install(self):
        before, = self.disks(lsblk())
        plan = make_plan(make_request({**BASE, "disk": "sda", "mode": "whole_disk"}), [before])
        with mock.patch.object(realdisk, "list_disks", return_value=self.disks(lsblk(parts=WINDOWS))), \
                mock.patch.object(realdisk, "Runner") as runner, self.assertRaisesRegex(realdisk.InstallError, "nothing was touched"):
            realdisk.install(plan, "$y$x", FakeUI(), self.dir, self.live())
        runner.return_value.assert_not_called()

    def test_commands_for_each_kind_of_install(self):
        cases = [("whole_disk", WINDOWS, "force"), ("free_space", WINDOWS, "refuse"), ("free_space", (), "allow")]
        for mode, parts, empty in cases:
            with self.subTest(mode=mode, parts=bool(parts)):
                disks = self.disks(lsblk(parts=parts))
                plan = make_plan(make_request({**BASE, "disk": "sda", "mode": mode}), disks)
                with mock.patch.object(realdisk, "list_disks", return_value=disks), \
                        mock.patch.object(realdisk, "Runner") as runner, mock.patch.object(realdisk, "_bring_settings"):
                    realdisk.install(plan, "$y$x", FakeUI(), self.dir, self.live())
                ran = [" ".join(map(str, c.args)) for c in runner.return_value.call_args_list]
                self.assertIn(f"--empty={empty}", ran[0])
                self.assertIn("--dry-run=yes", ran[0])
                self.assertIn("--dry-run=no", ran[1])
                self.assertEqual(any("/mnt/efi" in c for c in ran), mode == "free_space" and bool(parts))
                self.assertIn("umount -R /mnt", ran)

    def test_partition_numbers_and_names_are_the_real_ones(self):
        device = lsblk("nvme0n1", 480, [(0.001, 0.1, realdisk._ESP, "vfat"), (1, 185, BASIC, "ntfs"), (187, 44, BASIC, "ntfs"), (231.5, 248, realdisk._APFS, None)])
        for part, number in zip(device["children"], (2, 3, 6, 7)):
            part.update(partn=number, label="New Volume" if number == 6 else None)
        disk, = self.disks(device)
        self.assertEqual([(p.number, p.note) for p in disk.partitions],
                         [(2, "Startup files"), (3, "Windows drive"), (6, 'Windows drive "New Volume"'), (7, "macOS")])
        self.assertEqual((disk.systems, disk.device(6)), (["Windows", "macOS"], "nvme0n1p6"))
        data = {**BASE, "partition": 6, "swap_gb": 0}
        look = lambda *_: installer.Contents(0.1, 2, looked=True)
        self.assertEqual(make_plan(make_request({**data, "mode": "replace"}), [disk], look=look).new[-1][2], 44)
        plan = make_plan(make_request({**data, "mode": "shrink", "take_gb": 30}), [disk], look=look)
        self.assertEqual((plan.new[-1][2], plan.keep % 1024 ** 2, plan.keep // GIB), (29, 0, 13))
        plan = make_plan(make_request({**data, "mode": "shrink"}), [disk], look=look)
        self.assertEqual(plan.new[-1][2], 39)  # half would be too tight for a system

    def test_only_the_chosen_partition_is_touched(self):
        disks = self.disks(lsblk(size=100, parts=[*WINDOWS, (59.6, 40, realdisk._APFS, "apfs")]))
        for mode in ("replace", "shrink"):
            for broken in (None, "copy", "real"):
                with self.subTest(mode=mode, broken=broken):
                    ran = []

                    def fake(*argv, **kw):
                        ran.append(" ".join(map(str, argv)))
                        on_copy = "rehearsal.img" in ran[-1]
                        if argv[0] == ("systemd-repart" if on_copy else "sfdisk") and broken == ("copy" if on_copy else "real"):
                            raise realdisk.InstallError("it broke")
                    data = {**BASE, "disk": "sda", "mode": mode, "partition": 2, "root_gb": 20, "swap_gb": 0}
                    disks[0].partitions[1].size_gb, disks[0].partitions[1].length = 40.0, 40 * GIB
                    plan = make_plan(make_request(data), disks, look=lambda *_: installer.Contents(1, 3, looked=True))
                    with mock.patch.object(realdisk, "list_disks", return_value=disks), mock.patch.object(realdisk, "Runner") as runner, \
                            mock.patch.object(realdisk, "_bring_settings"), mock.patch.object(realdisk, "_read", return_value=(0, b"label: gpt")):
                        runner.return_value.side_effect = fake
                        if broken:
                            with self.assertRaisesRegex(realdisk.InstallError, "nothing was changed" if broken == "copy" else "broke"):
                                realdisk.install(plan, "$y$x", FakeUI(), self.dir, self.live())
                        else:
                            realdisk.install(plan, "$y$x", FakeUI(), self.dir, self.live())
                    changes = [c for c in ran if "rehearsal.img" not in c and c.startswith(("sfdisk", "ntfsresize"))]
                    if broken == "copy":
                        self.assertEqual(changes, [])
                    elif mode == "replace":
                        self.assertEqual(changes, ["sfdisk --delete /dev/sda 2"])
                    else:
                        size = f"--size {plan.keep} /dev/sda2"
                        self.assertEqual(changes[:3], [f"ntfsresize --no-progress-bar --force --no-action {size}",
                                                       f"ntfsresize --no-progress-bar --force {size}", "sfdisk --partno 2 /dev/sda"])
                    self.assertEqual(any(c.startswith("mount") for c in ran), not broken)
                    self.assertFalse((self.dir / "rehearsal.img").exists())
                    self.assertTrue((self.dir / "partitions-before.txt").exists())

    def test_looking_into_a_windows_partition(self):
        disk, = self.disks(lsblk(parts=WINDOWS))
        info = "Current volume size: {} bytes (x)\nCurrent device size: 21474836480 bytes (x)\nYou might resize at 5368709120 bytes or"
        marked = "ERROR: Volume is scheduled for check.\nRun chkdsk /f and please try again, or see option -f."
        cases = [("fine", (0, info.format(21474832896)), None, b"", ""), ("shrunk before", (1, marked), 9999999, b"", ""),
                 ("marked by Windows", (1, marked), 21474832896, b"", "chkdsk"), ("asleep", (0, info.format(1)), None, b"hibr", "asleep"),
                 ("damaged", (1, "ERROR: Cluster accounting failed."), None, b"", "Cluster accounting failed")]
        for name, first, forced, sleep, why in cases:
            def fake(*argv, **_):
                if argv[0] == "ntfsls":
                    return 0, b"Windows\nUsers\nSystem Volume Information\n"
                if argv[0] == "ntfscat":
                    return int(not sleep), sleep
                code, text = (0, info.format(forced)) if "--force" in argv else first
                return code, text.encode()
            with self.subTest(name), mock.patch.object(realdisk, "_read", side_effect=fake):
                inside = realdisk.look(disk, disk.partitions[1])
                self.assertRegex(inside.why_not, why or "^$")
                self.assertEqual((inside.smallest_gb, inside.paused), (0 if why else 6, name == "asleep"))
                self.assertEqual((inside.items, inside.has_windows), (["Users", "Windows"], True))
        self.assertIn("only Windows", realdisk.look(disk, disk.partitions[0]).why_not)

    def test_nothing_interrupts_a_shrinking_partition(self):
        before = signal.getsignal(signal.SIGINT)
        with mock.patch("os.geteuid", return_value=0), realdisk._unstoppable():
            self.assertEqual(realdisk.Runner(FakeUI())("sh", "-c", "kill -INT $$; kill -HUP $$; kill -INT $PPID; echo finished"), "finished")
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_a_failed_step_unmounts_and_is_reported(self):
        disks = self.disks(lsblk())

        def fake(*argv, **_):
            if argv[0] == "nixos-install":
                raise realdisk.InstallError("nixos-install failed: no internet")
        data = {**BASE, "disk": "sda", "mode": "whole_disk"}
        a = Agent(ScriptedAI([("install_os", data)], "ok"), FakeUI(True, "pw", "pw"), [], {}, True, self.dir, self.live())
        with mock.patch.object(realdisk, "list_disks", return_value=disks), mock.patch.object(realdisk, "check"), \
                mock.patch.object(realdisk, "hash_password", return_value="$y$x"), mock.patch.object(realdisk, "Runner") as runner:
            runner.return_value.side_effect = fake
            a.ask("go, user zen")
        self.assertIn("no internet", self.results(a)[0]["error"])
        self.assertIn(mock.call("umount", "-R", "/mnt"), runner.return_value.call_args_list)
        self.assertNotIn("pw", json.dumps(a.messages))

    def test_a_failed_install_gives_the_free_space_back(self):
        disks = self.disks(lsblk(parts=WINDOWS))
        plan = make_plan(make_request({**BASE, "disk": "sda"}), disks)
        found = {"blockdevices": [{"partn": None, "partuuid": None, "children": [
            {"partn": 2, "partuuid": "id-2"}, {"partn": 4, "partuuid": plan.ids[0]}, {"partn": 5, "partuuid": plan.ids[1]}]}]}
        with mock.patch.object(realdisk, "list_disks", return_value=disks), mock.patch.object(realdisk, "Runner") as runner, \
                mock.patch("subprocess.run", return_value=mock.Mock(stdout=json.dumps(found))):
            runner.return_value.side_effect = [None, None, None, realdisk.InstallError("mount failed")] + [None] * 9
            with self.assertRaises(realdisk.InstallError):
                realdisk.install(plan, "$y$x", FakeUI(), self.dir, self.live())
        self.assertIn(mock.call("sfdisk", "--delete", "/dev/sda", 4, 5), runner.return_value.call_args_list)

    def test_only_the_live_system_can_install(self):
        a = Agent(ScriptedAI([("install_os", {**BASE, "disk": "sda"}), ("install_form", {})], "ok"), FakeUI(), [], {}, True,
                  self.dir, system.System(True, False, "/src", "26.11"))
        a.ask("go")
        self.assertTrue(all("error" in r for r in self.results(a)))

    def test_runner_reports_the_last_lines(self):
        with mock.patch("os.geteuid", return_value=0):
            run_step = realdisk.Runner(FakeUI())
            self.assertEqual(run_step("cat", stdin="hello\n"), "hello")
            with self.assertRaisesRegex(realdisk.InstallError, "sh failed: broken"):
                run_step("sh", "-c", "echo broken; exit 1", note="Trying")

    def test_system_file(self):
        self.assertFalse(system.load(self.dir / "none").ours)
        path = self.dir / "system.json"
        path.write_text('{"live": true, "source": "/src", "release": "26.11"}')
        self.assertEqual(system.load(path), self.live())


class GeminiTest(Isolated):
    """Against a local server that answers in the documented format."""
    def serve(self, *replies, model=None):
        seen, replies = [], list(replies)

        class H(http.server.BaseHTTPRequestHandler):
            def answer(self):
                size = int(self.headers.get("content-length") or 0)
                seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}, json.loads(self.rfile.read(size)) if size else None))
                code, data = replies.pop(0)
                self.send_response(code)
                self.end_headers()
                if "alt=sse" in self.path and code == 200:
                    for event in data if isinstance(data, list) else [data]:
                        self.wfile.write(b"data: " + json.dumps(event).encode() + b"\r\n\r\n")
                else:
                    self.wfile.write(json.dumps(data).encode())
            do_GET = do_POST = answer
            def log_message(self, *a): pass
        s = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return provider.Gemini("k", model, f"http://127.0.0.1:{s.server_port}"), seen

    def test_full_round_trip(self):
        first = [{"text": "hidden", "thought": True}, {**call("run_commands", {"summary": "look", "commands": ["uname"]}, id="g1"),
                 "thoughtSignature": "SIG"}, call("get_system_info", {})]
        client, seen = self.serve(reply(*first), reply({"text": "all good"}))
        ui = FakeUI()
        self.agent(client, ui).ask("hello")
        path, headers, body = seen[1]
        self.assertEqual(path, f"/models/{GEMMA}:streamGenerateContent?alt=sse")
        self.assertEqual(headers["x-goog-api-key"], "k")
        self.assertEqual([c["role"] for c in body["contents"]], ["user", "model", "user"])
        self.assertEqual(body["contents"][1]["parts"], first)  # sent back unchanged, signature included
        one, two = (p["functionResponse"] for p in body["contents"][2]["parts"])
        self.assertEqual((one["name"], one["id"], two["name"]), ("run_commands", "g1", "get_system_info"))
        self.assertIn("Linux", one["response"]["ran"][0]["output"])
        self.assertNotIn("id", two)
        self.assertNotIn("hidden", "".join(ui.seen))
        self.assertIn("all good", "".join(ui.seen))
        self.assertNotIn("additionalProperties", json.dumps(body))
        install = next(t for t in body["tools"][0]["functionDeclarations"] if t["name"] == "install_os")
        self.assertIn("packages", install["parameters"]["properties"])

    def test_answer_is_shown_in_pieces_and_joined(self):
        def piece(*parts, reason=None):
            return {"candidates": [{"content": {"parts": list(parts)}, **({"finishReason": reason} if reason else {})}]}
        signed = {"text": "", "thoughtSignature": "SIG"}
        client, seen = self.serve((200, [piece({"text": "hm", "thought": True}), piece({"text": "Hel"}), piece({"text": "lo"}),
                                         piece(signed, reason="STOP")]), reply({"text": "ok"}))
        ui = FakeUI()
        a = self.agent(client, ui)
        a.ask("one")
        self.assertEqual([s for s in ui.seen if s not in ("True", "False")], ["Hel", "lo", "<end>"])  # and not repeated
        a.ask("two")
        self.assertEqual(seen[1][2]["contents"][1]["parts"], [{"text": "hm", "thought": True}, {"text": "Hello"}, signed])

    def test_broken_stream_is_asked_again_and_never_run(self):
        half = {"candidates": [{"content": {"parts": [{"text": "I will"}, call("run_commands", {"summary": "s", "commands": ["uname"]})]}}]}
        for broken in ([half], [half, {"error": {"code": 503, "message": "overloaded"}}]):
            client, _ = self.serve((200, broken), reply({"text": "fine"}))
            ui = FakeUI()
            a = self.agent(client, ui)
            a.ask("go")
            self.assertEqual(self.results(a), [])
            shown = [s for s in ui.seen if s not in ("True", "False")]
            self.assertEqual((shown[0], shown[1], shown[3:]), ("I will", "<end>", ["fine", "<end>"]))
            self.assertIn("again...", shown[2])

    def test_stream_looks_like_say(self):
        text = ("Here is a fairly long sentence that has to wrap somewhere near the edge.\r\n\n- a list item that is also "
                "long enough to need a second line on screen\n  12. nested one\nbad \x1b[2Jcode  two spaces")
        ui = ShellUI()
        with mock.patch.object(ShellUI, "width", staticmethod(lambda: 40)):
            with contextlib.redirect_stdout(io.StringIO()) as want:
                ui.say("\n" + text)
            for size in (1, 3, 7, 500):
                with contextlib.redirect_stdout(io.StringIO()) as got:
                    for i in range(0, len(text), size):
                        ui.stream(text[i:i + size])
                    ui.stream("\n\n")
                    ui.stream_end()
                self.assertEqual(got.getvalue(), want.getvalue(), size)

    def test_waiting_is_explained_and_logged(self):
        client, _ = self.serve((503, {"error": {"message": "high demand"}}), reply({"text": "PRIVATE"}))
        client.key = "sekret"
        ui = FakeUI()
        self.agent(client, ui).ask("MYQUESTION")
        self.assertTrue(any("busy" in s for s in ui.seen))
        log = state.debug_path().read_text()
        self.assertIn("ERROR 503", log)
        self.assertIn("text came in 1 piece(s)", log)
        self.assertIn("high demand", log)
        for private in ("sekret", "PRIVATE", "MYQUESTION"):
            self.assertNotIn(private, log)
        self.assertEqual(state.debug_path().stat().st_mode & 0o777, 0o600)

    def test_silence_ends_with_an_error(self):
        client, seen = self.serve()
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")) as opened:
            ui = FakeUI()
            self.agent(client, ui).ask("hi")
        self.assertEqual(opened.call_count, 1)
        self.assertTrue(any("sent nothing" in s for s in ui.seen))
        self.assertIn("TimeoutError", state.debug_path().read_text())

    def test_a_bug_is_logged_and_does_not_end_the_session(self):
        with mock.patch("builtins.input", side_effect=["1", "1", "boom", "log", "exit"]), \
                mock.patch("getpass.getpass", return_value="x"), \
                mock.patch.object(cli.Agent, "ask", side_effect=RuntimeError("oops")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["--demo"]), 0)
        self.assertIn("went wrong inside aimode", out.getvalue())
        self.assertIn("RuntimeError: oops", out.getvalue().split("went wrong")[1])

    def test_stopping_midway_keeps_history_valid(self):
        q = call("ask_user", {"question": "q", "options": [{"label": "a", "detail": ""}]})
        client, seen = self.serve(reply(q), reply({"text": "ok"}))
        a = self.agent(client, FakeUI(Cancelled))
        a.ask("one")
        a.ask("two")
        self.assertIn("error", seen[1][2]["contents"][2]["parts"][0]["functionResponse"]["response"])

    def test_numbers_written_as_decimals(self):
        data = {**BASE, "swap_gb": 16.0}
        client, _ = self.serve(reply(call("install_os", data)), reply({"text": "ok"}))
        a = self.agent(client, FakeUI(True, "p", "p"))
        a.ask("go, user zen")
        self.assertTrue(self.results(a)[0]["installed"], self.results(a))

    def test_garbled_answers_are_retried(self):
        client, seen = self.serve((200, {"candidates": [{"finishReason": "MALFORMED_FUNCTION_CALL"}]}), reply(), reply({"text": "hi"}))
        self.assertEqual(client.send("s", [], [])[0][1]["text"], "hi")
        client, _ = self.serve(reply(), reply(), reply())
        with self.assertRaisesRegex(provider.ProviderError, "couldn't use"):
            client.send("s", [], [])

    def test_blocked_and_cut_off_answers(self):
        client, _ = self.serve((200, {"promptFeedback": {"blockReason": "SAFETY"}}), reply(call("run_commands", {}), reason="MAX_TOKENS"))
        self.assertEqual(client.send("s", [], []), ([], "refusal"))
        with self.assertRaisesRegex(provider.ProviderError, "too long"):
            client.send("s", [], [])

    def test_errors(self):
        client, _ = self.serve(BAD_KEY)
        with self.assertRaises(provider.ProviderError) as e:
            client.models()
        self.assertTrue(e.exception.bad_key)
        busy = {"error": {"message": "slow down", "details": [{"retryDelay": "7s"}]}}
        client, seen = self.serve((429, busy), (503, {}), listing(GEMMA))
        with mock.patch("time.sleep") as sleep:
            self.assertEqual(client.models(), [GEMMA])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [7, 2])
        client, seen = self.serve((429, {"error": {"message": "daily limit", "details": [{"retryDelay": "40000s"}]}}))
        with self.assertRaisesRegex(provider.ProviderError, "daily limit"):
            client.models()
        client, _ = self.serve((404, {"error": {"message": "x"}}))
        with self.assertRaisesRegex(provider.ProviderError, "Type model"):
            client.send("s", [], [])
        with self.assertRaisesRegex(provider.ProviderError, "look like"):
            provider.Gemini("a\nb").models()

    def test_model_list(self):
        page2 = listing(GEMMA, "gemini-2.5-flash", "gemini-2.5-flash-image", "gemini-embedding-001", "veo-9")
        client, seen = self.serve(listing("gemini-3.8-flash", "gemma-4-31b-it", "gemini-3.1-flash-tts", nextPageToken="a b"), page2)
        self.assertEqual(client.models(), [GEMMA, "gemma-4-31b-it", "gemini-3.8-flash", "gemini-2.5-flash"])
        self.assertIn("pageToken=a+b", seen[1][0])

    def setup_with(self, client, ui, config, model=None):
        def make(key, m):
            client.key, client.model = key, m or provider.DEFAULT_MODEL
            return client
        with mock.patch.object(provider, "Gemini", make):
            return setup.ai_key(ui, config, model)

    def test_key_from_env_file_then_pick_the_default(self):
        state.ENV_FILE.write_text("# mine\nexport GEMINI_API_KEY=\"filekey\"\n")
        client, seen = self.serve(listing("gemini-3.8-flash", GEMMA), listing("gemini-3.8-flash", GEMMA))
        config = {}
        self.setup_with(client, FakeUI(0), config)
        self.assertEqual((seen[0][1]["x-goog-api-key"], client.model, config), ("filekey", GEMMA, {"model": GEMMA}))
        self.setup_with(client, FakeUI(), config)  # second start asks nothing

    def test_environment_beats_the_file(self):
        state.ENV_FILE.write_text("GEMINI_API_KEY=filekey\n")
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "envkey"}):
            self.assertEqual(state.find_key({"api_key": "saved"})[0], "envkey")
        self.assertEqual(state.find_key({"api_key": "saved"})[0], "filekey")

    def test_typed_key_is_retried_then_saved(self):
        client, _ = self.serve(BAD_KEY, listing(GEMMA))
        config = {}
        self.setup_with(client, FakeUI(True, "typo", True, "goodkey", 0), config)
        self.assertEqual(state.load()["api_key"], "goodkey")

    def test_unreachable(self):
        client = provider.Gemini("k", url="http://127.0.0.1:9")
        ui = FakeUI(False, "k", 0, 2)  # hidden, type key, try again, continue without AI
        self.assertIsNone(self.setup_with(client, ui, {}))
        self.assertTrue(any("Couldn't reach" in s for s in ui.seen))

    def test_picker_pages_and_narrows(self):
        names = [f"gemini-{i}-flash" for i in range(20)]
        self.assertEqual(setup.pick_model(FakeUI(12, 0), {}, names), names[12])
        self.assertEqual(setup.pick_model(FakeUI("nope", "19"), {}, names), "gemini-19-flash")
        self.assertEqual(setup.pick_model(FakeUI("gemini-1-flash"), {}, names), "gemini-1-flash")
        self.assertEqual(setup.pick_model(FakeUI("gemini-1", 1), {}, names), "gemini-10-flash")


if __name__ == "__main__":
    unittest.main()
