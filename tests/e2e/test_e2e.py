"""Real Sprocket and miniwdl, the real server and worker, with Apple containers as VMs."""

import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from harness import BUCKET, Stack, container

pytestmark = pytest.mark.e2e
HERE = Path(__file__).parent


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    s = Stack(tmp_path_factory.mktemp("stack"))
    yield s
    print((s.folder / "server.log").read_text())
    s.close()


@pytest.fixture
def engine(stack, tmp_path):
    (tmp_path / "a in.txt").write_text("hello from a\n")
    (tmp_path / "miniwdl.cfg").write_text(f"""
[scheduler]
container_backend = tes
[tes]
service = {stack.service}
storage = s3://{BUCKET}/miniwdl/
poll_seconds = 1
[file_io]
output_hardlinks = true
delete_work = success
""")
    return Engine(stack, tmp_path)


class Engine:
    def __init__(self, stack, folder):
        self.stack, self.folder = stack, folder

    def start(self, which, wdl, target, *inputs):
        env = self.stack.env
        if which == "sprocket":
            # as in the README, with faster polling
            where = ["--bucket", BUCKET, "--port", str(self.stack.port)]
            config = shlex.join(self.stack.command("sprocket-config", *where))
            args = ["--unlocked", "--output-dir", "out", str(HERE / wdl), "-t", target, *inputs]
            script = (
                f"""exec sprocket run "$@" -c <({config} | sed 's/^interval = .*/interval = 1/')"""
            )
            args = ["bash", "-c", script, "bash", *args]
            # the config has to be enough on its own
            env = {k: v for k, v in env.items() if not k.startswith(("AWS_", "CCLOUD_TES_"))}
        else:
            args = [str(Path(sys.executable).parent / "miniwdl"), "run", "--cfg", "miniwdl.cfg"]
            args += ["--verbose", "--dir", "mini/.", str(HERE / wdl), *inputs]
            if f"workflow {target} " not in (HERE / wdl).read_text():
                args += ["--task", target]
        self.log = open(self.folder / f"{which}.log", "w")  # noqa: SIM115
        return subprocess.Popen(args, cwd=self.folder, env=env, stdout=self.log, stderr=self.log)

    def run(self, which, *args):
        code = self.start(which, *args).wait(900)
        text = (self.folder / f"{which}.log").read_text()
        print(text)
        return code, text

    def run_folder(self, which, target):
        if which == "miniwdl":
            return self.folder / "mini"
        return (self.folder / "out" / "runs" / target / "_latest").resolve()


def wait_for(condition, seconds=300):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.5)


WANT = b"HELLO FROM A\none\ntwo\n"


@pytest.mark.parametrize("which", ["sprocket", "miniwdl"])
def test_chain(stack, engine, which):
    vms = len(stack.cloud.specs)
    code, text = engine.run(which, "chain.wdl", "chain", "a=a in.txt")
    assert code == 0
    assert not stack.cloud.vms and len(stack.cloud.specs) == vms + 2

    _, first = stack.tasks()[:2]
    usage = first["logs"][0]["metadata"]
    assert int(usage["disk_used_bytes"]) > 0
    print(usage)
    shown = stack.cli("show", first["id"], "--json").stdout
    assert "hunter2" not in shown and "testsecret123" not in shown and "X-Amz-" not in shown
    kinds = {m["kind"] for m in json.loads(shown)["metadata"]}
    assert kinds >= {"vm_created", "vm_deleting", "usage", "account", "worker_log"}

    run = engine.run_folder(which, "chain")
    outputs = json.loads((run / "outputs.json").read_text())
    assert outputs["chain.who"] == "root"
    prefix = f"{which}/outputs/"
    before = stack.keys(prefix)
    assert any(k.endswith("work/b file.txt") for k in before)
    assert any(k.endswith("work/not-an-output") for k in before)
    assert not any(k.endswith("link-into-image") for k in before)
    # b came from the first task's outputs: only `a` was ever uploaded as an input
    assert len(stack.keys(f"{which}/inputs/")) == 1

    if which == "miniwdl":
        assert Path(outputs["chain.c"]).read_bytes() == WANT
        assert "second says hello" in text and "first task is running" in text
        assert not list(run.glob("call-*/work"))
        assert list(run.glob("call-first/out/b/b file.txt"))
    else:
        local = engine.folder / "c.txt"
        subprocess.run(["cloud-copy", outputs["chain.c"], str(local)], check=True, env=stack.env)
        assert local.read_bytes() == WANT

    listing = stack.cli("clean", str(run)).stdout
    assert "Would delete" in listing and stack.keys(prefix) == before
    stack.cli("clean", str(run), "--delete")
    after = stack.keys(prefix)
    if which == "miniwdl":
        assert after == []
    else:
        assert [k.split("/work/")[1] for k in after] == ["c.txt", "kept/copy.txt"]
    assert len(stack.keys(f"{which}/inputs/")) == 1


