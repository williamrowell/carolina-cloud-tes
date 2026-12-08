"""Sizing, bucket access, cleanup and the small parsers."""

import base64
import hashlib
import hmac
import json
import os
from datetime import timedelta

import httpx
import pytest
from fakes import FakeS3

from ccloud_tes import access, agent, clean
from ccloud_tes.api import ApiError, Busy, CarolinaCloud, redact
from ccloud_tes.remote import ssh_target
from ccloud_tes.runner import public_url_only
from ccloud_tes.sizing import GIB, Size, vm_size

BUCKET = access.Bucket("bkt", "https://acct.r2.cloudflarestorage.com", "auto", "AK", "SK")


@pytest.mark.parametrize(
    ("resources", "input_bytes", "size"),
    [
        ({}, 0, Size(1, 3, 40)),
        ({"cpu_cores": 2, "ram_gb": 3.221225472, "disk_gb": 1.073741824}, 0, Size(2, 4, 40)),
        ({"ram_gb": 3.3}, 100 * GIB, Size(1, 5, 240)),
        ({"disk_gb": 107.3741824}, 0, Size(1, 3, 220)),
    ],
)
def test_size(resources, input_bytes, size):
    assert vm_size(resources, input_bytes) == size


def test_r2_credentials():
    creds = access.r2_upload_credentials(BUCKET, ["o/1/work/"], ["o/1/stdout"], 60)
    token = base64.b64decode(creds["AWS_SESSION_TOKEN"]).decode()
    assert token.startswith("jwt/")
    body, _, signature = token[4:].rpartition(".")
    want = hmac.new(b"SK", body.encode(), hashlib.sha256).digest()
    assert base64.urlsafe_b64decode(signature + "==") == want
    claims = json.loads(base64.urlsafe_b64decode(body.split(".")[1] + "=="))
    assert claims["exp"] - claims["iat"] == 60
    assert (claims["sub"], claims["iss"]) == ("acct", "AK")
    assert claims["aud"] == "acct.r2.cloudflarestorage.com"
    assert claims["paths"] == {"prefixPaths": ["o/1/work/"], "objectPaths": ["o/1/stdout"]}
    assert "GetObject" not in claims["actions"] and "DeleteObject" not in claims["actions"]
    assert creds["AWS_SECRET_ACCESS_KEY"] == hashlib.sha256(token[4:].encode()).hexdigest()


def test_worker_task_has_no_bucket_keys(monkeypatch):
    a = access.Access(BUCKET)
    listing = FakeS3({"in/d/x": b"1", "in/d/sub/y z": b"22"})
    monkeypatch.setattr(a.s3, "get_paginator", listing.get_paginator)
    monkeypatch.setattr(a.s3, "head_object", lambda **k: {"ContentLength": 5})
    request = {
        "executors": [],
        "inputs": [
            {"url": "s3://bkt/in/a%20b", "path": "/w/a b"},
            {"url": "s3://bkt/in/d", "path": "/w/d", "type": "DIRECTORY"},
            {"url": "s3://bkt/in/none", "path": "/w/none", "type": "DIRECTORY"},
            {"path": "/w/cmd", "content": "true"},
        ],
        "outputs": [
            {"url": "s3://bkt/o/1/work", "path": "/w/work", "type": "DIRECTORY"},
            {"url": "s3://bkt/o/1/stdout", "path": "/w/stdout", "type": "FILE"},
        ],
    }
    assert a.input_bytes(request) == 5 + 3
    task, creds = a.worker_task("t", request, 3600)
    paths = [i["path"] for i in task["inputs"]]
    assert paths == ["/w/a b", "/w/d/sub/y z", "/w/d/x", "/w/cmd"]
    assert "/bkt/in/a%20b?" in task["inputs"][0]["url"] and "X-Amz-Sig" in task["inputs"][0]["url"]
    assert task["volumes"] == ["/w/none"]
    assert "SK" not in creds.values() and "AWS_SESSION_TOKEN" in creds


