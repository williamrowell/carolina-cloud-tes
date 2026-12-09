"""The worker that runs on each VM, with a fake `docker` and a local web server as the bucket."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

import pytest

from ccloud_tes import agent

# Runs the command on this computer, in the folder that's mounted as its work folder. $ROOT is the
# folder that stands for the container's /.
DOCKER = f"""#!{sys.executable}
import csv, json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
with open(here + "/calls", "a") as f:
    f.write(json.dumps(args) + "\\n")
if args[0] == "pull":
    sys.exit("no such image")
if args[:2] == ["image", "inspect"]:
    sys.exit(args[2] == "nope")
if args[0] == "inspect":
    if args[-1].endswith("-9"):
        sys.exit(1)
    print("exited")
if args[0] != "run":
    sys.exit(0)
env, mounts, work = {{}}, [], None
args = args[1:]
while args[0].startswith("--"):
    option = args.pop(0)
    if option == "--interactive":
        continue
    value = args.pop(0)
    if option == "--env":
        key, _, env[key] = value.partition("=")
        env[key] = value.partition("=")[2]
    elif option == "--mount":
        fields = dict(x.split("=", 1) for x in next(csv.reader([value])))
        assert os.path.exists(fields["source"]), fields
        mounts.append((fields["source"], fields["target"]))
    elif option == "--workdir":
        work = value
