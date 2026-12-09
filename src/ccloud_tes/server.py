"""The GA4GH Task Execution Service 1.1 API."""

from __future__ import annotations

import hmac
import json
import secrets
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from . import sizing
from .access import split_s3, tidy
from .runner import Runner
from .store import TERMINAL

PREFIX = "/ga4gh/tes/v1"
TIERS = ("general-purpose", "high-performance")
VIEWS = ("MINIMAL", "BASIC", "FULL")
STATES = TERMINAL | {"UNKNOWN", "QUEUED", "INITIALIZING", "RUNNING", "PAUSED", "CANCELING"}


class BadRequest(Exception):
    pass


def _need(condition: Any, message: str) -> None:
    if not condition:
        raise BadRequest(message)


def _absolute(path: Any, what: str) -> None:
    ok = isinstance(path, str) and path.startswith("/") and ".." not in path.split("/")
    _need(ok, f"{what} must be an absolute path: {path!r}")


def _in_folder(path: Any, what: str) -> None:
    """Its folder is mounted in the container, and / can't be."""
    _absolute(path, what)
    _need(tidy(path).count("/") > 1, f"{what} can't be directly in /: {path!r}")


def _dicts(body: dict[str, Any], name: str) -> list[dict[str, Any]]:
    items = body.get(name) or []
    ok = isinstance(items, list) and all(isinstance(i, dict) for i in items)
    _need(ok, f"{name} must be a list of objects")
    return items


def clean_request(body: Any, bucket: str) -> dict[str, Any]:
    """Check a submitted task and return the parts of it we use."""
    _need(isinstance(body, dict), "the task must be a JSON object")
    keep = ("name", "description", "inputs", "outputs", "resources", "executors", "volumes", "tags")
    task = {k: body[k] for k in keep if body.get(k) is not None}

    executors = _dicts(task, "executors")
    _need(executors, "a task needs at least one executor")
    for executor in executors:
        image, command = executor.get("image"), executor.get("command")
        _need(isinstance(image, str) and image, "each executor needs an image")
        executor["image"] = image.removeprefix("docker://")
        ok = isinstance(command, list) and command and all(isinstance(c, str) for c in command)
        _need(ok, "each executor needs a command, as a list of strings")
        for key in ("stdout", "stderr"):
            if executor.get(key):
                _in_folder(executor[key], key)
        for key in ("stdin", "workdir"):
            if executor.get(key):
                _absolute(executor[key], key)
        env = executor.get("env") or {}
        ok = isinstance(env, dict) and all(isinstance(v, str) for v in env.values())
        _need(ok, "env must map strings to strings")

    for item in _dicts(task, "inputs"):
        _absolute(item.get("path"), "input path")
        _need(tidy(item["path"]) != "/", "an input path can't be /")
        url = item.get("url")
        if not url:
            _need(item.get("content"), f"input {item['path']} needs a url or content")
        elif url.startswith("s3://"):
            _need(
                split_s3(url)[0] == bucket, f"input {url} isn't in this server's bucket, {bucket}"
            )
        else:
            _need(urlsplit(url).scheme in ("http", "https"), f"unsupported input URL: {url}")

    for item in _dicts(task, "outputs"):
        path, kind = item.get("path"), item.get("type") or "FILE"
        _need(kind in ("FILE", "DIRECTORY"), f"unknown output type: {kind}")
        if kind == "FILE":
            _in_folder(path, "output path")
        _absolute(path, "output path")
        _need(tidy(path) != "/", "an output path can't be /")
        _need(
            not item.get("path_prefix") and not set("*?[") & set(path),
            f"wildcards in output paths aren't supported: {path}",
        )
        url = item.get("url") or ""
        ok = url.startswith("s3://") and split_s3(url)[0] == bucket and split_s3(url)[1].strip("/")
        _need(ok, f"output URL must be a path in s3://{bucket}/: {url!r}")

    volumes = task.get("volumes") or []
    _need(isinstance(volumes, list), "volumes must be a list")
    for volume in volumes:
        _absolute(volume, "volume")
        _need(tidy(volume) != "/", "a volume can't be /")

    tags = task.get("tags") or {}
    ok = isinstance(tags, dict) and all(isinstance(v, str) for v in tags.values())
    _need(ok, "tags must map strings to strings")

    resources = task.get("resources") or {}
    _need(isinstance(resources, dict), "resources must be an object")
    for key in ("cpu_cores", "ram_gb", "disk_gb"):
        value = resources.get(key) or 0
        ok = isinstance(value, (int, float)) and value >= 0
        _need(ok, f"{key} must be a positive number")
    params = resources.get("backend_parameters") or {}
    _need(isinstance(params, dict), "backend_parameters must be an object")
    _need(
        not any("gpu" in key.lower() for key in params),
        "GPU tasks aren't supported: Carolina Cloud VMs can't have GPUs",
    )
    tier = params.get("ccloud_tier")
    _need(tier is None or tier in TIERS, f"ccloud_tier must be one of {', '.join(TIERS)}")
    if resources.get("backend_parameters_strict"):
        unknown = ", ".join(sorted(set(params) - {"ccloud_tier"}))
        _need(not unknown, f"unknown backend_parameters: {unknown}")
    try:
        sizing.vm_size(resources, 0)
    except ValueError as e:
        raise BadRequest(str(e)) from e
    return task


