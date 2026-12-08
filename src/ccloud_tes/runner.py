"""Runs each task on its own VM, and makes sure every VM is destroyed."""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .access import Access, AccessError, join_s3
from .api import ApiError, Busy, CarolinaCloud, Unreachable, redact
from .remote import Remote, RemoteError, SshDown, drop_key, funnel_config, make_key
from .sizing import Budget, Size, vm_size
from .store import TERMINAL, Store, now

log = logging.getLogger("ccloud_tes")

# VM states in which a task can't be running and won't resume by itself
DEAD = {"shut_off", "exited", "lost", "error", "deleting"}
# a new VM can be shut_off for a moment before its first boot
DEAD_AT_BOOT = DEAD - {"shut_off"}


@dataclass
class Settings:
    state_dir: Path
    tier: str = "general-purpose"
    max_hours: float = 24
    poll: float = 10  # seconds between reads of a running task's events
    boot_poll: float = 5
    boot_timeout: float = 900  # for the VM to boot and accept SSH
    setup_timeout: float = 2700
    lost_after: float = 1800  # how long SSH may fail while the API says the VM is running
    vm_record: float = 120  # how often to look for changes to a running VM's record
    settle: float = 60  # how long a VM we may have created can take to show up
    destroy_patience: float = 300  # report the result after this long, and keep destroying
    retry: float = 10


class Stopping(Exception):
    """The server is shutting down. Leave the VM running and resume on restart."""


class Canceled(Exception):
    pass


class Lost(Exception):
    """The VM disappeared or stopped under the task."""


class TaskFailed(Exception):
    """The task can't run. The message is for the user."""


class Job:
    def __init__(self, task_id: str, runner: Runner):
        self.id = task_id
        self.runner = runner
        self.wake = threading.Event()
        self.canceled = False
        self.ignore_cancel = False

    def check(self) -> None:
        if self.runner.stopping:
            raise Stopping
        if self.canceled and not self.ignore_cancel:
            raise Canceled

    def pause(self, seconds: float) -> None:
        self.check()
        if self.ignore_cancel:
            self.runner.stop_event.wait(seconds)
        else:
            self.wake.wait(seconds)
        self.check()


def public_url_only(text: str) -> str:
    """Remove query strings from URLs: signed links carry their signature there."""
    return re.sub(r"(https?://[^\s\"'?]+)\?[^\s\"']*", r"\1", text)


def apply_event(task_log: dict[str, Any], event: dict[str, Any]) -> str | None:
    """Add one Funnel event to a TES task log. Returns the new state if it changed."""
    kind = event.get("type")
    if kind == "TASK_STATE":
        return event.get("state")
    if kind == "TASK_START_TIME":
        task_log["start_time"] = event["startTime"]
    elif kind == "TASK_END_TIME":
        task_log["end_time"] = event["endTime"]
    elif kind == "TASK_OUTPUTS":
        task_log["outputs"] = [
            {
                "url": join_s3(*o["url"][5:].split("/", 1)),
                "path": o["path"],
                "size_bytes": str(o.get("sizeBytes", 0)),
            }
            for o in (event.get("outputs") or {}).get("value", [])
        ]
    elif kind == "SYSTEM_LOG":
        entry = event.get("systemLog") or {}
        if entry.get("level") in ("error", "warning"):
            fields = " ".join(f"{k}={v}" for k, v in (entry.get("fields") or {}).items())
            line = public_url_only(f"{entry['level']}: {entry.get('msg', '')} {fields}".strip())
            task_log.setdefault("system_logs", []).append(line)
    elif kind and kind.startswith("EXECUTOR_"):
        logs = task_log.setdefault("logs", [])
        index = int(event.get("index") or 0)
        while len(logs) <= index:
            logs.append({})
        key, field, default = {
            "EXECUTOR_START_TIME": ("start_time", "startTime", None),
            "EXECUTOR_END_TIME": ("end_time", "endTime", None),
            "EXECUTOR_EXIT_CODE": ("exit_code", "exitCode", 0),
            "EXECUTOR_STDOUT": ("stdout", "stdout", ""),
            "EXECUTOR_STDERR": ("stderr", "stderr", ""),
        }.get(kind, (None, None, None))
        if key:
            logs[index][key] = event.get(field, default)
    return None


