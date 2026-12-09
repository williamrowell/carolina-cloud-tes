"""miniwdl container backend that runs each task through a TES server and an S3 bucket."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, ClassVar

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from WDL import Error, Type, Value
from WDL._util import StructuredLogMessage as _
from WDL.runtime import config
from WDL.runtime.error import Interrupted, Terminated
from WDL.runtime.task_container import TaskContainer

from .access import join_s3, list_keys, s3_client, split_s3
from .clean import MINIWDL_MARK, OUTPUTS_FILE
from .store import LINKED_INPUTS, TERMINAL

GIB = 1024**3
DEFAULT_MEMORY = 2 * GIB
UNITS = {"": GIB, "K": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4}
UNITS |= {"KI": 1024, "MI": 1024**2, "GI": GIB, "TI": 1024**4}


def parse_disks(specs: list[str]) -> tuple[int, list[str]]:
    """Return the total bytes and the mount points asked for by runtime.disks.

    Accepts the WDL forms ("100", "100 GiB", "/mnt/data 100 GiB") and Cromwell's
    ("local-disk 100 SSD", several separated by commas).
    """
    total, mounts = 0, []
    for spec in (part.strip() for text in specs for part in text.split(",")):
        match = re.fullmatch(
            r"(?:(?P<where>/\S*|local-disk)\s+)?(?P<size>\d+(?:\.\d+)?)\s*"
            r"(?:(?P<unit>[KMGT]i?)?B?)?(?:\s*(?:SSD|HDD|LOCAL))?",
            spec,
            re.IGNORECASE,
        )
        if not match:
            raise Error.RuntimeError(f"invalid setting of runtime.disks: {spec!r}")
        total += int(float(match["size"]) * UNITS[(match["unit"] or "").upper()])
        if match["where"] and match["where"].startswith("/"):
            mounts.append(match["where"])
    return total, mounts


def new_text(before: str, after: str) -> str:
    """Find what was added to a log, given two snapshots of its last few kilobytes."""
    for start in range(len(before)):
        if after.startswith(before[start:]):
            return after[len(before) - start :]
    return after


def identity(path: str | Path) -> tuple[int, int, int, int]:
    """Identifies a file's contents, including through hard links and symlinks."""
    st = os.stat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


