import pytest
from fakes import TASK
from starlette.testclient import TestClient

from ccloud_tes.server import PREFIX, make_app


@pytest.fixture
def api(rig):
    r = rig()
    client = TestClient(make_app(r.runner, "bkt", "tok"), base_url="http://test")
    client.headers["Authorization"] = "Bearer tok"
    client.rig = r
    return client


def submit(api, **changes):
    return api.post(f"{PREFIX}/tasks", json={**TASK, **changes})


def test_token(api):
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer nope"}):
        assert api.get(f"{PREFIX}/tasks", headers=headers).status_code == 401
        assert api.post(f"{PREFIX}/tasks", json=TASK, headers=headers).status_code == 401
    assert not api.rig.store.list_tasks()
    info = api.get(f"{PREFIX}/service-info").json()
    assert info["type"]["artifact"] == "tes"


def test_round_trip_and_views(api):
    inputs = [{"path": "/w/cmd", "content": "echo hi"}]
    outputs = [{"path": "/w/out", "url": "s3://bkt/o/1/work", "type": "DIRECTORY"}]
    task_id = submit(api, inputs=inputs, outputs=outputs, state="COMPLETE").json()["id"]
    api.rig.reach("RUNNING", task_id)
    url = f"{PREFIX}/tasks/{task_id}"
    assert api.get(url).json() == {"id": task_id, "state": "RUNNING"}
    full = api.get(url, params={"view": "FULL"}).json()
    assert full["inputs"] == inputs
    assert full["logs"][0]["logs"][0]["stderr"] == "working\n"
    api.rig.vms.finish(code=3)
    api.rig.reach("COMPLETE", task_id)
    basic = api.get(url, params={"view": "BASIC"}).json()
    assert basic["inputs"] == [{"path": "/w/cmd"}]
    log = basic["logs"][0]
    assert log["logs"][0]["exit_code"] == 3 and "stderr" not in log["logs"][0]
    assert "system_logs" not in log
    assert not [k for k in log if k.startswith("_")]


def test_cancel(api):
    task_id = submit(api).json()["id"]
    assert api.post(f"{PREFIX}/tasks/{task_id}:cancel").json() == {}
    api.rig.reach("CANCELED", task_id)
    assert api.post(f"{PREFIX}/tasks/{task_id}:cancel").status_code == 200
    assert api.post(f"{PREFIX}/tasks/nope:cancel").status_code == 404
    assert api.get(f"{PREFIX}/tasks/nope").status_code == 404


def test_list(api):
    for i in range(5):
        api.rig.store.add_task(f"t{i}", {**TASK, "name": f"n{i}", "tags": {"g": str(i % 2)}})

    def ids(**params):
        return [t["id"] for t in api.get(f"{PREFIX}/tasks", params=params).json()["tasks"]]

    assert ids() == ["t4", "t3", "t2", "t1", "t0"]
    assert ids(tag_key="g", tag_value="1") == ["t3", "t1"]
    assert len(ids(tag_key="g")) == 5 and ids(tag_key="other") == []
    assert ids(name_prefix="n3") == ["t3"]
    assert ids(state="COMPLETE") == []
    page = api.get(f"{PREFIX}/tasks", params={"page_size": 3}).json()
    assert len(page["tasks"]) == 3
    assert ids(page_size=3, page_token=page["next_page_token"]) == ["t1", "t0"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"executors": []}, "at least one executor"),
        ({"executors": [{"image": "x"}]}, "command"),
        ({"inputs": [{"path": "/a", "url": "s3://other/x"}]}, "isn't in this server's bucket"),
        ({"inputs": [{"path": "/a", "url": "file:///etc/passwd"}]}, "unsupported input URL"),
        ({"inputs": [{"path": "a", "url": "s3://bkt/x"}]}, "absolute"),
        ({"inputs": [{"path": "/a"}]}, "url or content"),
        ({"outputs": [{"path": "/a/b", "url": "s3://other/x"}]}, "output URL"),
        ({"outputs": [{"path": "/a/b", "url": "s3://bkt/"}]}, "output URL"),
        ({"outputs": [{"path": "/a/*.txt", "url": "s3://bkt/x"}]}, "wildcards"),
        ({"outputs": [{"path": "/a", "url": "s3://bkt/x"}]}, "directly in /"),
        ({"outputs": [{"path": "/", "url": "s3://bkt/x", "type": "DIRECTORY"}]}, "can't be /"),
        ({"volumes": ["/"]}, "can't be /"),
        ({"executors": [{"image": "x", "command": ["x"], "stdout": "/a/../b"}]}, "absolute"),
        ({"resources": {"backend_parameters": {"gpu": "1"}}}, "GPU"),
        ({"resources": {"backend_parameters": {"ccloud_tier": "fast"}}}, "ccloud_tier"),
        ({"resources": {"cpu_cores": 1000}}, "largest VM"),
        ({"resources": {"ram_gb": "lots"}}, "positive number"),
    ],
)
def test_refused(api, changes, message):
    response = submit(api, **changes)
    assert response.status_code == 400
    assert message in response.json()["msg"]
    assert not api.rig.store.list_tasks()