class Runner:
    def __init__(
        self,
        store: Store,
        cloud: CarolinaCloud,
        access: Access,
        budget: Budget,
        settings: Settings,
        remote: Callable[[str, Path], Any] = Remote,
    ):
        self.store = store
        self.cloud = cloud
        self.access = access
        self.budget = budget
        self.settings = settings
        self.remote = remote
        self.stop_event = threading.Event()
        self._jobs: dict[str, Job] = {}
        self._threads: set[threading.Thread] = set()
        self._lock = threading.Lock()
        self._next_pricing = 0.0
        self._listing = threading.BoundedSemaphore(16)  # tasks sizing their inputs at once

    @property
    def stopping(self) -> bool:
        return self.stop_event.is_set()

    # control

    def start(self) -> None:
        """Pick up where the last server process stopped."""
        unfinished = self.store.unfinished()
        for vm in self.store.live_vms():
            self.budget.hold(vm["task_id"], Size(**vm["size"]))
            if vm["task_id"] not in unfinished:
                self._spawn(self._reap, Job(vm["task_id"], self))
        for task_id in unfinished:
            self.submit(task_id)

    def submit(self, task_id: str) -> None:
        job = Job(task_id, self)
        with self._lock:
            self._jobs[task_id] = job
        task = self.store.task(task_id)
        if task and task["cancel"]:
            job.canceled = True
        self._spawn(self._run, job)

    def cancel(self, task_id: str) -> None:
        self.store.request_cancel(task_id)
        with self._lock:
            job = self._jobs.get(task_id)
        if job:
            job.canceled = True
            job.wake.set()
            self.budget.wake()

    def stop(self) -> int:
        """Stop without touching VMs. Returns how many are still running."""
        self.stop_event.set()
        with self._lock:
            jobs, threads = list(self._jobs.values()), list(self._threads)
        for job in jobs:
            job.wake.set()
        self.budget.wake()
        deadline = time.monotonic() + 30
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        return len(self.store.live_vms())

    def _spawn(self, target: Callable[[Job], None], job: Job) -> None:
        def body() -> None:
            try:
                target(job)
            except Stopping:
                pass
            except Exception:
                log.exception("task %s: unexpected error", job.id)
            finally:
                with self._lock:
                    self._threads.discard(thread)

        thread = threading.Thread(target=body, name=f"task-{job.id}", daemon=True)
        with self._lock:
            self._threads.add(thread)
        thread.start()

    # one task

    def _run(self, job: Job) -> None:
        task = self.store.task(job.id)
        assert task
        task_log = task["log"]
        try:
            state = task_log.get("_final")  # decided before a restart, with the VM still to destroy
            if not state:
                state = self._outcome(job, task["request"], task_log)
                task_log["_final"] = state
                task_log.setdefault("end_time", now())
                self.store.set_state(job.id, self.store.task(job.id)["state"], task_log)
            job.ignore_cancel = True
            destroyed = self._destroy(job, self.settings.destroy_patience)
            task_log.pop("_final")
            self.store.set_state(job.id, state, task_log)
            log.info("task %s: %s", job.id, state)
        finally:
            with self._lock:
                self._jobs.pop(job.id, None)
        if not destroyed:
            self._reap(job)

    def _outcome(self, job: Job, request: dict[str, Any], task_log: dict[str, Any]) -> str:
        try:
            return self._execute(job, request, task_log)
        except Canceled:
            return "CANCELED"
        except Lost as e:
            message = str(e)
            preemptible = (request.get("resources") or {}).get("preemptible")
            state = "PREEMPTED" if preemptible else "SYSTEM_ERROR"
        except (TaskFailed, AccessError, ApiError, RemoteError, ValueError) as e:
            message, state = str(e), "SYSTEM_ERROR"
        except Stopping:
            raise
        except Exception as e:
            log.exception("task %s: internal error", job.id)
            message, state = f"internal error in ccloud-tes: {e!r}", "SYSTEM_ERROR"
        message = public_url_only(message)
        log.warning("task %s: %s", job.id, message)
        task_log.setdefault("system_logs", []).append(message)
        return state

    def _execute(self, job: Job, request: dict[str, Any], task_log: dict[str, Any]) -> str:
        job.check()
        vm = self.store.vm(job.id)
        if vm is None:
            with self._listing:
                job.check()
                size = vm_size(request.get("resources") or {}, self.access.input_bytes(request))
            self.budget.check(size)
            if not self.budget.acquire(job.id, size, job.wake):
                job.check()
            try:
                # saved before the VM is requested, so a crash can't orphan it
                self.store.add_vm(job.id, f"tes-{secrets.token_hex(8)}", asdict(size))
            except BaseException:
                self.budget.release(job.id)
                raise
            vm = self.store.vm(job.id)
            assert vm
        if vm["stage"] in ("new", "creating"):
            self._create(job, request, vm)
            vm = self.store.vm(job.id)
            assert vm
        if vm["stage"] == "booting":
            self.store.set_state(job.id, "INITIALIZING")
            self._boot(job, vm, task_log)
            vm = self.store.vm(job.id)
            assert vm
        remote = self.remote(vm["ssh"], self._keys(vm))
        if vm["stage"] == "setup":
            self._set_up(job, request, vm, remote)
        return self._watch(job, vm, remote, task_log)

    def _keys(self, vm: dict[str, Any]) -> Path:
        return self.settings.state_dir / "keys" / vm["name"]

    def _recorder(self, job: Job) -> Callable[[str, Any], None]:
        return lambda kind, data: self.store.record(job.id, kind, data)

    def _record_vm(self, job: Job, instance: dict[str, Any] | None, when: str = "") -> None:
        """Save the instance record whenever it differs from the last one saved."""
        if instance is None:
            return
        data = redact(instance)
        seen = [m["data"] for m in self.store.metadata(job.id) if m["kind"].startswith("vm")]
        if when or not seen or seen[-1] != data:
            self.store.record(job.id, f"vm_{when}" if when else "vm", data)

    def _create(self, job: Job, request: dict[str, Any], vm: dict[str, Any]) -> None:
        size, name = Size(**vm["size"]), vm["name"]
        resources = request.get("resources") or {}
        spec = {
            "resource_type": "vm",
            "distro": "ubuntu",
            "name": name,
            "n_vcpus": size.cpus,
            "mem_gib": size.ram,
            "disk_size_gib": size.disk,
            "cpu_tier": (resources.get("backend_parameters") or {}).get("ccloud_tier")
            or self.settings.tier,
            "public_key": make_key(self._keys(vm)),
            "password_auth": False,
            "wants_public_ipv4": False,
        }
        record = self._recorder(job)
        unsure = vm["stage"] == "creating"  # an earlier request may have succeeded unseen
        while True:
            job.check()
            if unsure:
                instance = self._look_for(job, name)
                if instance:
                    break
            self.store.update_vm(job.id, stage="creating")
            try:
                instance = self.cloud.create_vm(spec, record)
                break
            except Busy as e:
                log.info("task %s: waiting for room: %s", job.id, e)
                if not unsure:
                    self.store.update_vm(job.id, stage="new")
                job.pause(e.retry_after)
            except Unreachable as e:
                log.warning("task %s: %s", job.id, e)
                unsure = True
            except ApiError:
                # the name is random, so if it's taken, an earlier request of ours took it
                instance = self.cloud.get_vm(name) if unsure else None
                if instance:
                    break
                self.store.update_vm(job.id, stage="new")
                raise
        self.store.update_vm(job.id, stage="booting", created=time.time())
        self._record_vm(job, instance, "created")
        log.info("task %s: created VM %s", job.id, name)
        self._record_account(job)

    def _record_account(self, job: Job) -> None:
        """Save the account's limits and usage, and the price list if it has changed."""
        try:
            self.store.record(job.id, "account", redact(self.cloud.whoami()))
            if time.monotonic() >= self._next_pricing:
                self._next_pricing = time.monotonic() + 3600
                prices = self.cloud.pricing()
                seen = [m["data"] for m in self.store.metadata(None) if m["kind"] == "pricing"]
                if not seen or seen[-1] != prices:
                    self.store.record(None, "pricing", prices)
        except ApiError as e:
            log.warning("task %s: couldn't record account details: %s", job.id, e)

    def _look_for(self, job: Job, name: str) -> dict[str, Any] | None:
        """Wait for a VM that may or may not have been created."""
        deadline = time.monotonic() + self.settings.settle
        while True:
            try:
                instance = self.cloud.get_vm(name)
                if instance:
                    return instance
                if time.monotonic() >= deadline:
                    return None
            except ApiError as e:
                log.warning("task %s: %s", job.id, e)
                deadline = time.monotonic() + self.settings.settle
            job.pause(self.settings.boot_poll)

    def _instance(
        self, job: Job, vm: dict[str, Any], dead: set[str] = DEAD
    ) -> dict[str, Any] | None:
        """The VM's record, or None if the API can't say. Raises Lost if it's gone or stopped."""
        try:
            instance = self.cloud.get_vm(vm["name"], self._recorder(job))
        except ApiError as e:
            log.warning("task %s: %s", job.id, e)
            return None
        if instance is None:
            raise Lost(f"VM {vm['name']} no longer exists")
        self._record_vm(job, instance)
        if instance.get("state") in dead:
            raise Lost(f"VM {vm['name']} stopped (state {instance['state']})")
        return instance

    def _boot(self, job: Job, vm: dict[str, Any], task_log: dict[str, Any]) -> None:
        deadline = time.monotonic() + self.settings.boot_timeout
        problem = "it never reached the running state"
        while time.monotonic() < deadline:
            instance = self._instance(job, vm, DEAD_AT_BOOT)
            if instance and instance.get("state") == "running" and instance.get("ssh_command"):
                try:
                    self.remote(instance["ssh_command"], self._keys(vm)).ping()
                except (SshDown, RemoteError) as e:
                    problem = f"SSH failed: {e}"
                else:
                    self._summarize(task_log, instance)
                    self.store.set_state(job.id, "INITIALIZING", task_log)
                    self.store.update_vm(job.id, stage="setup", ssh=instance["ssh_command"])
                    return
            job.pause(self.settings.boot_poll)
        raise Lost(f"VM {vm['name']} wasn't ready in time: {problem}")

    @staticmethod
    def _summarize(task_log: dict[str, Any], instance: dict[str, Any]) -> None:
        keys = ("name", "host", "cpu_tier", "n_vcpus", "mem_gib", "disk_size_gib")
        keys += tuple(k for k in instance if k.endswith("_usd"))
        found = {f"vm_{k}": str(instance[k]) for k in keys if instance.get(k) is not None}
        task_log.setdefault("metadata", {}).update(found)

    def _set_up(self, job: Job, request: dict[str, Any], vm: dict[str, Any], remote: Any) -> None:
        deadline = time.monotonic() + self.settings.setup_timeout
        while True:
            job.check()
            try:
                remote.setup()
                seconds = int(self.settings.max_hours * 3600)
                task, creds = self.access.worker_task(job.id, request, seconds)
                bucket = self.access.bucket
                config = funnel_config(bucket.endpoint, bucket.region)
                remote.start({"task": task, "config": config, "env": creds})
                self.store.update_vm(job.id, stage="started")
                return
            except SshDown as e:
                log.warning("task %s: %s", job.id, e)
                self._instance(job, vm)
                if time.monotonic() > deadline:
                    raise Lost(f"lost contact with VM {vm['name']} during setup: {e}") from e
                job.pause(self.settings.retry)

    def _watch(self, job: Job, vm: dict[str, Any], remote: Any, task_log: dict[str, Any]) -> str:
        offset = vm["event_offset"]
        state = self.store.task(job.id)["state"]
        worker_state = task_log.get("_worker")
        down_since: float | None = None
        next_record = 0.0
        while True:
            job.check()
            if time.time() > vm["created"] + self.settings.max_hours * 3600:
                raise TaskFailed(f"task passed the {self.settings.max_hours:g} hour limit per VM")
            try:
                reply = remote.poll(offset)
            except (SshDown, RemoteError, ValueError) as e:
                log.warning("task %s: can't read progress: %s", job.id, e)
                if self._instance(job, vm) is None:
                    down_since = None  # the API is unreachable too, so the fault may be ours
                elif down_since is None:
                    down_since = time.monotonic()
                elif time.monotonic() - down_since > self.settings.lost_after:
                    raise Lost(f"lost contact with VM {vm['name']}: {e}") from e
                job.pause(self.settings.poll)
                continue
            down_since = None
            events = [json.loads(line) for line in reply["events"].splitlines() if line.strip()]
            for event in events:
                changed = apply_event(task_log, event)
                if changed:
                    worker_state = task_log["_worker"] = changed
                if event.get("type") == "SYSTEM_LOG":
                    self.store.record(
                        job.id, "worker_log", json.loads(public_url_only(json.dumps(event)))
                    )
            if worker_state == "RUNNING":
                state = "RUNNING"  # the worker's final state isn't ours until the VM is gone
            if events:
                offset = reply["offset"]
                self.store.save_progress(job.id, state, task_log, offset)
            if reply["more"]:
                continue
            if reply["result"] is not None:
                return self._conclude(job, reply["result"], worker_state, task_log)
            if not reply["alive"]:
                raise Lost(f"the worker on VM {vm['name']} stopped without a result")
            if time.monotonic() >= next_record:
                self._instance(job, vm)
                next_record = time.monotonic() + self.settings.vm_record
            job.pause(self.settings.poll)

    def _conclude(
        self, job: Job, result: dict[str, Any], state: str | None, task_log: dict[str, Any]
    ) -> str:
        task_log.pop("_worker", None)
        usage = result.get("usage") or {}
        self.store.record(job.id, "usage", usage)
        task_log.setdefault("metadata", {}).update({k: str(v) for k, v in usage.items()})
        if result.get("error"):
            raise TaskFailed(result["error"])
        if state not in TERMINAL:
            raise TaskFailed(f"the worker exited early ({result.get('exit')}): {result.get('log')}")
        return state

    # destroying VMs

    def _destroy(self, job: Job, patience: float | None) -> bool:
        """Delete the task's VM and confirm it's gone. Returns False if patience runs out."""
        vm = self.store.vm(job.id)
        if vm is None or vm["stage"] == "gone":
            self.budget.release(job.id)
            return True
        started = time.monotonic()
        settle_until = started + (self.settings.settle if vm["stage"] == "creating" else 0)
        failures, recorded = 0, False
        while vm["stage"] != "new":
            try:
                instance = self.cloud.get_vm(vm["name"])
                if instance is None:
                    if time.monotonic() >= settle_until:
                        break
                else:
                    settle_until = started  # it has shown up, so once it's gone, it's gone
                    if not recorded:
                        self._record_vm(job, instance, "deleting")
                        recorded = True
                    if instance.get("state") != "deleting":
                        self.cloud.delete_vm(vm["name"], self._recorder(job))
            except ApiError as e:
                failures += 1
                level = logging.ERROR if failures >= 3 else logging.WARNING
                log.log(level, "VM %s isn't destroyed yet, will retry: %s", vm["name"], e)
            if patience is not None and time.monotonic() - started > patience:
                log.error("VM %s is still there and may be billing; still retrying", vm["name"])
                return False
            job.pause(self.settings.boot_poll if not failures else self.settings.retry)
        drop_key(self._keys(vm))
        self.store.record(job.id, "vm_gone", {"name": vm["name"]})
        self.store.update_vm(job.id, stage="gone")
        self.budget.release(job.id)
        return True

    def _reap(self, job: Job) -> None:
        job.ignore_cancel = True
        self._destroy(job, None)
