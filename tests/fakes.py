"""In-memory stand-ins for Carolina Cloud, a VM and a bucket."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from botocore.exceptions import ClientError

from ccloud_tes.access import Bucket
from ccloud_tes.api import CarolinaCloud
from ccloud_tes.remote import SshDown
from ccloud_tes.runner import Runner, Settings
from ccloud_tes.sizing import Budget
from ccloud_tes.store import TERMINAL, Store


class FakeCloud:
    """The REST API. Put responses or exceptions in `on_create` / `on_delete` to inject faults."""

    def __init__(self):
        self.vms: dict[str, dict] = {}
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self.on_create: list = []
        self.on_delete: list = []
        self.down = False
        self.initial_state = "running"
        self.lock = threading.RLock()

    def client(self) -> CarolinaCloud:
        transport = httpx.MockTransport(self.handle)
        return CarolinaCloud("key", "http://cloud/api/", transport=transport)

    def add(self, spec: dict) -> dict:
        vm = {
            **{k: v for k, v in spec.items() if k != "public_key"},
            "uuid": "u-" + spec["name"],
            "state": self.initial_state,
            "host": "host-7",
            "owner_email": "someone@example.com",
            "original_ccloud_password": "hunter2",
            "hourly_cost_usd": 0.05,
            "ssh_command": f"ssh -p 30140 ccloud@{spec['name']}",
        }
        self.vms[spec["name"]] = vm
        return vm

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            if self.down:
                raise httpx.ConnectError("down")
            path = request.url.path.removeprefix("/api/").strip("/")
            if path == "whoami":
                return httpx.Response(200, json={"email": "e", "limits": {}, "api_key": "key"})
            if path == "pricing":
                return httpx.Response(200, json={"vcpu": 0.01})
            if request.method == "POST":
                spec = json.loads(request.content)
                self.created.append(spec)
                fault = self.on_create.pop(0) if self.on_create else None
                if callable(fault):
                    fault = fault(spec)
                if isinstance(fault, Exception):
                    raise fault
                if fault:
                    return fault
                if spec["name"] in self.vms:
                    return httpx.Response(400, json={"name": ["taken"]})
                return httpx.Response(201, json={**self.add(spec), "state": "provisioning"})
            name = path.split("/")[1]
            if name not in self.vms:
                return httpx.Response(404, json={"detail": "not found"})
            if request.method == "DELETE":
                fault = self.on_delete.pop(0) if self.on_delete else None
                if fault:
                    return fault
                self.deleted.append(name)
                del self.vms[name]
                return httpx.Response(204)
            return httpx.Response(200, json=self.vms[name])


def status() -> dict:
    """A worker that's running its only container."""
    return {
        "state": "RUNNING",
        "start_time": "2026-01-01T00:00:00Z",
        "steps": [{"time": "2026-01-01T00:00:00Z", "step": "pulling images"}],
        "executors": [{"start_time": "2026-01-01T00:00:01Z", "stdout": "", "stderr": "working\n"}],
        "notes": ["see https://b.example/k?X-Amz-Signature=SECRET"],
    }


class FakeVms:
    """What's on the VMs, shared by every connection. Stands in for the Remote class."""

    def __init__(self):
        self.status = status()
        self.result: dict | None = None
        self.alive = True
        self.down = False
        self.setup_faults: list[Exception] = []
        self.setups = 0
        self.jobs: list[dict] = []

    def __call__(self, ssh_command: str, folder: Path) -> FakeVms:
        return self

    def _check(self) -> None:
        if self.down:
            raise SshDown("connection refused")

    def ping(self) -> None:
        self._check()

    def setup(self) -> None:
        self._check()
        self.setups += 1
        if self.setup_faults:
            raise self.setup_faults.pop(0)

    def start(self, job: dict) -> None:
        self._check()
        self.jobs.append(job)

    def poll(self) -> dict:
        self._check()
        reply = {"alive": self.alive, "result": self.result, "status": self.status}
        return json.loads(json.dumps(reply))

    def finish(self, state: str = "COMPLETE", code: int = 0) -> None:
        end = {"end_time": "2026-01-01T00:00:02Z"}
        executor = {**self.status["executors"][0], **end, "exit_code": code}
        self.status = {**self.status, **end, "executors": [executor]}
        outputs = [{"path": "/w/a b.txt", "key": "out/a b.txt", "size": 3}]
        usage = {"peak_memory_bytes": 123}
        self.result = {"state": state, "outputs": outputs, "usage": usage, "linked_inputs": {}}