root = mounts[0][0][: -len(mounts[0][1])]
done = subprocess.run(args[1:], cwd=root + work if work else here, env={{**os.environ, **env, "ROOT": root}})
sys.exit(done.returncode)
"""


class Web:
    """Serves `files`, and keeps what's uploaded in `uploads`."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.uploads: dict[str, bytes] = {}
        self.requests: list[tuple[str, str, str | None]] = []
        self.cut: list[int] = []  # for each download to interrupt: how many bytes to send first
        self.refuse: dict[str, int] = {}  # how many uploads of a key to refuse
        self.plain = False  # no sizes, ranges or ETags
        web = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # or each upload waits a second for "100 Continue"

            def log_message(self, *args):
                pass

            def do_GET(self):
                name = unquote(urlsplit(self.path).path)[1:]
                asked = self.headers.get("Range")
                web.requests.append(("GET", name, asked))
                if name not in web.files:
                    self.send_error(404)
                    return
                data, start = web.files[name], 0
                etag = f'"{hash(data)}"'
                whole = len(data)
                if asked and self.headers.get("If-Range", etag) == etag:
                    first, _, last = asked[6:].partition("-")
                    start, data = int(first), data[: int(last) + 1 if last else None]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{whole}")
                else:
                    self.send_response(200)
                if not web.plain:
                    self.send_header("Content-Length", str(len(data) - start))
                    self.send_header("ETag", etag)
                self.send_header("Connection", "close")
                self.end_headers()
                body = data[start:]
                self.wfile.write(body[: web.cut.pop(0)] if web.cut else body)

            def do_PUT(self):
                key = unquote(urlsplit(self.path).path).removeprefix("/bkt/")
                data = self.rfile.read(int(self.headers["Content-Length"]))
                web.requests.append(("PUT", key, None))
                refused = web.refuse.get(key, 0)
                if refused:
                    web.refuse[key] = refused - 1
                else:
                    web.uploads[key] = data
                self.send_response(403 if refused else 200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def web():
    w = Web()
    yield w
    w.http.shutdown()
    w.http.server_close()


class Vm:
    def __init__(self, folder, web):
        self.home, self.web = folder / "home", web
        self.calls_file = folder / "bin" / "calls"

    def input(self, path, data=b"input", size=..., name=None):
        name = name or path[1:]
        self.web.files[name] = data
        size = len(data) if size is ... else size
        return {"url": f"{self.web.url}/{quote(name)}?sig=1", "path": path, "size": size}

    def run(self, *scripts, inputs=(), outputs=None, volumes=(), **executor):
        """Run shell scripts as containers, in /w/work unless told otherwise."""
        if outputs is None:
            outputs = [{"path": "/w/work", "key": "o/work/", "type": "DIRECTORY"}]
        default = {"image": "img", "workdir": "/w/work"}
        executors = [
            {**default, **executor, **s}
            if isinstance(s, dict)
            else {**default, "command": ["sh", "-c", s], **executor}
            for s in scripts
        ]
        task = {"id": "t", "inputs": list(inputs), "outputs": outputs, "volumes": list(volumes)}
        s3 = {"endpoint": self.web.url, "region": "auto", "bucket": "bkt"}
        s3 |= {"access_key": "a", "secret_key": "s", "token": "t"}
        agent.write("job.json", json.dumps({"task": {**task, "executors": executors}, "s3": s3}))
        agent.run()
        self.status = json.loads(agent.read("status.json"))
        self.notes = self.status["notes"]
        return json.loads(agent.read("result.json"))

    def calls(self, what):
        calls = [json.loads(line) for line in self.calls_file.read_text().splitlines()]
        return [c for c in calls if c[0] == what]


@pytest.fixture
def vm(tmp_path, web, monkeypatch):
    (tmp_path / "home").mkdir()
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(DOCKER)
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{docker.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(agent, "HOME", str(tmp_path / "home"))
    monkeypatch.setattr(agent, "PAUSE", 0)
    return Vm(tmp_path, web)


# a whole task


def test_task(vm, web):
    outputs = [
        {"path": "/w/work", "key": "o/work/", "type": "DIRECTORY"},
        {"path": "/w/out.txt", "key": "o/out.txt", "type": "FILE"},
    ]
    inputs = [vm.input("/w/in/a"), {"path": "/w/command", "content": "tr a-z A-Z\n"}]
    script = 'sh ../command < ../in/a > b; mkdir d; echo "$X" > d/c; echo hi; echo oops >&2'
    result = vm.run(script, inputs=inputs, outputs=outputs, stdout="/w/out.txt", env={"X": "a  'b"})
    assert result["state"] == "COMPLETE" and "error" not in result
    assert web.uploads == {"o/work/b": b"INPUT", "o/work/d/c": b"a  'b\n", "o/out.txt": b"hi\n"}
    sizes = {o["path"]: o["size"] for o in result["outputs"]}
    assert sizes == {"/w/work/b": 5, "/w/work/d/c": 6, "/w/out.txt": 3}
    (entry,) = vm.status["executors"]
    assert (entry["exit_code"], entry["stdout"], entry["stderr"]) == (0, "hi\n", "oops\n")
    assert entry["start_time"] <= entry["end_time"] <= vm.status["end_time"]
    assert [s["step"].split()[0] for s in vm.status["steps"]] == [
        "pulling",
        "downloading",
        "running",
        "uploading",
    ]
    assert not vm.notes and not (vm.home / "reserve").exists()


def test_command_is_passed_as_is(vm, web):
    words = ["a b", "{{.Name}}", "$HOME", "", "--rm", 'quo"te', "new\nline", "ü"]
    program = "import json, sys; json.dump(sys.argv[1:], open('args', 'w'))"
    vm.run({"command": [sys.executable, "-c", program, *words]})
    assert json.loads(web.uploads["o/work/args"]) == words


def test_names(vm, web):
    names = ["a b", "100%", "a%20b", "x:y", "a,b", "ünï-日本", "q'\"", "#?&+=", "-n"]
    inputs = [vm.input(f"/{n}/{n}", n.encode(), name=f"k{i}") for i, n in enumerate(names)]
    inputs += [vm.input(f"/w/in/{n}", n.encode()) for n in names]
    result = vm.run('cp "$ROOT"/w/in/* .', inputs=inputs)
    assert result["state"] == "COMPLETE"
    assert web.uploads == {f"o/work/{n}": n.encode() for n in names}


def test_mounts():
    file, folder = "FILE", "DIRECTORY"
    task = {
        "volumes": ["/w/tmp", "/scratch"],
        "outputs": [{"path": "/w/work", "type": folder}, {"path": "/w/stdout", "type": file}],
        "inputs": [{"path": "/w/in/0/a"}, {"path": "/etc/app.conf"}, {"path": "/scratchy"}],
        "executors": [{"stdout": "/w/stdout", "stderr": "/logs/err"}],
    }
    assert agent.mounts(task) == (["/logs", "/scratch", "/w"], ["/etc/app.conf", "/scratchy"])
    assert agent.mount_option("/h/a,b", '/a,"b') == 'type=bind,"source=/h/a,b","target=/a,""b"'


def test_several_containers(vm, web):
    result = vm.run("echo 1 > a", "exit 3", "cat a > b", ignore_error=True)
    assert result["state"] == "COMPLETE" and web.uploads["o/work/b"] == b"1\n"
    assert [e["exit_code"] for e in vm.status["executors"]] == [0, 3, 0]


def test_stops_at_a_failure(vm, web):
    result = vm.run("echo 1 > a; exit 4", "echo 2 > b")
    assert result["state"] == "EXECUTOR_ERROR" and web.uploads == {"o/work/a": b"1\n"}
    assert [e["exit_code"] for e in vm.status["executors"]] == [4]
    assert len(vm.calls("run")) == 1


def test_stdin_and_shared_log(vm, web):
    outputs = [{"path": "/w/log", "key": "o/log", "type": "FILE"}]
    inputs = [vm.input("/w/in", b"from stdin\n")]
    logs = {"stdin": "/w/in", "stdout": "/w/log", "stderr": "/w/log", "workdir": "/w"}
    vm.run("cat; echo error >&2; echo more", inputs=inputs, outputs=outputs, **logs)
    assert web.uploads["o/log"] == b"from stdin\nerror\nmore\n"
    assert "--interactive" in vm.calls("run")[0]


def test_image_cannot_be_pulled(vm, monkeypatch):
    monkeypatch.setattr(agent.time, "sleep", lambda seconds: None)
    result = vm.run("true", image="nope")
    assert result["state"] == "SYSTEM_ERROR"
    assert result["error"] == "couldn't pull image nope: no such image"
    assert len(vm.calls("pull")) == 3


def test_container_cannot_start(vm, monkeypatch):
    assert vm.run("exit 125")["state"] == "EXECUTOR_ERROR"
    monkeypatch.setattr(agent.subprocess, "run", not_started(subprocess.run))
    result = vm.run("echo 'bad mount' >&2; exit 125")
    assert result["state"] == "SYSTEM_ERROR"
    assert result["error"] == "couldn't start the container: bad mount"


def not_started(run):
    def fake(command, **options):
        done = run(command, **options)
        if command[:2] == ["docker", "inspect"]:
            done.stdout = "created\n"
        return done

    return fake


def test_tail(tmp_path):
    with open(tmp_path / "log", "w+b") as f:
        f.write("é".encode() * 6000 + b"end" + "é".encode()[:1])
        f.flush()
        text = agent.tail(f)
    assert text == "é" * ((agent.TAIL - 4) // 2) + "end"


# downloads


def test_interrupted_download_resumes(vm, web):
    web.cut = [10, 5]
    result = vm.run("cp ../in x", inputs=[vm.input("/w/in", bytes(range(100)))])
    assert result["state"] == "COMPLETE" and web.uploads["o/work/x"] == bytes(range(100))
    asked = [r[2] for r in web.requests if r[0] == "GET"]
    assert asked == [None, "bytes=10-", "bytes=15-"]


def test_input_replaced_during_download(vm, web):
    """The rest of a new version is never added to the start of the old one."""
    web.cut = [10]
    item = vm.input("/w/in", b"a" * 100)
    serve = agent.urlopen

    def replace(request, **options):
        if request.has_header("Range"):
            web.files["w/in"] = b"b" * 100
        return serve(request, **options)

    agent.urlopen = replace
    try:
        vm.run("cp ../in x", inputs=[item])
    finally:
        agent.urlopen = serve
    assert web.uploads["o/work/x"] == b"b" * 100


def test_download_keeps_failing(vm, web):
    web.cut = [1] * 5
    result = vm.run("true", inputs=[vm.input("/w/in", b"x" * 100)])
    assert result["state"] == "SYSTEM_ERROR" and not vm.calls("run")
    assert result["error"] == "couldn't download input /w/in: got 5 of 100 bytes"


@pytest.mark.parametrize("size", [101, 110, 111])
def test_large_input_is_downloaded_in_parts(vm, web, monkeypatch, size):
    monkeypatch.setattr(agent, "PART", 10)
    web.cut = [3, 0, 7]
    data = bytes(range(size))
    result = vm.run("ln ../in x; cp ../in y", inputs=[vm.input("/w/in", data)])
    assert result["state"] == "COMPLETE" and web.uploads == {"o/work/y": data}
    asked = [r[2] for r in web.requests if r[0] == "GET"]
    assert {"bytes=0-9", f"bytes={(size - 1) // 10 * 10}-{size - 1}"} <= set(asked)
    assert len(asked) == len(range(0, size, 10)) + 3


def test_large_input_keeps_failing(vm, web, monkeypatch):
    monkeypatch.setattr(agent, "PART", 10)
    web.cut = [0] * 100
    result = vm.run("true", inputs=[vm.input("/w/in", bytes(25))])
    assert result["state"] == "SYSTEM_ERROR" and not vm.calls("run")
    assert result["error"].startswith("couldn't download input /w/in: got 0 of ")


@pytest.mark.parametrize("size", [30, 31])
def test_large_input_replaced_during_download(vm, web, monkeypatch, size):
    monkeypatch.setattr(agent, "PART", 10)
    monkeypatch.setattr(agent, "DOWNLOADS", 1)
    item, serve = vm.input("/w/in", b"a" * 30), agent.urlopen

    def replace(request, **options):
        reply = serve(request, **options)
        web.files["w/in"] = b"b" * size
        return reply

    monkeypatch.setattr(agent, "urlopen", replace)
    assert vm.run("true", inputs=[item])["error"] == "input /w/in changed after the task started"


def test_missing_input(vm, web):
    item = vm.input("/w/in")
    web.files.clear()
    error = vm.run("true", inputs=[item])["error"]
    assert "couldn't download input /w/in" in error and "404" in error and "sig=" not in error


def test_input_changed_since_submission(vm):
    result = vm.run("true", inputs=[vm.input("/w/in", b"12345", size=4)])
    assert result["error"] == "input /w/in is 5 bytes, but was 4 when the task started"


def test_public_input(vm, web):
    item = vm.input("/w/in", b"x" * 100, size=None)
    web.cut = [7]
    assert vm.run("cp ../in x", inputs=[item])["state"] == "COMPLETE"
    assert len(web.uploads["o/work/x"]) == 100


def test_public_input_without_a_size(vm, web):
    web.plain = True
    result = vm.run("cp ../in x", inputs=[vm.input("/w/in", b"x" * 100, size=None)])
    assert result["state"] == "COMPLETE" and len(web.uploads["o/work/x"]) == 100


# outputs


def test_links_and_special_files(vm, web, tmp_path):
    (tmp_path / "secret").write_text("the VM's own file")
    script = f"""
        echo r > real; mkdir sub empty; echo n > ../near
        ln -s real rel; ln -s /w/near abs; ln -s rel chain; ln -s ../near up
        ln -s ../../../../../../w/near over-the-top
        mkdir ../folder; echo f > ../folder/f; ln -s /w/folder linked-folder
        ln -s /usr/bin/env image; ln -s nope broken; ln -s loop loop; ln -s .. sub/cycle
        ln -s {tmp_path}/secret host; ln -s ../../../../secret host-rel
        ln -s {tmp_path} host-folder; mkfifo pipe
    """
    result = vm.run(script)
    assert result["state"] == "COMPLETE"
    good = {"real": b"r\n", "rel": b"r\n", "chain": b"r\n", "linked-folder/f": b"f\n"}
    good |= dict.fromkeys(("abs", "up", "over-the-top"), b"n\n")
    assert web.uploads == {f"o/work/{k}": v for k, v in good.items()}
    skipped = {n.split()[2].rstrip(":") for n in vm.notes}
    bad = {"image", "broken", "loop", "sub/cycle", "host", "host-rel", "host-folder", "pipe"}
    assert skipped == bad
    assert os.path.lexists(vm.home / "task/w/work/broken")


def test_folders_that_link_to_each_other(vm, web):
    vm.run("mkdir a b; echo 1 > a/1; echo 2 > b/2; ln -s ../b a/b; ln -s ../a b/a")
    assert set(web.uploads) == {f"o/work/{n}" for n in ("a/1", "a/b/2", "b/2", "b/a/1")}


def test_linked_inputs_are_skipped(vm, web):
    inputs = [vm.input("/w/in/0/a.bam"), vm.input("/w/in/d/x"), vm.input("/w/in/d/y")]
    script = """
        ln -s /w/in/0/a.bam soft; ln ../in/0/a.bam hard; ln -s soft chain
        ln -s /w/in/d folder; cp ../in/0/a.bam copy
    """
    result = vm.run(script, inputs=inputs)
    assert result["state"] == "COMPLETE" and web.uploads == {"o/work/copy": b"input"}
    linked = dict.fromkeys(("soft", "hard", "chain"), "/w/in/0/a.bam")
    linked |= {"folder/x": "/w/in/d/x", "folder/y": "/w/in/d/y"}
    assert result["linked_inputs"] == {f"/w/work/{k}": v for k, v in linked.items()}
    assert (
        "not uploading soft: it's a link to an input. If it's also a task output, use the original"
        " input instead."
    ) in vm.notes


def test_changed_linked_input_is_uploaded(vm, web):
    inputs = [vm.input("/w/in/a"), vm.input("/w/in/b")]
    script = 'ln ../in/a a; echo more >> a; ln ../in/b b; printf INPUT > "$ROOT/w/in/b"'
    result = vm.run(script, inputs=inputs)
    assert web.uploads == {"o/work/a": b"inputmore\n", "o/work/b": b"INPUT"}
    assert not result["linked_inputs"]


def test_many_notes_are_cut_short(vm):
    vm.run("for i in $(seq 120); do ln -s nope $i; done")
    assert len(vm.notes) == 101 and "20 more" in vm.notes[-1]


FILE = [{"path": "/w/work/out", "key": "o/out", "type": "FILE"}]


@pytest.mark.parametrize("script", ["true", "mkdir out", "ln -s /etc/passwd out"])
def test_missing_output(vm, web, script):
    result = vm.run(script, outputs=FILE)
    assert result["state"] == "SYSTEM_ERROR" and "didn't create /w/work/out" in result["error"]
    assert not web.uploads


def test_missing_output_after_a_failure(vm):
    result = vm.run("exit 2", outputs=FILE)
    assert result["state"] == "EXECUTOR_ERROR" and vm.notes == ["output /w/work/out wasn't created"]
    assert vm.run("exit 2", outputs=FILE, ignore_error=True)["state"] == "COMPLETE"


def test_output_file_that_links_to_an_input(vm, web):
    """The task asked for this one by name, so it's uploaded."""
    result = vm.run("ln -s /w/in out", inputs=[vm.input("/w/in")], outputs=FILE)
    assert result["state"] == "COMPLETE" and web.uploads == {"o/out": b"input"}


def test_log_path_replaced_by_a_link(vm, tmp_path):
    """A container can't make the worker write to the VM's own files."""
    victim = tmp_path / "victim"
    victim.write_text("safe")
    log = {"command": ["sh", "-c", "echo bad"], "stdout": "/w/work/log"}
    assert vm.run(f"ln -s {victim} log", log)["state"] == "COMPLETE"
    assert victim.read_text() == "safe"


def test_upload_is_retried(vm, web):
    web.refuse = {"o/work/a": 3}
    assert vm.run("echo 1 > a")["state"] == "COMPLETE"
    assert web.uploads == {"o/work/a": b"1\n"}


def test_upload_keeps_failing(vm, web):
    web.refuse = {"o/work/a": 1000}
    result = vm.run("echo 1 > a; echo 2 > b")
    assert result["state"] == "SYSTEM_ERROR"
    assert "couldn't upload output /w/work/a" in result["error"]
    assert [o["path"] for o in result["outputs"]] == ["/w/work/b"]


def test_poll(vm, capsys):
    agent.poll()
    assert json.loads(capsys.readouterr().out) == {"alive": False, "result": None, "status": None}
    vm.run("echo hi")
    agent.poll()
    reply = json.loads(capsys.readouterr().out)
    assert reply["result"]["state"] == "COMPLETE"
    assert reply["status"]["executors"][0]["stdout"] == "hi\n"
