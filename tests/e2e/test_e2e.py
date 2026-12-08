"""Real Sprocket and miniwdl, the real server and Funnel worker, with Apple containers as VMs."""

import json
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from harness import BUCKET, Stack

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
