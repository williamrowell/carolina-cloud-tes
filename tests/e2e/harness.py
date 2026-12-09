"""A fake Carolina Cloud API that starts an Apple container for each VM, and VersityGW as the bucket."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from ccloud_tes.access import s3_client

VM_IMAGE = "ccloud-tes-test-vm"
S3_IMAGE = "docker.io/versity/versitygw:v1.12.0"
BUCKET = "bkt"


def container(*args: str, check: bool = True) -> str:
    done = subprocess.run(["container", *args], capture_output=True, text=True)
    if check and done.returncode:
        raise RuntimeError(f"container {args[0]} failed: {done.stderr}")
    return done.stdout


def address(name: str) -> str:
    found = json.loads(container("inspect", name))[0]
    text = json.dumps(found)
    for key in ('"ipv4Address": "', '"address": "'):
        if key in text:
            return text.split(key)[1].split('"')[0].split("/")[0]
    raise RuntimeError(f"no address for {name}: {text}")


def remove(name: str) -> None:
    container("stop", "--time", "1", name, check=False)
    container("delete", "--force", name, check=False)


class Cloud:
    def __init__(self, endpoint: str, access_key: str, secret_key: str):
        self.vms: dict[str, dict] = {}
        self.specs: list[dict] = []
        self.keys = {"access_key": access_key, "secret_key": secret_key}
        self.endpoint = endpoint
        self.disk = ""  # size of new VMs' task folder, such as "600m". Empty: no limit.
        cloud = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def reply(self, status: int, body: object = None) -> None:
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                path = self.path.strip("/").split("/")[1:]
                if path == ["whoami"]:
                    caps = {"cpus": 6, "ram": 12, "disk": 1000}
                    self.reply(200, {"limits": {"account_caps": caps}, "usage": {}})
                elif path == ["pricing"]:
                    self.reply(200, {"vcpu_hourly_usd": 0.01})
                elif path == ["buckets"]:
                    found = {"id": 1, "bucket_name": BUCKET, "endpoint_url": cloud.endpoint}
                    self.reply(200, {"buckets": [{**found, "storage_class": "B"}]})
                elif path == ["buckets", "1", "keys"]:
                    self.reply(
                        200, {**cloud.keys, "bucket_name": BUCKET, "endpoint_url": cloud.endpoint}
                    )
                elif path[0] == "instance" and path[1] in cloud.vms:
                    self.reply(200, cloud.vms[path[1]])
                else:
                    self.reply(404, {"detail": "not found"})

            def do_POST(self) -> None:
                spec = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.reply(201, cloud.create(spec))

            def do_DELETE(self) -> None:
                name = self.path.strip("/").split("/")[2]
                if name not in cloud.vms:
                    self.reply(404, {"detail": "not found"})
                    return
                cloud.destroy(name)
                self.reply(204)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/api/"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def create(self, spec: dict) -> dict:
        self.specs.append(spec)
        vm = {k: v for k, v in spec.items() if k != "public_key"}
        vm |= {"state": "provisioning", "ssh_command": None, "hourly_cost_usd": 0.03}
        vm |= {"host": "mac", "original_ccloud_password": "hunter2"}
        self.vms[spec["name"]] = vm
        threading.Thread(target=self._boot, args=(spec, vm), daemon=True).start()
        return dict(vm)

    def _boot(self, spec: dict, vm: dict) -> None:
        name = spec["name"]
        try:
            args = ["--cpus", "2", "--memory", "2G", "--dns", "1.1.1.1", "--cap-add", "ALL"]
            env = ["--env", f"PUBLIC_KEY={spec['public_key']}", "--env", f"DISK={self.disk}"]
            container("run", "-d", "--name", name, *args, *env, VM_IMAGE)
            vm.update(ssh_command=f"ssh -p 22 ccloud@{address(name)}", state="running")
        except (RuntimeError, ValueError) as e:
            print(f"VM {name} failed to start: {e}", file=sys.stderr)
            vm["state"] = "error"
        if name not in self.vms:  # destroyed while starting
            remove(name)

    def destroy(self, name: str) -> None:
        remove(name)
        self.vms.pop(name, None)


class Stack:
    """The bucket, the fake API and a real ccloud-tes server process."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.state = folder / "state"
        container("build", "--dns", "1.1.1.1", "-t", VM_IMAGE, str(Path(__file__).parent / "vm"))
        self.bucket_server = f"ccloud-tes-test-s3-{secrets.token_hex(3)}"
        user, password = "testaccess", "testsecret123"
        env = ["--env", f"ROOT_ACCESS_KEY={user}", "--env", f"ROOT_SECRET_KEY={password}"]
        serve = "mkdir -p /srv/s3 && exec versitygw --port :9000 --health /healthz posix /srv/s3"
        run = ["run", "-d", "--name", self.bucket_server, *env, "--entrypoint", "sh"]
        container(*run, S3_IMAGE, "-c", serve)
        self.endpoint = f"http://{address(self.bucket_server)}:9000"
        self.s3 = s3_client(self.endpoint, "us-east-1", user, password)
        self._wait(lambda: httpx.get(f"{self.endpoint}/healthz").is_success)
        self.s3.create_bucket(Bucket=BUCKET)
        self.cloud = Cloud(self.endpoint, user, password)
        self.env = {
            **os.environ,
            "CCLOUD_API_KEY": "fake",  # never the real key
            "AWS_ACCESS_KEY_ID": user,
            "AWS_SECRET_ACCESS_KEY": password,
            "AWS_ENDPOINT_URL": self.endpoint,
            "AWS_REGION": "us-east-1",
            "AWS_DEFAULT_REGION": "us-east-1",
        }
        self.port = 18787
        self.service = f"http://127.0.0.1:{self.port}/ga4gh/tes/v1/"
        self.server: subprocess.Popen | None = None
        self.start_server()
        self.token = self.cli("token").stdout.strip()
        self.env["CCLOUD_TES_TOKEN"] = self.token

    @staticmethod
    def _wait(ready, seconds: float = 60) -> None:
        deadline = time.monotonic() + seconds
        while True:
            try:
                if ready():
                    return
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("timed out")
            time.sleep(0.3)

    def command(self, name: str, *args: str) -> list[str]:
        where = [] if name in ("token", "show") else ["--api-url", self.cloud.url]
        program = [sys.executable, "-m", "ccloud_tes", name, "--state-dir", str(self.state)]
        return [*program, *where, *args]

    def cli(self, name: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        done = subprocess.run(
            self.command(name, *args), env=self.env, capture_output=True, text=True
        )
        assert not check or done.returncode == 0, done.stderr
        return done

    def start_server(self) -> None:
        args = ["--bucket", BUCKET, "--vm-credentials", "bucket", "--port", str(self.port)]
        with open(self.folder / "server.log", "a") as log:
            self.server = subprocess.Popen(
                self.command("serve", *args, "--poll", "1"), env=self.env, stdout=log, stderr=log
            )
        self._wait(lambda: httpx.get(self.service + "service-info").status_code == 401)

    def stop_server(self) -> None:
        if self.server:
            self.server.terminate()
            self.server.wait(60)
            self.server = None

    def tasks(self) -> list[dict]:
        headers = {"Authorization": f"Bearer {self.token}"}
        params = {"view": "FULL"}
        return httpx.get(self.service + "tasks", params=params, headers=headers).json()["tasks"]

    def submit(self, task: dict) -> str:
        headers = {"Authorization": f"Bearer {self.token}"}
        reply = httpx.post(self.service + "tasks", json=task, headers=headers)
        assert reply.is_success, reply.text
        return reply.json()["id"]

    def keys(self, prefix: str = "") -> list[str]:
        found = self.s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", [])
        return [o["Key"] for o in found]

    def close(self) -> None:
        self.stop_server()
        for name in list(self.cloud.vms):
            self.cloud.destroy(name)
        self.cloud.http.shutdown()
        remove(self.bucket_server)
