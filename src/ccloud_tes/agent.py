"""Runs on the VM as root. Uploads need boto3; the rest is the Python standard library.

agent.py start   read a job as JSON on stdin and run it detached (a no-op if already started)
agent.py poll    print the job's status, and its result once there is one
"""

import codecs
import csv
import io
import json
import os
import shutil
import stat
import string
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from urllib.parse import quote
from urllib.request import Request, urlopen

HOME = os.environ.get("CCLOUD_TES_HOME", "/var/lib/ccloud-tes")
UPLOADS = 8  # files at the same time
DOWNLOADS = 16  # connections at the same time
TRIES = 5  # for each file, or part of one
PAUSE = 5  # seconds before the second try, doubled for each one after that
TAIL = 10_000  # bytes of stdout and stderr to show while a task runs
MAX_NOTES = 100
MB = 1 << 20
PART = 32 * MB  # larger files are split up, because a single connection to R2 is slow


class Failed(Exception):
    """The task can't finish. The message is for the user."""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def path(name):
    return os.path.join(HOME, name)


def write(name, text, sync=True):
    tmp = path(name + ".tmp")
    with open(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
        if sync:
            f.flush()
            os.fsync(f.fileno())
    os.replace(tmp, path(name))


def read(name, default=None):
    try:
        with open(path(name), errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return default


def proc_start(pid):
    """A process's start time, so a reused PID isn't mistaken for ours."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rpartition(")")[2].split()
    except OSError:
        return None
    return None if fields[0] == "Z" else fields[19]


def alive():
    pid, _, started = (read("pid") or "").partition(" ")
    return bool(pid) and proc_start(pid) == started


def start():
    job = sys.stdin.read()
    if read("pid") is not None:
        return
    write("job.json", job)
    with open(path("agent.log"), "ab") as log:
        child = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "run"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            cwd=HOME,
        )
    write("pid", f"{child.pid} {proc_start(child.pid)}")


def poll():
    # in this order: a worker that has ended has written its result, and before that its last status
    running = alive()
    result = read("result.json")
    status = read("status.json")
    reply = {
        "alive": running,
        "result": json.loads(result) if result else None,
        "status": json.loads(status) if status else None,
    }
    print(json.dumps(reply))


def pull(image):
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
        return None
    for attempt in range(3):
        if attempt:
            time.sleep(10 * attempt)
        done = subprocess.run(["docker", "pull", "-q", image], capture_output=True, text=True)
        if done.returncode == 0:
            return None
    return f"couldn't pull image {image}: {done.stderr.strip()[-2000:]}"


class Usage(threading.Thread):
    """Samples the task containers' cgroups and the disk once a second."""

    def __init__(self, names):
        super().__init__(daemon=True)
        self.names = names
        self.done = threading.Event()
        self.groups = {}
        self.cpu = {}
        self.memory = []
        self.disk_start = shutil.disk_usage(HOME).used
        self.disk_peak = self.disk_start

    def run(self):
        while not self.done.wait(1):
            try:
                self.sample()
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # a container came or went while we looked

    def sample(self):
        self.disk_peak = max(self.disk_peak, shutil.disk_usage(HOME).used)
        for name in self.names:
            if name not in self.groups:
                show = ["docker", "inspect", "-f", "{{.Id}}", name]
                found = subprocess.run(show, capture_output=True, text=True, timeout=10)
                if found.returncode:
                    continue
                ident = found.stdout.strip()
                for group in (f"system.slice/docker-{ident}.scope", f"docker/{ident}"):
                    if os.path.isdir(f"/sys/fs/cgroup/{group}"):
                        self.groups[name] = f"/sys/fs/cgroup/{group}"
            group = self.groups.get(name)
            if not group or not os.path.isdir(group):
                continue
            self.cpu[name] = self.stats(group, "cpu.stat")
            with open(f"{group}/memory.current") as f:
                current = int(f.read())
            # leave out reclaimable file cache, as `docker stats` does
            cache = self.stats(group, "memory.stat").get("inactive_file", 0)
            self.memory.append(max(0, current - cache))

    @staticmethod
    def stats(group, name):
        with open(f"{group}/{name}") as f:
            return {k: int(v) for k, v in (line.split() for line in f)}

    def report(self):
        self.done.set()
        self.join(15)
        out = {"disk_used_bytes": max(0, self.disk_peak - self.disk_start)}
        if self.memory:
            out["peak_memory_bytes"] = max(self.memory)
            out["avg_memory_bytes"] = sum(self.memory) // len(self.memory)
        if self.cpu:
            for key, stat in (("", "usage"), ("user_", "user"), ("system_", "system")):
                total = sum(c.get(f"{stat}_usec", 0) for c in self.cpu.values())
                out[f"{key}cpu_time_ms"] = total // 1000
        return out


def printable(text):
    """File names can be any bytes, but logs have to be valid Unicode."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def retry(action, problem):
    for attempt in range(TRIES):
        if attempt:
            time.sleep(PAUSE * 2 ** (attempt - 1))
        try:
            return action()
        except Failed:
            raise
        except Exception as e:  # noqa: BLE001 (boto3 and urllib have many)
            error = str(e) or repr(e)
    raise Failed(f"{problem}: {error}")


def download(url, target, size, name):
    """Download one file. `size` is what it must be, or None to go by what the remote reports."""
    url = quote(url, safe=string.punctuation)
    version = None  # identifies the contents, so a resumed download can't mix two versions

    def attempt():
        nonlocal version
        have = os.path.getsize(target) if version else 0
        request = Request(url, headers={"User-Agent": "ccloud-tes"})
        if have:
            request.add_header("Range", f"bytes={have}-")
            request.add_header("If-Range", version)
        with urlopen(request, timeout=60) as reply:
            resumed = (reply.headers.get("Content-Range") or "").startswith(f"bytes {have}-")
            if reply.status != 206 or not resumed:
                have = 0
            length = reply.headers.get("Content-Length")
            whole = have + int(length) if length else None
            if None not in (size, whole) and size != whole:
                raise Failed(f"input {name} is {whole} bytes, but was {size} when the task started")
            with open(target, "ab" if have else "wb") as f:
                etag = reply.headers.get("ETag") or ""
                version = etag if etag.startswith('"') else reply.headers.get("Last-Modified")
                shutil.copyfileobj(reply, f, MB)
                got = f.tell()
        want = whole if size is None else size
        if want is not None and got != want:
            raise OSError(f"got {got} of {want} bytes")

    retry(attempt, f"couldn't download input {name}")


def download_part(url, target, start, size, name, version):
    """Download up to PART bytes of a file into place. `version` is shared by the file's parts."""
    at, end = start, min(start + PART, size)

    def attempt():
        nonlocal at
        headers = {"User-Agent": "ccloud-tes", "Range": f"bytes={at}-{end - 1}"}
        with urlopen(Request(url, headers=headers), timeout=60) as reply, open(target, "r+b") as f:
            span, _, whole = (reply.headers.get("Content-Range") or "").partition("/")
            if reply.status != 206 or span != f"bytes {at}-{end - 1}":
                raise OSError("the bucket didn't return the requested part")
            etag = reply.headers.get("ETag")
            if whole != str(size) or version.setdefault("etag", etag) != etag:
                raise Failed(f"input {name} changed after the task started")
            f.seek(at)
            while block := reply.read(MB):
                f.write(block)
                f.flush()
                at += len(block)
        if at != end:
            raise OSError(f"got {at - start} of {end - start} bytes")

    retry(attempt, f"couldn't download input {name}")


def inside(item, folder):
    return item == folder or item.startswith(folder + "/")


def mounts(task):
    """The folders and single files to mount, as paths in the container."""
    folders = set(task["volumes"])
    for output in task["outputs"]:
        folder = output["type"] == "DIRECTORY"
        folders.add(output["path"] if folder else os.path.dirname(output["path"]))
    for executor in task["executors"]:
        logs = (executor.get("stdout"), executor.get("stderr"))
        folders |= {os.path.dirname(log) for log in logs if log}
    top = [f for f in folders if not any(f != g and inside(f, g) for g in folders)]
    paths = [i["path"] for i in task["inputs"]]
    # mounting an input's whole folder could hide files in the image
    return sorted(top), [p for p in paths if not any(inside(p, f) for f in top)]


def mount_option(source, target):
    text = io.StringIO()
    fields = ["type=bind", f"source={source}", f"target={target}"]
    csv.writer(text, lineterminator="").writerow(fields)  # paths may contain commas and quotes
    return text.getvalue()


def resolve(root, item):
    """Follow a path as the container would, with `root` as /. Returns None if it leads nowhere."""
    todo, done, links = os.path.relpath(item, root).split("/"), [], 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            done = done[:-1]
            continue
        here = os.path.join(root, *done, part)
        if os.path.islink(here):
            links += 1
            if links > 40:
                return None
            target = os.readlink(here)
            if target.startswith("/"):
                done = []
            todo = target.split("/") + todo
        elif os.path.exists(here):
            done.append(part)
        else:
            return None
    return os.path.join(root, *done)


def walk(root, folder, skip, name="", above=()):
    """Yield (name, real path) for each file in a folder, following links that stay in `root`."""
    above = (*above, folder)
    for entry in sorted(os.listdir(folder)):
        shown, real = name + entry, os.path.join(folder, entry)
        if os.path.islink(real):
            real = resolve(root, real)
            if not real:
                skip(shown, "it's a broken link, or a link into the task's image")
                continue
        mode = os.lstat(real).st_mode
        if stat.S_ISREG(mode):
            yield shown, real
        elif not stat.S_ISDIR(mode):
            skip(shown, "it's a socket, pipe or device")
        elif any(inside(parent, real.rstrip("/")) for parent in above):
            skip(shown, "it's a link to a folder that contains it")
        else:
            yield from walk(root, real, skip, shown + "/", above)


def tail(file):
    size = os.fstat(file.fileno()).st_size
    data = os.pread(file.fileno(), TAIL, max(0, size - TAIL))
    if size > TAIL:
        data = data.lstrip(bytes(range(0x80, 0xC0)))  # the rest of a character that was cut off
    # leaves out a character that isn't finished yet
    return codecs.getincrementaldecoder("utf-8")("replace").decode(data)


class Worker:
    def __init__(self, job):
        self.task, self.s3 = job["task"], job["s3"]
        self.root = path("task")
        self.folders, self.files = mounts(self.task)
        self.status = {"state": "INITIALIZING", "start_time": now(), "steps": []}
        self.status |= {"executors": [], "notes": []}
        self.logs = None  # the running container's status entry, stdout and stderr
        self.saved = None
        self.lock = threading.Lock()
        self.downloaded = {}  # (device, inode) to (path, size, modification time)
        self.linked = {}  # path of a link to an input, to the path of that input
        self.skipped = []
        self.uploaded = []
        self.usage = None

    def host(self, inner):
        return self.root + inner

    # status

    def save(self):
        with self.lock:
            if self.logs:
                entry, stdout, stderr = self.logs
                entry |= {"stdout": tail(stdout), "stderr": tail(stderr)}
            text = json.dumps(self.status)
            if text != self.saved:
                try:
                    write("status.json", text, sync=False)
                    self.saved = text
                except OSError:
                    pass  # the task may have filled the disk

    def keep_saving(self):
        while True:
            time.sleep(1)
            self.save()

    def step(self, name):
        with self.lock:
            self.status["steps"].append({"time": now(), "step": name})
        self.save()

    def note(self, text):
        with self.lock:
            self.status["notes"].append(printable(text))

    def skip(self, name, why):
        self.skipped.append(f"not uploading {name}: {why}")

    # the steps

    def run(self):
        """Run the task and return its final state."""
        self.step("pulling images")
        for image in dict.fromkeys(e["image"] for e in self.task["executors"]):
            error = pull(image)
            if error:
                raise Failed(error)
        count = len(self.task["executors"])
        self.usage = Usage([f"{self.task['id']}-{i}" for i in range(count)])
        self.usage.start()
        threading.Thread(target=self.keep_saving, daemon=True).start()
        with open(path("reserve"), "wb") as f:
            f.write(bytes(32 * MB))  # so there's room for the result if the task fills the disk
        self.step("downloading inputs")
        self.stage()
        self.status["state"] = "RUNNING"
        codes = []
        for index, executor in enumerate(self.task["executors"]):
            self.step(f"running container {index + 1} of {count}")
            codes.append(self.execute(index, executor))
            if codes[-1] and not executor.get("ignore_error"):
                break
        os.unlink(path("reserve"))
        self.step("uploading outputs")
        missing = self.upload()
        for name in missing if any(codes) else []:
            self.note(f"output {name} wasn't created")
        if missing and not any(codes):
            raise Failed(f"the command succeeded, but didn't create {', '.join(missing)}")
        failed = codes[-1] and not self.task["executors"][len(codes) - 1].get("ignore_error")
        return "EXECUTOR_ERROR" if failed else "COMPLETE"

    def stage(self):
        for folder in self.folders:
            os.makedirs(self.host(folder), exist_ok=True)
        within = list(self.task["volumes"])
        within += [o["path"] for o in self.task["outputs"] if o["type"] == "DIRECTORY"]
        within += [os.path.dirname(o["path"]) for o in self.task["outputs"]]
        within += [e["workdir"] for e in self.task["executors"] if e.get("workdir")]
        for item in self.task["executors"]:
            within += [os.path.dirname(item[k]) for k in ("stdout", "stderr") if item.get(k)]
        for folder in within:
            if any(inside(folder, f) for f in self.folders):
                os.makedirs(self.host(folder), exist_ok=True)
        pool = ThreadPoolExecutor(DOWNLOADS)
        jobs = [job for item in self.task["inputs"] for job in self.fetch(item, pool)]
        done, _ = wait(jobs, return_when=FIRST_EXCEPTION)
        pool.shutdown(wait=False, cancel_futures=True)
        for job in done:
            job.result()
        for item in self.task["inputs"]:
            if "url" in item:
                st = os.stat(self.host(item["path"]))
                self.downloaded[st.st_dev, st.st_ino] = (item["path"], st.st_size, st.st_mtime_ns)

    def fetch(self, item, pool):
        """Start downloading an input. Returns the jobs to wait for."""
        target = self.host(item["path"])
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if "url" not in item:
            with open(target, "w", encoding="utf-8", newline="") as f:
                f.write(item["content"])
            return []
        url, size, name = item["url"], item["size"], item["path"]
        if size is None or size <= PART:
            return [pool.submit(download, url, target, size, name)]
        with open(target, "wb") as f:
            f.truncate(size)
        version = {}
        starts = range(0, size, PART)
        return [pool.submit(download_part, url, target, s, size, name, version) for s in starts]

    def open_log(self, inner, spare):
        if not inner:
            return open(path(spare), "w+b")
        # an earlier container may have put a link here
        folder = resolve(self.root, self.host(os.path.dirname(inner)))
        if not folder or not os.path.isdir(folder):
            raise Failed(f"the folder for {inner} no longer exists")
        target = os.path.join(folder, os.path.basename(inner))
        if os.path.lexists(target):
            os.unlink(target)
        return open(target, "x+b")

    def execute(self, index, executor):
        name = f"{self.task['id']}-{index}"
        command = ["docker", "run", "--name", name]
        command += ["--log-driver", "none"]  # or Docker keeps its own copy of the output
        for key, value in (executor.get("env") or {}).items():
            command += ["--env", f"{key}={value}"]
        for inner in self.folders + self.files:
            command += ["--mount", mount_option(self.host(inner), inner)]
        if executor.get("workdir"):
            command += ["--workdir", executor["workdir"]]
        stdin = subprocess.DEVNULL
        if executor.get("stdin"):
            source = resolve(self.root, self.host(executor["stdin"]))
            if not source or not os.path.isfile(source):
                raise Failed(f"stdin file {executor['stdin']} doesn't exist")
            command.append("--interactive")
            stdin = open(source, "rb")  # noqa: SIM115
        command += [executor["image"], *executor["command"]]

        stdout = self.open_log(executor.get("stdout"), f"stdout-{index}")
        same = executor.get("stdout") and executor.get("stdout") == executor.get("stderr")
        stderr = stdout if same else self.open_log(executor.get("stderr"), f"stderr-{index}")
        # images may run as any user
        subprocess.run(["chmod", "-R", "a+rwX", self.root])
        entry = {"start_time": now()}
        with self.lock:
            self.status["executors"].append(entry)
            self.logs = (entry, stdout, stderr)
        self.save()
        code = subprocess.run(command, stdin=stdin, stdout=stdout, stderr=stderr).returncode
        code = code if code >= 0 else 128 - code
        if code == 125:  # from Docker if it couldn't start the container, or from the command
            show = ["docker", "inspect", "-f", "{{.State.Status}}", name]
            found = subprocess.run(show, capture_output=True, text=True)
            if found.stdout.strip() != "exited":
                raise Failed(f"couldn't start the container: {tail(stderr).strip()[-2000:]}")
        self.save()
        with self.lock:
            self.logs = None
            entry |= {"end_time": now(), "exit_code": code}
        disk = os.statvfs(self.root)
        if code and disk.f_bfree * disk.f_frsize < 16 * MB:
            # the command's own message about it may not have fit in its log
            self.note("the disk was full when the command failed. Request more disk space.")
        self.save()
        for file in {stdout, stderr}:
            file.close()
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        return code

    def find_outputs(self):
        """List the files to upload as (path, key, real path), and the outputs that don't exist."""
        files, missing = [], []
        for output in self.task["outputs"]:
            inner, key = output["path"], output["key"]
            real = resolve(self.root, self.host(inner))
            if output["type"] != "DIRECTORY":
                if real and os.path.isfile(real):
                    files.append((inner, key, real))
                else:
                    missing.append(inner)
                continue
            if not real or not os.path.isdir(real):
                missing.append(inner)
                continue
            for name, item in walk(self.root, real, self.skip):
                st = os.stat(item)
                source, *before = self.downloaded.get((st.st_dev, st.st_ino), (None,))
                if source and before == [st.st_size, st.st_mtime_ns]:
                    self.linked[f"{inner}/{name}"] = source
                    advice = "If it's also a task output, use the original input instead."
                    self.skip(name, f"it's a link to an input. {advice}")
                else:
                    files.append((f"{inner}/{name}", key + name, item))
        return files, missing

    def upload(self):
        """Upload every output, and return the ones that don't exist."""
        files, missing = self.find_outputs()
        for text in self.skipped[:MAX_NOTES]:
            self.note(text)
        if len(self.skipped) > MAX_NOTES:
            self.note(f"not uploading {len(self.skipped) - MAX_NOTES} more links or special files")
        if not files:
            return missing

        # newer versions add checksums that not every S3 service accepts. Older ones ignore this.
        os.environ["AWS_REQUEST_CHECKSUM_CALCULATION"] = "when_required"
        import boto3
        from boto3.s3.transfer import TransferConfig
        from botocore.config import Config

        client = boto3.client(
            "s3",
            endpoint_url=self.s3["endpoint"],
            region_name=self.s3["region"],
            aws_access_key_id=self.s3["access_key"],
            aws_secret_access_key=self.s3["secret_key"],
            aws_session_token=self.s3["token"],
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"mode": "standard", "max_attempts": 5},
                max_pool_connections=64,
            ),
        )
        config = TransferConfig(multipart_chunksize=16 * MB, max_concurrency=8)

        def send(item):
            inner, key, real = item
            size = os.path.getsize(real)
            try:
                retry(
                    lambda: client.upload_file(real, self.s3["bucket"], key, Config=config),
                    f"couldn't upload output {inner}",
                )
            except Failed as e:
                return str(e)
            self.uploaded.append({"path": inner, "key": key, "size": size})
            return None

        with ThreadPoolExecutor(UPLOADS) as pool:
            errors = [e for e in pool.map(send, files) if e]
        if errors:
            more = f" (and {len(errors) - 5} more)" if len(errors) > 5 else ""
            raise Failed("; ".join(errors[:5]) + more)
        return missing


def run():
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("-900")  # if the task runs out of memory, the kernel should kill it, not us
    except OSError:
        pass
    worker, result = None, {}
    try:
        worker = Worker(json.loads(read("job.json")))
        result["state"] = worker.run()
    except Failed as e:
        result = {"state": "SYSTEM_ERROR", "error": printable(str(e))}
    except BaseException as e:
        result = {"state": "SYSTEM_ERROR", "error": f"VM agent failed: {e!r}"}
        raise
    finally:
        if os.path.exists(path("reserve")):
            os.unlink(path("reserve"))
        if worker:
            with worker.lock:
                worker.status["end_time"] = now()
            worker.save()
            result |= {"outputs": worker.uploaded, "linked_inputs": worker.linked}
            result["usage"] = worker.usage.report() if worker.usage else {}
        write("result.json", json.dumps(result))


if __name__ == "__main__":
    if sys.argv[1] == "start":
        start()
    elif sys.argv[1] == "poll":
        poll()
    else:
        run()
