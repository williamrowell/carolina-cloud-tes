"""Set up a VM over SSH and run the worker on it."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

HOME = "/var/lib/ccloud-tes"


class SshDown(Exception):
    """The connection failed. Says nothing about whether the command ran."""


class RemoteError(Exception):
    """A command ran on the VM and failed."""


def make_key(folder: Path) -> str:
    """Create a key pair for one VM if there isn't one yet, and return the public key."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = folder / "id_ed25519"
    if not key.with_suffix(".pub").exists():
        key.unlink(missing_ok=True)
        command = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ccloud-tes"]
        subprocess.run([*command, "-f", str(key)], check=True, stdin=subprocess.DEVNULL)
    return key.with_suffix(".pub").read_text().strip()


def drop_key(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def ssh_target(ssh_command: str) -> list[str]:
    """Turn the API's `ssh -p 30140 ccloud@login.carolinacloud.io` into ssh arguments."""
    words = shlex.split(ssh_command)
    args: list[str] = []
    if "-p" in words:
        args = ["-p", str(int(words[words.index("-p") + 1]))]
    host = next((w for w in words if "@" in w and not w.startswith("-")), None)
    if not host:
        raise RemoteError(f"unexpected ssh_command from the API: {ssh_command!r}")
    return [*args, "--", host]


class Remote:
    def __init__(self, ssh_command: str, folder: Path):
        options = {
            "BatchMode": "yes",
            "IdentitiesOnly": "yes",
            "StrictHostKeyChecking": "accept-new",
            "UserKnownHostsFile": f'"{folder / "known_hosts"}"',
            "ConnectTimeout": "15",
            "ServerAliveInterval": "15",
            "ServerAliveCountMax": "4",
            "LogLevel": "ERROR",
        }
        self._ssh = ["ssh", "-F", "/dev/null", "-i", str(folder / "id_ed25519")]
        for key, value in options.items():
            self._ssh += ["-o", f"{key}={value}"]
        self._ssh += ssh_target(ssh_command)

    def _run(self, command: str, stdin: str = "", timeout: float = 120) -> str:
        try:
            done = subprocess.run(
                [*self._ssh, command],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise SshDown(f"no answer from the VM within {timeout:.0f} s") from e
        if done.returncode == 255:
            raise SshDown(done.stderr.strip() or "ssh failed")
        if done.returncode:
            tail = done.stderr.strip()[-2000:]
            raise RemoteError(f"command failed on the VM (exit {done.returncode}): {tail}")
        return done.stdout

    def ping(self) -> None:
        self._run("true", timeout=30)

    def setup(self) -> None:
        files = resources.files("ccloud_tes")
        script = files.joinpath("setup.sh").read_text()
        # a file, not `bash -s`: programs the script starts could otherwise read the rest of it
        load = 'f=$(mktemp) && cat >"$f" && sudo -n bash "$f" </dev/null; c=$?; rm -f "$f"; exit $c'
        self._run(load, script, timeout=1800)
        agent = files.joinpath("agent.py").read_text()
        self._run(f"sudo -n sh -c 'cat > {HOME}/agent.py'", agent)

    def start(self, job: dict[str, Any]) -> None:
        self._run(f"sudo -n python3 {HOME}/agent.py start", json.dumps(job))

    def poll(self) -> dict[str, Any]:
        return json.loads(self._run(f"sudo -n python3 {HOME}/agent.py poll"))
