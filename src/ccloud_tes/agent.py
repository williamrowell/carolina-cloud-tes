"""Runs on the VM as root, with only the Python standard library.

agent.py start         read a job as JSON on stdin and run it detached (a no-op if already started)
agent.py poll OFFSET   print new worker events, and the result once there is one
agent.py docker ARGS   what the Funnel worker runs in place of docker
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time

HOME = os.environ.get("CCLOUD_TES_HOME", "/var/lib/ccloud-tes")
MAX_CHUNK = 4 * 1024 * 1024


def path(name):
    return os.path.join(HOME, name)


def write(name, text):
    tmp = path(name + ".tmp")
    with open(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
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


def poll(offset):
    # look at the result before the events: once it exists, the events are complete
    running = alive()
    result = read("result.json")
    events, size = b"", 0
    try:
        with open(path("events.ndjson"), "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(offset)
            events = f.read(MAX_CHUNK)
            while len(events) >= MAX_CHUNK and b"\n" not in events:  # one very long line
                more = f.read(MAX_CHUNK)
                if not more:
                    break
                events += more
    except FileNotFoundError:
        pass
    events = events[: events.rfind(b"\n") + 1]
    reply = {
        "events": events.decode("utf-8", "replace"),
        "offset": offset + len(events),
        "more": bool(events) and offset + len(events) < size,
        "alive": running,
        "result": json.loads(result) if result else None,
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


def run():
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("-900")  # if the task runs out of memory, the kernel should kill it, not us
    except OSError:
        pass
    result = {"error": "VM agent failed"}
    try:
        job = json.loads(read("job.json"))
        task = job["task"]
        images = list(dict.fromkeys(e["image"] for e in task["executors"]))
        error = next((e for e in map(pull, images) if e), None)
        if error:
            result = {"error": error}
            return
        write("task.json", json.dumps(task))
        write("funnel.yml", json.dumps(job["config"]))
        usage = Usage([f"{task['id']}-{i}" for i in range(len(task["executors"]))])
        usage.start()
        command = [path("funnel"), "worker", "run", "--config", path("funnel.yml")]
        command += ["--taskFile", path("task.json"), "--EventWriters", "file"]
        command += ["--EventFile", path("events.ndjson")]
        with open(path("funnel.log"), "ab") as log:
            env = {**os.environ, **job["env"]}
            code = subprocess.run(command, env=env, stdout=log, stderr=log).returncode
        result = {"exit": code, "usage": usage.report()}
        if code:
            result["log"] = (read("funnel.log") or "")[-4000:]
    except Exception as e:
        result = {"error": f"VM agent failed: {e!r}"}
        raise
    finally:
        write("result.json", json.dumps(result))


def resolve(root, link):
    """Follow a path as the container would, with `root` as /. Returns None if it leads nowhere."""
    todo, done, links = os.path.relpath(link, root).split("/"), [], 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not done:
                return None
            done.pop()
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


def prune(root, folder):
    """Remove what Funnel can't upload, such as links into the task's image, sockets and pipes.

    Any one of these would otherwise fail the whole task, as a Python venv in its folder would.
    """
    for parent, folders, files in os.walk(folder):
        for name in folders + files:
            item = os.path.join(parent, name)
            mode = os.lstat(item).st_mode
            if stat.S_ISLNK(mode):
                target = resolve(root, item)
                loops = target and (parent + "/").startswith(target.rstrip("/") + "/")
                bad = not target or loops or not (os.path.isfile(target) or os.path.isdir(target))
            else:
                bad = not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))
            if bad:
                print(f"not uploading {item[len(root) :]}: not a file", file=sys.stderr)
                os.unlink(item)


def docker(args):
    if args[0] != "run":
        os.execvp("docker", ["docker", *args])
    task = json.loads(read("task.json"))
    root = os.path.join(HOME, "work", task["id"])
    # images may run as any user
    subprocess.run(["chmod", "-R", "a+rwX", root])
    code = subprocess.run(["docker", *args]).returncode
    if f"{task['id']}-{len(task['executors']) - 1}" in args:
        for output in task["outputs"]:
            if output.get("type") == "DIRECTORY":
                prune(root, root + output["path"].rstrip("/"))
    sys.exit(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    if sys.argv[1] == "start":
        start()
    elif sys.argv[1] == "poll":
        poll(int(sys.argv[2]))
    elif sys.argv[1] == "docker":
        docker(sys.argv[2:])
    else:
        run()