def test_bucket_must_be_on_r2():
    bucket = access.Bucket("b", "https://s3.us-east-1.wasabisys.com", "us-east-1", "a", "s")
    with pytest.raises(access.AccessError, match="not on Cloudflare R2"):
        access.Access(bucket).check(wait=0)


def test_small_parsers():
    assert ssh_target("ssh -p 30140 ccloud@login.x.io") == [
        "-p",
        "30140",
        "--",
        "ccloud@login.x.io",
    ]
    assert access.guess_region("https://s3.us-east-2.wasabisys.com") == "us-east-2"
    assert access.guess_region(BUCKET.endpoint) == "auto"
    assert access.split_s3(access.join_s3("b", "a b/ü%.txt")) == ("b", "a b/ü%.txt")
    assert public_url_only('GET "https://h/k?sig=1&x=2": 403') == 'GET "https://h/k": 403'
    assert redact({"a": [{"s3_secret_key": 1, "b": 2}], "original_ccloud_password": 3}) == {
        "a": [{"b": 2}]
    }


def test_account_limit_errors():
    def error(requested):
        body = {"message": "m", "bottleneck": ["account_cpus"], "limit": {"cpus": 128}}
        reply = httpx.Response(422, json={**body, "requested": {"cpus": requested}})
        cloud = CarolinaCloud("k", "http://x/", transport=httpx.MockTransport(lambda r: reply))
        with pytest.raises(ApiError) as e:
            cloud.create_vm({})
        return e.value

    assert isinstance(error(64), Busy)
    assert not isinstance(error(200), Busy)


# cleaning


def sprocket_run(folder, outputs, *tasks):
    (folder / "inputs.json").write_text("{}")
    for i, name in enumerate(tasks):
        attempt = folder / "calls" / str(i) / "attempts" / "0"
        attempt.mkdir(parents=True)
        (attempt / "tes_outputs").write_text(f"s3://bkt/sprocket/outputs/{name}/")
    if outputs is not None:
        (folder / "outputs.json").write_text(json.dumps(outputs))
    return folder


def objects():
    names = ["t1/work/b", "t1/stdout", "t2/work/c", "t2/work/c2", "t2/work/d/1", "t2/work/d/2/3"]
    names += ["t22/work/x", "t10/work/x"]
    found = {f"sprocket/outputs/{n}": b"xx" for n in names}
    return FakeS3(found | {"sprocket/inputs/a": b"a"})


def short(items):
    return [o["Key"].removeprefix("sprocket/outputs/") for o in items]


def test_clean_sprocket(tmp_path):
    base = "s3://bkt/sprocket/outputs/t2/work"
    outputs = {"w.c": f"{base}/c", "w.nested": [{"d": f"{base}/d/"}], "w.n": 1}
    s3, run = objects(), sprocket_run(tmp_path, outputs, "t1", "t2")
    plan = clean.plan_run(s3, "bkt", run)
    assert plan.engine == "sprocket"
    assert short(plan.keep) == ["t2/work/c", "t2/work/d/1", "t2/work/d/2/3"]
    assert short(plan.delete) == ["t1/stdout", "t1/work/b", "t2/work/c2"]
    clean.delete(s3, "bkt", plan)
    assert len(s3.objects) == 6 and "sprocket/inputs/a" in s3.objects


def test_clean_refuses_unfinished(tmp_path):
    run = sprocket_run(tmp_path, None, "t1")
    with pytest.raises(clean.CleanError, match="--force"):
        clean.plan_run(objects(), "bkt", run)
    assert len(clean.plan_run(objects(), "bkt", run, force=True).delete) == 2


def test_clean_refuses_folder_of_runs(tmp_path):
    run = tmp_path / "2026"
    run.mkdir()
    sprocket_run(run, {}, "t1")
    with pytest.raises(clean.CleanError, match="isn't a run folder"):
        clean.plan_run(objects(), "bkt", tmp_path, force=True)


