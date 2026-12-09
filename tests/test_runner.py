"""Every way a task can end, and that its VM is always destroyed first."""

import json

import httpx
import pytest
from fakes import status

from ccloud_tes.access import AccessError
from ccloud_tes.remote import RemoteError, SshDown


def gone(rig):
    """No VM left, in the cloud or on our books."""
    assert not rig.cloud.vms
    assert not rig.store.live_vms()
    assert not list((rig.folder / "keys").glob("*"))


def test_success(rig):
    r = rig()
    r.submit()
    task = r.reach("RUNNING")
    assert task["log"]["logs"][0]["stderr"] == "working\n"
    assert r.cloud.vms
    r.vms.finish(code=3)
    task = r.reach("COMPLETE")
    gone(r)
    log = task["log"]
    assert log["logs"][0]["exit_code"] == 3
    out = {"url": "s3://bkt/out/a%20b.txt", "path": "/w/a b.txt", "size_bytes": "3"}
    assert log["outputs"] == [out]
    assert log["metadata"]["peak_memory_bytes"] == "123"
    assert log["metadata"]["vm_host"] == "host-7"
    assert not [k for k in log if k.startswith("_")]
    spec = r.cloud.created[0]
    assert spec["password_auth"] is False and spec["wants_public_ipv4"] is False
    assert spec["public_key"].startswith("ssh-ed25519 ")


def test_no_secrets_are_stored(rig):
    r = rig()
    r.submit()
    r.reach("RUNNING")
    r.vms.finish()
    task = r.reach("COMPLETE")
    metadata = json.dumps(r.store.metadata("t1"))
    assert "hunter2" not in metadata and "SECRET" not in metadata
    assert "someone@example.com" in metadata
    assert "someone@example.com" not in json.dumps(task)
    kinds = {m["kind"] for m in r.store.metadata("t1")}
    assert kinds >= {"vm_created", "vm", "vm_deleting", "vm_gone", "account", "usage", "worker_log"}
    assert r.store.pricing_at("0")["data"] == {"vcpu": 0.01}


def test_executor_error(rig):
    r = rig()
    r.submit()
    r.reach("RUNNING")
    r.vms.finish("EXECUTOR_ERROR", 1)
    r.reach("EXECUTOR_ERROR")
    gone(r)


def test_final_state_waits_for_destroy(rig):
    r = rig(destroy_patience=60)
    r.submit()
    r.reach("RUNNING")
    r.cloud.on_delete = [httpx.Response(500)] * 5
    r.vms.finish()
    r.until(lambda: len(r.cloud.on_delete) < 4)
    assert r.state() == "RUNNING"
    r.reach("COMPLETE")
    gone(r)


def test_result_is_reported_if_destroy_keeps_failing(rig):
    r = rig()
    r.submit()
    r.reach("RUNNING")
    r.cloud.on_delete = [httpx.Response(500)] * 30
    r.vms.finish()
    r.reach("COMPLETE")
    assert r.cloud.vms
    r.until(lambda: not r.store.live_vms(), "the VM to be destroyed in the end")
    gone(r)


@pytest.mark.parametrize(("preemptible", "state"), [(True, "PREEMPTED"), (False, "SYSTEM_ERROR")])
@pytest.mark.parametrize("how", ["deleted", "shut_off", "unreachable", "worker died"])
def test_lost_vm(rig, preemptible, state, how):
    r = rig()
    r.submit(preemptible=preemptible)
    r.reach("RUNNING")
    if how == "worker died":
        r.vms.alive = False
    else:
        r.vms.down = True
    if how == "deleted":
        r.cloud.vms.clear()
    elif how == "shut_off":
        next(iter(r.cloud.vms.values()))["state"] = "shut_off"
    task = r.reach(state)
    assert task["log"]["system_logs"]
    gone(r)


def test_own_network_outage_is_not_a_lost_vm(rig):
    r = rig(lost_after=0.1)
    r.submit()
    r.reach("RUNNING")
    r.vms.down = r.cloud.down = True
    r.runner.stop_event.wait(0.4)
    assert r.state() == "RUNNING"
    r.cloud.down = r.vms.down = False
    r.vms.finish()
    r.reach("COMPLETE")


def test_worker_failure(rig):
    r = rig()
    r.submit()
    r.reach("RUNNING")
    r.vms.result = {"state": "SYSTEM_ERROR", "error": "couldn't pull image nope"}
    task = r.reach("SYSTEM_ERROR")
    assert task["log"]["system_logs"][-1] == "couldn't pull image nope"
    gone(r)