@pytest.mark.parametrize("which", ["sprocket", "miniwdl"])
def test_failing_task(stack, engine, which):
    code, text = engine.run(which, "chain.wdl", "chain", "a=a in.txt", "exit_code=7")
    assert code != 0 and "7" in text and "second says hello" in text
    task = stack.tasks()[0]
    assert task["state"] == "COMPLETE" and task["logs"][0]["logs"][0]["exit_code"] == 7
    assert not stack.cloud.vms
    refused = stack.cli("clean", str(engine.run_folder(which, "chain")), check=False)
    assert refused.returncode and "--force" in refused.stderr


@pytest.mark.parametrize("which", ["sprocket", "miniwdl"])
def test_ctrl_c(stack, engine, which):
    before = len(stack.tasks())
    process = engine.start(which, "slow.wdl", "slow", "seconds=600")
    wait_for(lambda: len(stack.tasks()) > before and stack.tasks()[0]["state"] == "RUNNING")
    process.send_signal(signal.SIGINT)
    if which == "sprocket":  # the first Ctrl-C lets running tasks finish
        time.sleep(2)
        process.send_signal(signal.SIGINT)
    process.wait(120)
    wait_for(lambda: stack.tasks()[0]["state"] == "CANCELED")
    assert not stack.cloud.vms


def test_server_restart(stack, engine):
    before = len(stack.tasks())
    process = engine.start("miniwdl", "slow.wdl", "slow", "seconds=20")
    wait_for(lambda: len(stack.tasks()) > before and stack.tasks()[0]["state"] == "RUNNING")
    vms = list(stack.cloud.vms)
    stack.stop_server()
    assert list(stack.cloud.vms) == vms
    time.sleep(3)
    stack.start_server()
    assert process.wait(300) == 0
    assert not stack.cloud.vms


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('container: "public.ecr.aws/docker/library/no-such-image:1"', "couldn't pull image"),
        ('container: "ubuntu"\n gpu: true', "GPU tasks aren't supported"),
    ],
    ids=["image", "gpu"],
)
def test_refused_task(stack, engine, extra, message):
    wdl = engine.folder / "bad.wdl"
    wdl.write_text(
        "version 1.2\ntask bad {\n command <<< true >>>\n requirements { " + extra + " }\n}\n"
    )
    code, text = engine.run("miniwdl", str(wdl), "bad")
    assert code != 0 and message in text
    assert not stack.cloud.vms


def test_image_with_another_user(stack, engine):
    wdl = engine.folder / "user.wdl"
    wdl.write_text("""version 1.2
task user {
  command <<< id -un > who.txt >>>
  output { String who = read_string("who.txt") }
  requirements { container: "docker.io/jupyter/base-notebook:latest" }
}
""")
    code, _ = engine.run("miniwdl", str(wdl), "user")
    assert code == 0
    outputs = json.loads((engine.folder / "mini" / "outputs.json").read_text())
    assert outputs["user.who"] == "jovyan"


@pytest.mark.parametrize("which", ["sprocket", "miniwdl"])
def test_glob(stack, engine, which):
    code, _ = engine.run(which, "files.wdl", "globs")
    assert code == 0
    outputs = json.loads((engine.run_folder(which, "globs") / "outputs.json").read_text())
    assert outputs["globs.count"] == 3
    names = [p.rstrip("/").rpartition("/")[2].replace("%20", " ") for p in outputs["globs.parts"]]
    assert names == ["part 1.txt", "part 2.txt", "part 3.txt"]


@pytest.mark.parametrize("which", ["sprocket", "miniwdl"])
def test_linked_input(stack, engine, which):
    code, _ = engine.run(which, "files.wdl", "links", "a=a in.txt")
    assert code == 0
    task = stack.tasks()[0]
    work = next(o["url"] for o in task["outputs"] if o["path"].endswith("/work"))
    prefix = work.removeprefix(f"s3://{BUCKET}/").rstrip("/") + "/"
    assert stack.keys(prefix) == [prefix + "copy.txt", prefix + "out.txt"]
    assert "not uploading linked.txt: it's a link to an input." in str(task["logs"])