class Storage:
    """Task files in the bucket. Shared by every task in the process."""

    def __init__(self, url: str, endpoint: str | None, region: str | None):
        self.bucket, prefix = split_s3(url)
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        if not self.prefix:
            raise Error.RuntimeError("[tes] storage needs a folder, like s3://my-bucket/miniwdl/")
        self.s3 = s3_client(endpoint, region)
        self._urls: dict[tuple[int, int, int, int], str] = {}
        self._locks: dict[Any, threading.Lock] = {}
        self._lock = threading.Lock()

    def _only_one(self, key: Any) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(key, threading.Lock())

    def upload(self, path: str) -> str:
        """Return the URL of a file's contents in the bucket, uploading them if needed."""
        ident = identity(path)
        with self._only_one(ident):
            if ident not in self._urls:
                digest = hashlib.sha256()
                with open(path, "rb") as f:
                    while block := f.read(1 << 20):
                        digest.update(block)
                key = f"{self.prefix}inputs/{digest.hexdigest()}"
                with self._only_one(key):
                    if not self._exists(key):
                        self.s3.upload_file(path, self.bucket, key)
                self._urls[ident] = join_s3(self.bucket, key)
            return self._urls[ident]

    def _exists(self, key: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError as e:
            if e.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return False
            raise

    def download(self, key: str, path: str) -> None:
        """Download a task's output, and remember it so it's never uploaded again."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.s3.download_file(self.bucket, key, path)
        self._urls[identity(path)] = join_s3(self.bucket, key)

    def download_folder(self, prefix: str, folder: str) -> None:
        files = []
        for obj in list_keys(self.s3, self.bucket, prefix):
            rel = obj["Key"][len(prefix) :]
            if not rel or rel.endswith("/"):
                continue
            if rel.startswith("/") or ".." in rel.split("/"):
                raise Error.RuntimeError(f"unsafe output file name: {rel}")
            files.append((obj["Key"], os.path.join(folder, rel)))
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda f: self.download(*f), files))


class TesContainer(TaskContainer):
    _storage: ClassVar[Storage]
    _http: ClassVar[httpx.Client]
    _poll: ClassVar[float]

    @classmethod
    def global_init(cls, cfg: config.Loader, logger: logging.Logger) -> None:
        def option(name: str) -> str | None:
            return cfg.get("tes", name) if cfg.has_option("tes", name) else None

        service, storage = option("service"), option("storage")
        if not service or not storage:
            raise Error.RuntimeError("set service and storage in the [tes] section of miniwdl.cfg")
        token = os.environ.get("CCLOUD_TES_TOKEN")
        if not token:
            raise Error.RuntimeError("set CCLOUD_TES_TOKEN to the output of `ccloud-tes token`")
        cls._storage = Storage(storage, option("endpoint"), option("region"))
        cls._poll = float(option("poll_seconds") or 10)
        cls._http = httpx.Client(
            base_url=service.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
            transport=httpx.HTTPTransport(retries=3),  # only retries failed connections
        )
        try:
            info = cls._http.get("service-info")
            info.raise_for_status()
        except httpx.HTTPError as e:
            raise Error.RuntimeError(f"can't use the TES service at {service}: {e}") from e
        logger.notice(_("TES backend initialized", service=service, storage=storage))  # type: ignore

    @classmethod
    def detect_resource_limits(cls, cfg: config.Loader, logger: logging.Logger) -> dict[str, int]:
        return {"cpu": 256, "mem_bytes": 511 * GIB}

    def process_runtime(self, logger: logging.Logger, runtime_eval: dict[str, Value.Base]) -> None:
        super().process_runtime(logger, runtime_eval)
        ans = self.runtime_values
        if "inlineDockerfile" in ans:
            raise Error.RuntimeError("runtime.inlineDockerfile isn't supported by the TES backend")
        ans.setdefault("cpu", 1)
        ans.setdefault("memory_reservation", DEFAULT_MEMORY)
        if "disks" in runtime_eval:
            value = runtime_eval["disks"]
            items = value.value if isinstance(value, Value.Array) else [value]
            specs = [item.coerce(Type.String()).value for item in items]
            ans["disk_bytes"], ans["disk_mounts"] = parse_disks(specs)
        if "ccloud_tier" in runtime_eval:
            ans["ccloud_tier"] = runtime_eval["ccloud_tier"].coerce(Type.String()).value

    def add_paths(self, host_paths: Iterable[str]) -> None:
        """Map inputs outside the work folder, since everything in there is uploaded as output."""
        real = self.container_dir
        before = set(self.input_path_map)
        super().add_paths(host_paths)
        for host in set(self.input_path_map) - before:
            old = self.input_path_map[host]
            # five components deep, like the original: _input_host_path() counts them
            new = old.replace(f"{real}/work/_miniwdl_inputs/", f"{real}/inputs/_/", 1)
            del self.input_path_map_rev[old]
            self.input_path_map[host] = new
            self.input_path_map_rev[new] = host

    def copy_input_files(self, logger: logging.Logger) -> None:
        pass  # each VM has its own writable copy anyway

    def _inputs(self) -> tuple[list[dict[str, str]], list[str]]:
        """Upload the inputs. Returns TES inputs, and folders that would otherwise be missing."""
        files: list[tuple[str, str]] = []
        empty: list[str] = []
        for host, inside in self.input_path_map.items():
            if not host.endswith("/"):
                files.append((host, inside))
                continue
            for folder, subfolders, names in os.walk(host, followlinks=True):
                rel = os.path.relpath(folder, host)
                target = os.path.normpath(os.path.join(inside, rel))
                files += [(os.path.join(folder, n), os.path.join(target, n)) for n in names]
                if not names and not subfolders:
                    empty.append(target)
        self._hosts = {inside: host for host, inside in files}
        with ThreadPoolExecutor(8) as pool:
            urls = list(pool.map(lambda f: self._storage.upload(f[0]), files))
        inputs = [{"url": u, "path": f[1], "type": "FILE"} for u, f in zip(urls, files)]
        return inputs, empty

    def _task(self, command: str, outputs: str) -> dict[str, Any]:
        values, home = self.runtime_values, self.container_dir
        inputs, volumes = self._inputs()
        inputs.append({"path": f"{home}/command", "content": command})
        env = dict(values.get("env", {}))
        if env.get("TMPDIR", "").startswith(f"{home}/work/"):
            env["TMPDIR"] = "/tmp"  # already on the VM's disk, and not uploaded with the outputs
        resources: dict[str, Any] = {
            "cpu_cores": values["cpu"],
            "ram_gb": values["memory_reservation"] / 1000**3,
            "preemptible": values.get("preemptible", 0) > 0,
        }
        if values.get("disk_bytes"):
            resources["disk_gb"] = values["disk_bytes"] / 1000**3
        params = {}
        if values.get("ccloud_tier"):
            params["ccloud_tier"] = values["ccloud_tier"]
        if values.get("gpu"):
            params["gpu"] = "true"
        if params:
            resources["backend_parameters"] = params
        shell = shlex.split(self.cfg.get("task_runtime", "command_shell"))
        return {
            "name": self.run_id,
            "inputs": inputs,
            "outputs": [
                {"url": f"{outputs}work", "path": f"{home}/work", "type": "DIRECTORY"},
                {"url": f"{outputs}stdout.txt", "path": f"{home}/stdout.txt", "type": "FILE"},
                {"url": f"{outputs}stderr.txt", "path": f"{home}/stderr.txt", "type": "FILE"},
            ],
            "resources": resources,
            "volumes": volumes + values.get("disk_mounts", []),
            "executors": [
                {
                    "image": values["docker"],
                    "command": [*shell, f"{home}/command"],
                    "workdir": f"{home}/work",
                    "stdout": f"{home}/stdout.txt",
                    "stderr": f"{home}/stderr.txt",
                    "env": env,
                    "ignore_error": True,
                }
            ],
        }

    def _run(self, logger: logging.Logger, terminating: Callable[[], bool], command: str) -> int:
        storage = self._storage
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", self.run_id)
        prefix = f"{storage.prefix}outputs/{name}-{secrets.token_hex(6)}/"
        url = join_s3(storage.bucket, prefix)
        record = Path(self.host_dir, "tes_attempts", str(self.try_counter), OUTPUTS_FILE)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(f"{url}\n{MINIWDL_MARK}\n")

        try:
            body = self._task(command, url)
        except (ClientError, BotoCoreError) as e:
            raise Error.RuntimeError(f"couldn't upload task inputs: {e}") from e
        if terminating():
            raise Terminated
        try:
            response = self._http.post("tasks", json=body)
        except httpx.HTTPError as e:
            raise Error.RuntimeError(f"couldn't submit the task: {e!r}") from e
        if not response.is_success:
            raise Error.RuntimeError(f"the TES service refused the task: {_message(response)}")
        task_id = response.json()["id"]
        logger.info(_("TES task submitted", id=task_id, outputs=url))

        finished = False
        try:
            task = self._wait(logger, terminating, task_id)
            finished = True
        finally:
            if not finished:
                try:
                    self._http.post(f"tasks/{task_id}:cancel").raise_for_status()
                    logger.info(_("TES task canceled", id=task_id))
                except httpx.HTTPError as e:
                    logger.error(_("couldn't cancel TES task", id=task_id, error=repr(e)))

        state = task["state"]
        entry = (task.get("logs") or [{}])[-1]
        usage = {k: v for k, v in (entry.get("metadata") or {}).items() if not k.startswith("_")}
        logger.info(_("TES task finished", id=task_id, state=state, **usage))
        messages = "\n".join(entry.get("system_logs") or []) or "no details given"
        if state == "PREEMPTED":
            raise Interrupted(f"TES task {task_id} lost its VM: {messages}")
        if state not in ("COMPLETE", "EXECUTOR_ERROR") or not entry.get("logs"):
            raise Error.RuntimeError(f"TES task {task_id} ended as {state}: {messages}")
        try:
            storage.download_folder(f"{prefix}work/", self.host_work_dir())
            self._restore_links(json.loads((entry.get("metadata") or {}).get(LINKED_INPUTS, "{}")))
            storage.download(f"{prefix}stdout.txt", self.host_stdout_txt())
            storage.download(f"{prefix}stderr.txt", self.host_stderr_txt())
        except (ClientError, BotoCoreError, OSError) as e:
            raise Error.RuntimeError(f"couldn't download task outputs from {url}: {e}") from e
        return entry["logs"][-1]["exit_code"]

    def _restore_links(self, linked: dict[str, str]) -> None:
        """Put the original inputs where the task linked to them, since those weren't uploaded."""
        work = f"{self.container_dir}/work/"
        for link, source in linked.items():
            rel = link.removeprefix(work)
            if rel == link or ".." in rel.split("/"):
                raise Error.RuntimeError(f"unsafe output file name: {link}")
            target = os.path.join(self.host_work_dir(), rel)
            original = os.path.realpath(self._hosts[source])
            os.makedirs(os.path.dirname(target), exist_ok=True)
            try:
                os.link(original, target)  # miniwdl refuses symlinks that leave the work folder
            except OSError:
                shutil.copy2(original, target)

    def _wait(
        self, logger: logging.Logger, terminating: Callable[[], bool], task_id: str
    ) -> dict[str, Any]:
        """Follow the task until it ends, passing on its stderr."""
        seen, state = "", ""
        with contextlib.ExitStack() as cleanup:
            poll_stderr = cleanup.enter_context(self.poll_stderr_context(logger))
            while True:
                if terminating():
                    raise Terminated
                try:
                    response = self._http.get(f"tasks/{task_id}", params={"view": "FULL"})
                except httpx.HTTPError as e:
                    # the server keeps its tasks across restarts, so wait for it to come back
                    logger.warning(_("TES service unreachable, will retry", error=repr(e)))
                    self._sleep(terminating)
                    continue
                if response.status_code >= 500:
                    logger.warning(_("TES service error, will retry", error=_message(response)))
                    self._sleep(terminating)
                    continue
                if not response.is_success:
                    raise Error.RuntimeError(f"lost TES task {task_id}: {_message(response)}")
                task = response.json()
                if task["state"] != state:
                    state = task["state"]
                    logger.info(_("TES task state", id=task_id, state=state))
                    if state == "RUNNING":
                        cleanup.enter_context(self.task_running_context())
                logs = (task.get("logs") or [{}])[-1].get("logs") or [{}]
                stderr = logs[-1].get("stderr") or ""
                if stderr != seen:
                    with open(self.host_stderr_txt(), "a") as f:
                        f.write(new_text(seen, stderr))
                    seen = stderr
                    poll_stderr()
                if state in TERMINAL:
                    return task
                self._sleep(terminating)

    def _sleep(self, terminating: Callable[[], bool]) -> None:
        deadline = time.monotonic() + self._poll
        while time.monotonic() < deadline and not terminating():
            time.sleep(min(0.5, self._poll))


def _message(response: httpx.Response) -> str:
    try:
        return response.json()["msg"]
    except (ValueError, KeyError, TypeError):
        return f"HTTP {response.status_code}: {response.text[:500]}"