@pytest.mark.parametrize("url", ["s3://bkt/", "s3://bkt/sprocket/", "s3://other/a/b/"])
def test_clean_refuses_broad_or_foreign_prefix(tmp_path, url):
    (tmp_path / "tes_outputs").write_text(url)
    (tmp_path / "inputs.json").write_text("{}")
    (tmp_path / "outputs.json").write_text("{}")
    with pytest.raises(clean.CleanError):
        clean.plan_run(objects(), "bkt", tmp_path)


def test_clean_miniwdl(tmp_path):
    attempt = tmp_path / "call-t" / "tes_attempts" / "1"
    attempt.mkdir(parents=True)
    (attempt / "tes_outputs").write_text("s3://bkt/sprocket/outputs/t2/\nminiwdl\n")
    for folder in (tmp_path, tmp_path / "call-t"):
        (folder / "inputs.json").write_text("{}")
    (tmp_path / "call-t" / "outputs.json").write_text("{}")
    (tmp_path / "workflow.log").write_text("")
    with pytest.raises(clean.CleanError, match="still going"):
        clean.plan_run(objects(), "bkt", tmp_path / "call-t")
    out = tmp_path / "out" / "c"
    (tmp_path / "outputs.json").write_text(json.dumps({"w.c": str(out), "w.s": "/not/a/file"}))
    with pytest.raises(clean.CleanError, match="missing locally"):
        clean.plan_run(objects(), "bkt", tmp_path)
    out.parent.mkdir()
    out.write_text("x")
    plan = clean.plan_run(objects(), "bkt", tmp_path)
    assert plan.engine == "miniwdl" and len(plan.delete) == 4 and not plan.keep


def test_clean_inputs():
    s3 = objects()
    old = clean.plan_inputs(s3, "bkt", ["sprocket/inputs"], timedelta(days=1))
    assert [o["Key"] for o in old.delete] == ["sprocket/inputs/a"]
    assert not clean.plan_inputs(s3, "bkt", ["sprocket/inputs"], timedelta(days=9999)).delete
    with pytest.raises(clean.CleanError):
        clean.plan_inputs(s3, "bkt", ["/"], timedelta(days=1))


# the VM agent


def test_prune(tmp_path):
    root = tmp_path
    work = root / "mnt/work"
    (work / "sub").mkdir(parents=True)
    (root / "mnt/in").mkdir()
    (root / "mnt/in/a").write_text("a")
    (work / "real").write_text("r")
    good = {"abs": "/mnt/in/a", "rel": "real", "up": "../in/a", "chain": "abs", "dir": "/mnt/in"}
    bad = {"image": "/usr/bin/python3", "dangling": "nope", "escape": "../../../x", "loop": "loop"}
    bad |= {"sub/cycle": "..", "host": str(tmp_path / "mnt/in/a")}
    for name, target in (good | bad).items():
        os.symlink(target, work / name)
    os.mkfifo(work / "pipe")
    agent.prune(str(root), str(work))
    assert {p.name for p in work.iterdir()} == {*good, "real", "sub"}
    assert not list((work / "sub").iterdir())


def test_poll_returns_whole_lines(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(agent, "HOME", str(tmp_path))
    monkeypatch.setattr(agent, "MAX_CHUNK", 8)

    def poll(offset):
        agent.poll(offset)
        return json.loads(capsys.readouterr().out)

    assert poll(0) == {"events": "", "offset": 0, "more": False, "alive": False, "result": None}
    (tmp_path / "events.ndjson").write_bytes(b"1\n2\n" + b"3" * 20 + b"\n4")
    assert poll(0)["events"] == "1\n2\n" and poll(0)["more"]
    assert poll(4)["events"] == "3" * 20 + "\n"
    assert poll(25) == {"events": "", "offset": 25, "more": False, "alive": False, "result": None}