def test_miniwdl_returns_linked_input(stack, engine):
    code, _ = engine.run("miniwdl", "files.wdl", "return_link", "a=a in.txt")
    assert code == 0
    outputs = json.loads((engine.folder / "mini" / "outputs.json").read_text())
    for name in ("file", "optional"):
        assert Path(outputs[f"return_link.{name}"]).read_text() == "hello from a\n"
    assert len(outputs["return_link.globbed"]) == 1
    assert (engine.folder / "a in.txt").read_text() == "hello from a\n"


def finished(stack, task_id, seconds=600):
    def task():
        return next(t for t in stack.tasks() if t["id"] == task_id)

    wait_for(lambda: task()["state"] not in ("QUEUED", "INITIALIZING", "RUNNING"), seconds)
    return task()


def shell(script, name, **more):
    """A TES task that runs a script in /w/work."""
    streams = {"stdout": "/w/stdout", "stderr": "/w/stderr"}
    image = "public.ecr.aws/docker/library/ubuntu:24.04"
    command = {"image": image, "command": ["bash", "-c", script], "workdir": "/w/work", **streams}
    outputs = [{"path": "/w/work", "url": f"s3://{BUCKET}/{name}/work", "type": "DIRECTORY"}]
    outputs += [{"path": v, "url": f"s3://{BUCKET}/{name}/{k}"} for k, v in streams.items()]
    return {"executors": [{**command, "ignore_error": True}], "outputs": outputs, **more}


def cut_connection(stack, vm, step):
    """Break the VM's connections to the bucket for a few seconds, in the middle of a step."""

    def there():
        status = container("exec", vm, "cat", "/var/lib/ccloud-tes/status.json", check=False)
        return status and json.loads(status)["steps"][-1]["step"] == step

    wait_for(there)
    time.sleep(1)
    host = stack.endpoint.split("//")[1].split(":")[0]
    block = ["-p", "tcp", "-d", host, "-j", "REJECT", "--reject-with", "tcp-reset"]
    container("exec", vm, "iptables", "-I", "OUTPUT", *block)
    time.sleep(4)
    assert there(), "the step ended before its connection was cut"
    container("exec", vm, "iptables", "-D", "OUTPUT", *block)


def test_large_files_and_cut_connections(stack, tmp_path):
    size = 3 * 1000**3
    block, digest = os.urandom(1000**2), hashlib.sha256()
    with open(tmp_path / "big", "wb") as f:
        for i in range(size // len(block)):
            piece = i.to_bytes(8, "big") + block[8:]
            f.write(piece)
            digest.update(piece)
    stack.s3.upload_file(str(tmp_path / "big"), BUCKET, "large/in")
    os.unlink(tmp_path / "big")
    inputs = [{"url": f"s3://{BUCKET}/large/in", "path": "/w/in"}]
    script = "sha256sum < ../in; cp ../in out; echo x >> out"
    task_id = stack.submit(shell(script, "large", inputs=inputs))
    wait_for(lambda: stack.cloud.vms and next(iter(stack.cloud.vms.values()))["ssh_command"])
    (vm,) = stack.cloud.vms
    cut_connection(stack, vm, "downloading inputs")
    cut_connection(stack, vm, "uploading outputs")
    task = finished(stack, task_id)
    assert task["state"] == "COMPLETE", task["logs"]
    assert task["logs"][0]["logs"][0]["stdout"].split()[0] == digest.hexdigest()
    digest.update(b"x\n")
    found = hashlib.sha256()
    for piece in stack.s3.get_object(Bucket=BUCKET, Key="large/work/out")["Body"].iter_chunks(
        1 << 20
    ):
        found.update(piece)
    assert found.hexdigest() == digest.hexdigest()


@pytest.mark.parametrize(("megabytes", "code"), [(500, 0), (900, 1)], ids=["nearly", "completely"])
def test_full_disk(stack, megabytes, code):
    """A task can use nearly all its disk, and one that runs out still reports why."""
    stack.cloud.disk = "600m"
    try:
        name = f"disk-{megabytes}"
        script = f"head -c {megabytes}M /dev/zero > big"
        task = finished(stack, stack.submit(shell(script, name)))
    finally:
        stack.cloud.disk = ""
    log = task["logs"][0]
    assert task["state"] == "COMPLETE" and log["logs"][0]["exit_code"] == code, log
    if code:
        assert "the disk was full" in str(log["system_logs"])
    else:
        found = stack.s3.head_object(Bucket=BUCKET, Key=f"{name}/work/big")
        assert found["ContentLength"] == megabytes * 1024**2