def test_outputs_do_not_match_the_bucket(rig):
    r = rig()
    r.access.checks = [AccessError("offline"), ["/w/a b.txt"]]
    r.submit()
    r.reach("RUNNING")
    r.vms.finish()
    message = r.reach("SYSTEM_ERROR")["log"]["system_logs"][-1]
    assert "missing from the bucket" in message and "/w/a b.txt" in message
    gone(r)


def test_bucket_check_waits_out_an_outage(rig):
    r = rig(lost_after=10)
    r.access.checks = [AccessError("offline")] * 3
    r.submit()
    r.reach("RUNNING")
    r.vms.finish()
    r.reach("COMPLETE")
    assert not r.access.checks


def test_setup_failure_and_retry(rig):
    r = rig()
    r.vms.setup_faults = [SshDown("dropped"), SshDown("dropped"), RemoteError("no docker")]
    r.submit()
    task = r.reach("SYSTEM_ERROR")
    assert task["log"]["system_logs"] == ["no docker"]
    assert r.vms.setups == 3
    gone(r)


def test_vm_never_boots(rig):
    r = rig(boot_timeout=0.1)
    r.vms.down = True
    r.submit()
    assert "wasn't ready in time" in r.reach("SYSTEM_ERROR")["log"]["system_logs"][-1]
    gone(r)


def test_vm_is_shut_off_before_first_boot(rig):
    r = rig(boot_timeout=30)
    r.cloud.initial_state = "shut_off"
    r.submit()
    r.until(lambda: any(m["data"].get("state") == "shut_off" for m in r.store.metadata("t1")))
    next(iter(r.cloud.vms.values()))["state"] = "running"
    r.reach("RUNNING")


def test_time_limit(rig):
    r = rig(max_hours=0.2 / 3600)
    r.submit()
    assert "hour limit" in r.reach("SYSTEM_ERROR")["log"]["system_logs"][-1]
    gone(r)


# creating VMs


def busy(status=422):
    body = {"message": "full", "bottleneck": ["cpus"], "nearest_available": {}}
    return httpx.Response(status, json=body, headers={"Retry-After": "1"})


def test_waits_for_capacity(rig, monkeypatch):
    monkeypatch.setattr("ccloud_tes.api.Busy.retry_after", 0.01)
    r = rig()
    r.cloud.on_create = [busy(), busy(), busy(429)]
    r.submit()
    r.until(lambda: len(r.cloud.created) == 3)
    assert r.state() == "QUEUED"
    r.reach("RUNNING")
    errors = [m["data"] for m in r.store.metadata("t1") if m["kind"] == "api_error"]
    assert [e["status"] for e in errors] == [422, 422, 429]
    assert errors[0]["body"]["bottleneck"] == ["cpus"]


def test_refused_create(rig):
    r = rig()
    r.cloud.on_create = [httpx.Response(403, json={"detail": "add a payment method"})]
    r.submit()
    assert "payment method" in r.reach("SYSTEM_ERROR")["log"]["system_logs"][-1]
    gone(r)


@pytest.mark.parametrize("landed", [True, False])
def test_create_times_out(rig, landed):
    """We don't hear back. Whether or not the VM was created, we end up with exactly one."""
    r = rig()

    def fault(spec):
        if landed:
            r.cloud.add(spec)
        return httpx.ReadTimeout("no answer")

    r.cloud.on_create = [fault]
    r.submit()
    r.reach("RUNNING")
    assert len(r.cloud.vms) == 1
    assert len(r.cloud.created) == (1 if landed else 2)
    assert len({s["name"] for s in r.cloud.created}) == 1
    r.vms.finish()
    r.reach("COMPLETE")
    gone(r)


def test_cancel_while_create_is_unconfirmed(rig):
    """A VM that shows up only after the task is canceled is still destroyed."""
    r = rig(settle=0.5, destroy_patience=60)
    specs = []

    def fault(spec):
        specs.append(spec)
        return httpx.ReadTimeout("no answer")

    r.cloud.on_create = [fault]
    r.submit()
    r.until(lambda: specs)
    r.runner.cancel("t1")
    r.runner.stop_event.wait(0.1)
    r.cloud.add(specs[0])
    r.reach("CANCELED")
    assert r.cloud.deleted == [specs[0]["name"]]
    gone(r)