class FakeAccess:
    bucket = Bucket("bkt", "https://acct.r2.cloudflarestorage.com", "auto", "AK", "SK")
    size = 0

    def __init__(self):
        self.checks: list = []  # what each check of the outputs finds, or raises

    def input_bytes(self, request: dict) -> int:
        return self.size

    def worker_task(self, task_id: str, request: dict, seconds: int):
        return {"id": task_id, "executors": request["executors"]}, {"access_key": "x"}

    def lost(self, request: dict, uploaded: list[dict]) -> list[str]:
        found = self.checks.pop(0) if self.checks else []
        if isinstance(found, Exception):
            raise found
        return found


class FakeS3:
    """The few S3 calls that `clean` and the miniwdl plugin make."""

    def __init__(self, objects: dict[str, bytes] | None = None):
        self.objects = dict(objects or {})
        self.modified = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def get_paginator(self, name: str) -> FakeS3:
        return self

    def paginate(self, Bucket: str, Prefix: str):
        found = [
            {"Key": k, "Size": len(v), "LastModified": self.modified}
            for k, v in sorted(self.objects.items())
            if k.startswith(Prefix)
        ]
        return [{"Contents": found[i : i + 2]} for i in range(0, len(found), 2)] or [{}]

    def head_object(self, Bucket: str, Key: str) -> dict:
        if Key not in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def delete_objects(self, Bucket: str, Delete: dict) -> dict:
        for item in Delete["Objects"]:
            del self.objects[item["Key"]]
        return {}


TASK = {
    "name": "hello",
    "executors": [{"image": "ubuntu", "command": ["true"], "ignore_error": True}],
    "tags": {"group": "g1"},
}


class Rig:
    """A runner with fakes around it, which can be restarted on the same state folder."""

    def __init__(self, folder: Path, **settings):
        self.folder = folder
        self.cloud, self.vms, self.access = FakeCloud(), FakeVms(), FakeAccess()
        self.budget = (128, 256, 1000)
        defaults = {"poll": 0.01, "boot_poll": 0.01, "retry": 0.01, "settle": 0.05}
        defaults |= {"boot_timeout": 0.5, "lost_after": 0.2, "destroy_patience": 0.1}
        self.settings = Settings(folder, **(defaults | settings))
        self.boot()

    def boot(self) -> None:
        self.store = Store(self.folder / "tasks.db")
        client, budget = self.cloud.client(), Budget(*self.budget)
        self.runner = Runner(self.store, client, self.access, budget, self.settings, self.vms)
        self.runner.start()

    def restart(self, meanwhile=lambda: None) -> None:
        self.runner.stop()
        meanwhile()
        self.boot()

    def submit(self, task_id: str = "t1", **resources) -> str:
        self.store.add_task(task_id, {**TASK, "resources": resources})
        self.runner.submit(task_id)
        return task_id

    def until(self, condition, what: str = "condition") -> None:
        deadline = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < deadline, f"timed out waiting for {what}"
            time.sleep(0.005)

    def state(self, task_id: str = "t1") -> str:
        return self.store.task(task_id)["state"]

    def reach(self, state: str, task_id: str = "t1") -> dict:
        def there() -> bool:
            current = self.state(task_id)
            assert current == state or current not in TERMINAL, (current, self.store.task(task_id))
            return current == state

        self.until(there, state)
        return self.store.task(task_id)