def render(task: dict[str, Any], view: str) -> dict[str, Any]:
    if view == "MINIMAL":
        return {"id": task["id"], "state": task["state"]}
    out = {
        "id": task["id"],
        "state": task["state"],
        "creation_time": task["created"],
        **task["request"],
    }
    if view == "BASIC" and "inputs" in out:
        out["inputs"] = [{k: v for k, v in i.items() if k != "content"} for i in out["inputs"]]
    if task["log"]:
        hidden = () if view == "FULL" else ("system_logs",)
        entry = {k: v for k, v in task["log"].items() if not k.startswith("_") and k not in hidden}
        streams = () if view == "FULL" else ("stdout", "stderr")
        # exit_code is required, so a command that's still running reports 0. The task state
        # says whether it has finished.
        entry["logs"] = [
            {"exit_code": 0, **{k: v for k, v in e.items() if k not in streams}}
            for e in entry.get("logs", [])
        ]
        entry.setdefault("outputs", [])
        out["logs"] = [entry]
    return out


class RequireToken:
    def __init__(self, app: Any, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                await _error(401, "missing or wrong bearer token")(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"status_code": status, "msg": message}, status_code=status)


def make_app(runner: Runner, bucket: str, token: str) -> Starlette:
    store = runner.store

    def service_info(request: Request) -> Response:
        return JSONResponse(
            {
                "id": "ccloud-tes",
                "name": "ccloud-tes",
                "type": {"group": "org.ga4gh", "artifact": "tes", "version": "1.1.0"},
                "organization": {"name": "ccloud-tes", "url": "http://127.0.0.1"},
                "version": "0.1.0",
                "storage": [f"s3://{bucket}/"],
                "tesResources_backend_parameters": ["ccloud_tier"],
            }
        )

    async def create(request: Request) -> Response:
        try:
            body = json.loads(await request.body())
        except ValueError as e:
            raise BadRequest(f"invalid JSON: {e}") from e
        task = clean_request(body, bucket)
        task_id = secrets.token_hex(10)
        store.add_task(task_id, task)
        runner.submit(task_id)
        return JSONResponse({"id": task_id})

    def view_of(request: Request) -> str:
        view = request.query_params.get("view") or "MINIMAL"
        _need(view in VIEWS, f"view must be one of {', '.join(VIEWS)}")
        return view

    def list_tasks(request: Request) -> Response:
        query, view = request.query_params, view_of(request)
        try:
            size = int(query.get("page_size") or 256)
            before = int(query["page_token"]) if query.get("page_token") else None
        except ValueError as e:
            raise BadRequest("page_size and page_token must be numbers") from e
        size = min(max(size, 1), 2048)
        state = query.get("state")
        _need(state is None or state in STATES, f"unknown state: {state}")
        keys, values = query.getlist("tag_key"), query.getlist("tag_value")
        values += [""] * (len(keys) - len(values))
        tasks = store.list_tasks(
            tags=list(zip(keys, values)),
            state=state,
            name_prefix=query.get("name_prefix"),
            before=before,
            limit=size + 1,
        )
        out: dict[str, Any] = {"tasks": [render(t, view) for t in tasks[:size]]}
        if len(tasks) > size:
            out["next_page_token"] = str(tasks[size - 1]["seq"])
        return JSONResponse(out)

    def get(request: Request) -> Response:
        view = view_of(request)
        task = store.task(request.path_params["id"])
        return JSONResponse(render(task, view)) if task else _error(404, "no such task")

    def cancel(request: Request) -> Response:
        task = store.task(request.path_params["id"])
        if not task:
            return _error(404, "no such task")
        if task["state"] not in TERMINAL:
            runner.cancel(task["id"])
        return JSONResponse({})

    routes = [
        Route("/service-info", service_info),
        Route("/tasks", create, methods=["POST"]),
        Route("/tasks", list_tasks),
        Route("/tasks/{id}:cancel", cancel, methods=["POST"]),
        Route("/tasks/{id}", get),
    ]
    return Starlette(
        routes=[Mount(PREFIX, routes=routes)],
        middleware=[Middleware(RequireToken, token=token)],
        exception_handlers={BadRequest: lambda request, e: _error(400, str(e))},
    )