# queueing


def test_queue_respects_limits(rig):
    r = rig()
    r.runner.budget.limits = (4, 256, 1000)
    for i in range(3):
        r.submit(f"t{i}", cpu_cores=2)
    r.until(lambda: len(r.cloud.vms) == 2)
    r.runner.stop_event.wait(0.1)
    assert len(r.cloud.vms) == 2
    r.vms.finish()
    for i in range(3):
        r.reach("COMPLETE", f"t{i}")
    gone(r)


def test_task_larger_than_account(rig):
    r = rig()
    r.submit(cpu_cores=200)
    assert "account limit" in r.reach("SYSTEM_ERROR")["log"]["system_logs"][-1]
    assert not r.cloud.created


# canceling


def test_cancel_queued(rig):
    r = rig()
    r.runner.budget.limits = (1, 256, 1000)
    r.submit("t1")
    r.reach("RUNNING")
    r.submit("t2")
    r.runner.cancel("t2")
    r.reach("CANCELED", "t2")
    assert len(r.cloud.created) == 1


def test_cancel_running(rig):
    r = rig(poll=30)
    r.submit()
    r.reach("RUNNING")
    r.runner.cancel("t1")
    r.reach("CANCELED")
    gone(r)


def test_cancel_during_boot(rig):
    r = rig(boot_timeout=30)
    r.vms.down = True
    r.submit()
    r.until(lambda: r.cloud.vms)
    r.runner.cancel("t1")
    r.reach("CANCELED")
    gone(r)


# restarting


def test_restart_while_running(rig):
    r = rig()
    r.submit()
    r.reach("RUNNING")
    r.restart(r.vms.finish)
    task = r.reach("COMPLETE")
    assert len(r.cloud.created) == 1 and len(r.vms.jobs) == 1
    assert task["log"]["start_time"] == status()["start_time"]
    gone(r)


def test_restart_does_not_step_back_to_initializing(rig):
    r = rig()
    r.submit()
    r.reach("RUNNING")
    r.vms.down = r.cloud.down = True
    r.restart()
    assert r.state() == "RUNNING"
    r.cloud.down = r.vms.down = False


def test_restart_during_boot(rig):
    r = rig(boot_timeout=30)
    r.vms.down = True
    r.submit()
    r.until(lambda: r.store.vm("t1") and r.store.vm("t1")["stage"] == "booting")
    r.restart(lambda: setattr(r.vms, "down", False))
    r.reach("RUNNING")
    assert len(r.cloud.created) == 1


def test_crash_during_create(rig):
    """The process died after asking for a VM and before saving the answer."""
    r = rig()
    r.submit()
    r.reach("RUNNING")

    def forget():
        r.store.update_vm("t1", stage="creating", ssh=None, created=None)
        r.store.set_state("t1", "QUEUED", {})

    r.restart(forget)
    r.reach("RUNNING")
    assert len(r.cloud.created) == 1


def test_restart_during_destroy(rig):
    r = rig(destroy_patience=60)
    r.submit()
    r.reach("RUNNING")
    r.cloud.on_delete = [httpx.Response(500)] * 1000
    r.vms.finish()
    r.until(lambda: r.store.task("t1")["log"].get("_final"))
    r.restart(r.cloud.on_delete.clear)
    r.reach("COMPLETE")
    gone(r)


def test_restart_destroys_vms_of_finished_tasks_only(rig):
    r = rig()
    r.cloud.add({"name": "someone-elses"})
    r.submit()
    r.reach("RUNNING")
    r.cloud.on_delete = [httpx.Response(500)] * 10000
    r.vms.finish()
    r.reach("COMPLETE")
    r.restart(r.cloud.on_delete.clear)
    r.until(lambda: not r.store.live_vms())
    assert list(r.cloud.vms) == ["someone-elses"]


def test_cancel_survives_restart(rig):
    r = rig()
    r.submit()
    r.reach("RUNNING")
    r.restart(lambda: r.store.request_cancel("t1"))
    r.reach("CANCELED")
    gone(r)


def test_restart_counts_existing_vms(rig):
    r = rig()
    r.budget = (2, 256, 1000)
    r.submit("t1", cpu_cores=2)
    r.reach("RUNNING")
    r.restart()
    r.submit("t2", cpu_cores=1)
    r.runner.stop_event.wait(0.1)
    assert r.state("t2") == "QUEUED" and len(r.cloud.vms) == 1
