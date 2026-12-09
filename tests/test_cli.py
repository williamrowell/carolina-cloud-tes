"""The ccloud-tes command."""

import json
import sys

import pytest

from ccloud_tes import __main__ as cli
from ccloud_tes.api import ApiError
from ccloud_tes.store import Store

if sys.version_info >= (3, 11):
    import tomllib
else:
    tomllib = pytest.importorskip("tomli")


class FakeCloud:
    def __init__(self, *args):
        pass

    def bucket(self, name):
        if name != "bkt":
            raise ApiError(f"no bucket named {name!r}")
        endpoint = "acct.r2.cloudflarestorage.com"
        return {"endpoint": endpoint, "access_key": "AK", "secret_key": 'S"K\\'}


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("CCLOUD_API_KEY", "fake")
    monkeypatch.setattr(cli, "CarolinaCloud", FakeCloud)
    (tmp_path / "token").write_text("tok")
    return lambda *args: cli.main(["sprocket-config", "--state-dir", str(tmp_path), *args])


def test_sprocket_config(config, capsys):
    config("--bucket", "bkt", "--port", "9999")
    run = tomllib.loads(capsys.readouterr().out)["run"]
    backend = run["backends"]["default"]
    assert backend["service"] == "http://127.0.0.1:9999/ga4gh/tes/v1/"
    assert backend["inputs"] == "s3://bkt/sprocket/inputs/"
    assert backend["outputs"] == "s3://bkt/sprocket/outputs/"
    assert backend["auth"] == {"type": "bearer", "token": "tok"}
    assert run["storage"]["s3"] == {
        "endpoint": "https://acct.r2.cloudflarestorage.com",
        "region": "auto",
        "auth": {"access_key_id": "AK", "secret_access_key": 'S"K\\'},
    }


def test_sprocket_config_stays_off_the_terminal(config, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    with pytest.raises(SystemExit, match="isn't shown here"):
        config("--bucket", "bkt")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("problem", ["bucket", "key"])
def test_failed_sprocket_config_is_not_valid_toml(config, capsys, monkeypatch, problem):
    if problem == "key":
        monkeypatch.delenv("CCLOUD_API_KEY")
    with pytest.raises(SystemExit):
        config("--bucket", "bkt" if problem == "key" else "other")
    with pytest.raises(tomllib.TOMLDecodeError):
        tomllib.loads(capsys.readouterr().out)


def at(clock, kind, **data):
    return {"time": f"2026-01-01T{clock}.000Z", "kind": kind, "data": data}


def test_vm_cost(monkeypatch):
    created = at("10:00:00", "vm_created", hourly_cost_usd=None)
    running = at("10:00:30", "vm", hourly_cost_usd=0.019)
    gone = at("10:30:00", "vm_gone", name="tes-1")
    want = {"vm_lifetime_seconds": 1800, "vm_estimated_cost_usd": 0.0095}
    assert cli.vm_cost([created, running, gone]) == want
    assert cli.vm_cost([created, gone]) == {"vm_lifetime_seconds": 1800}
    assert cli.vm_cost([]) == {}
    monkeypatch.setattr(cli, "now", lambda: "2026-01-01T11:00:00.000Z")  # not destroyed yet
    assert cli.vm_cost([created, running])["vm_estimated_cost_usd"] == 0.019


def test_show_includes_cost(tmp_path, capsys):
    store = Store(tmp_path / "tasks.db")
    store.add_task("t1", {"name": "hello"})
    store.record("t1", "vm_created", {"hourly_cost_usd": 0.019})
    store.record("t1", "vm_gone", {"name": "tes-1"})
    cli.main(["show", "--state-dir", str(tmp_path), "t1"])
    assert "vm_estimated_cost_usd: 0.0000" in capsys.readouterr().out
    cli.main(["show", "--state-dir", str(tmp_path), "t1", "--json"])
    assert json.loads(capsys.readouterr().out)["cost"]["vm_lifetime_seconds"] == 0


def test_tasks_from_an_older_version(tmp_path, monkeypatch):
    """The server won't start while an older version's task is on a VM, and leaves it alone."""
    monkeypatch.delenv("CCLOUD_API_KEY", raising=False)
    serve = ["serve", "--bucket", "bkt", "--state-dir", str(tmp_path)]
    store = Store(tmp_path / "tasks.db")
    for task, stage in (("t1", "started"), ("t2", "booting"), ("t3", "started")):
        store.add_task(task, {})
        store.add_vm(task, f"tes-{task}", {})
        store.update_vm(task, stage=stage)
    store.set_state("t3", "RUNNING", {"_final": "COMPLETE"})  # only its VM is left to destroy
    for _ in range(2):
        with pytest.raises(SystemExit, match=r"can't follow them: t1\."):
            cli.main(serve)
    store.set_state("t1", "COMPLETE")
    with pytest.raises(SystemExit, match="CCLOUD_API_KEY"):
        cli.main(serve)
    store.set_state("t2", "RUNNING")
    store.update_vm("t2", stage="started")  # by this version
    with pytest.raises(SystemExit, match="CCLOUD_API_KEY"):
        cli.main(serve)
