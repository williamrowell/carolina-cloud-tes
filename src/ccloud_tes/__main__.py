"""The ccloud-tes command."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from . import clean
from .access import Access, AccessError, Bucket, guess_region
from .api import BASE_URL, ApiError, CarolinaCloud, redact
from .store import Store, now


def default_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "ccloud-tes"


def size_text(count: float) -> str:
    for unit in ("B", "kB", "MB", "GB"):
        if count < 1000:
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1000
    return f"{count:.2f} TB"


def get_token(state_dir: Path) -> str:
    path = state_dir / "token"
    if not path.exists():
        with open(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(32))
    return path.read_text().strip()


def get_cloud(args: argparse.Namespace) -> CarolinaCloud:
    key = os.environ.get("CCLOUD_API_KEY")
    if not key:
        sys.exit("Set CCLOUD_API_KEY to your Carolina Cloud API key.")
    return CarolinaCloud(key, args.api_url)


def get_bucket(args: argparse.Namespace, cloud: CarolinaCloud) -> Bucket:
    found = cloud.bucket(args.bucket)
    endpoint = found["endpoint"]
    if "://" not in endpoint:
        endpoint = f"https://{endpoint}"
    region = args.region or guess_region(endpoint)
    return Bucket(args.bucket, endpoint, region, found["access_key"], found["secret_key"])


def serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .runner import Runner, Settings
    from .server import PREFIX, make_app
    from .sizing import Budget

    if not 0 < args.max_hours <= 168:
        sys.exit("--max-hours must be at most 168: signed links last 7 days at most.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    lock = open(args.state_dir / "lock", "w")  # noqa: SIM115 (held until exit)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"Another ccloud-tes server is using {args.state_dir}.")

    store = Store(args.state_dir / "tasks.db")
    old = store.upgrade()
    if old:
        sys.exit(
            "An earlier version of ccloud-tes started these tasks, and this version can't follow"
            f" them: {', '.join(old)}.\nTheir VMs may still be running and billing. Start the"
            " earlier version again and let the tasks finish, or cancel them. Then start this one."
        )

    cloud = get_cloud(args)
    bucket = get_bucket(args, cloud)
    access = Access(bucket, scoped=args.vm_credentials == "scoped")
    access.check()
    account = cloud.whoami()
    store.record(None, "account", redact(account))
    caps = (account.get("limits") or {}).get("account_caps") or {}
    budget = Budget(caps.get("cpus"), caps.get("ram"), caps.get("disk"))
    settings = Settings(args.state_dir, args.tier, args.max_hours, poll=args.poll)
    runner = Runner(store, cloud, access, budget, settings)
    app = make_app(runner, bucket.name, get_token(args.state_dir))

    runner.start()
    print(f"TES service:     http://127.0.0.1:{args.port}{PREFIX}/")
    print(f"Bucket endpoint: {bucket.endpoint}")
    print(f"Bucket region:   {bucket.region}")
    print("Token:           run `ccloud-tes token`", flush=True)
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, log_level="warning")
    finally:
        left = runner.stop()
        if left:
            print(
                f"{left} VM(s) are still running and billing. Start the server again to"
                " reconnect to their tasks and destroy them.",
                file=sys.stderr,
            )


SPROCKET_CONFIG = """\
[run.backends.default]
type = "tes"
service = {service}
insecure = true
interval = 10
retries = 5
resource_usage_metadata = true
inputs = {inputs}
outputs = {outputs}

[run.backends.default.auth]
type = "bearer"
token = {token}

[run.storage.s3]
endpoint = {endpoint}
region = {region}

[run.storage.s3.auth]
access_key_id = {access_key}
secret_access_key = {secret_key}
"""


def sprocket_config(args: argparse.Namespace) -> None:
    from .server import PREFIX

    if sys.stdout.isatty():
        sys.exit(
            "The config contains your server token and bucket keys, so it isn't shown here."
            " Pass it straight to Sprocket:\n"
            f"  sprocket run -c <(ccloud-tes sprocket-config --bucket {args.bucket}) workflow.wdl"
        )
    try:
        bucket = get_bucket(args, get_cloud(args))
    except (ApiError, SystemExit) as e:
        # Sprocket accepts an empty config and would run the workflow on its default backend.
        # This isn't valid TOML, so it stops instead.
        print(f"ccloud-tes failed: {e}")
        raise
    values = {
        "service": f"http://127.0.0.1:{args.port}{PREFIX}/",
        "inputs": f"s3://{bucket.name}/sprocket/inputs/",
        "outputs": f"s3://{bucket.name}/sprocket/outputs/",
        "token": get_token(args.state_dir),
        "endpoint": bucket.endpoint,
        "region": bucket.region,
        "access_key": bucket.access_key,
        "secret_key": bucket.secret_key,
    }
    # a JSON string is also a valid TOML string
    print(SPROCKET_CONFIG.format(**{k: json.dumps(v) for k, v in values.items()}), end="")


def vm_cost(records: list[dict[str, Any]]) -> dict[str, float]:
    """How long a task's VM has existed, and roughly what that cost."""
    times = {r["kind"]: r["time"] for r in records}
    if "vm_created" not in times:
        return {}
    start, end = (
        datetime.fromisoformat(t.replace("Z", "+00:00"))
        for t in (times["vm_created"], times.get("vm_gone") or now())
    )
    out = {"vm_lifetime_seconds": round((end - start).total_seconds())}
    prices = [r["data"].get("hourly_cost_usd") for r in records if r["kind"].startswith("vm")]
    price = next((p for p in reversed(prices) if p is not None), None)
    if price is not None:
        cost = float(price) * out["vm_lifetime_seconds"] / 3600
        out["vm_estimated_cost_usd"] = round(cost, 6)
    return out


def show(args: argparse.Namespace) -> None:
    store = Store(args.state_dir / "tasks.db")
    task = store.task(args.task)
    if not task:
        sys.exit(f"No task {args.task}.")
    task["log"] = {k: v for k, v in task["log"].items() if not k.startswith("_")}
    records = store.metadata(args.task)
    cost = vm_cost(records)
    if args.json:
        created = next((r["time"] for r in records if r["kind"] == "vm_created"), task["created"])
        out = {
            "task": task,
            "vm": store.vm(args.task),
            "cost": cost,
            "metadata": records,
            "pricing": store.pricing_at(created),
        }
        print(json.dumps(out, indent=2))
        return
    print(f"{task['id']}  {task['state']}  {task['request'].get('name', '')}")
    for key, value in sorted({**task["log"].get("metadata", {}), **cost}.items()):
        if key.startswith("_"):
            continue
        # plain decimals: small floats print as 1e-05
        print(f"  {key}: {f'{value:.6f}' if key == 'vm_estimated_cost_usd' else value}")
    for executor in task["log"].get("logs", []):
        print(f"  exit code: {executor.get('exit_code')}")
    for line in task["log"].get("system_logs", []):
        print(f"  {line}")


def run_clean(args: argparse.Namespace) -> None:
    if bool(args.run) == bool(args.inputs):
        sys.exit("Give a run folder, or --inputs with --older-than.")
    database = args.state_dir / "tasks.db"
    if not args.bucket:
        if args.run:
            args.bucket = bucket_of_run(args.run)
        else:
            sys.exit("--inputs needs --bucket.")
    age = None
    if args.inputs:
        if not args.older_than:
            sys.exit("--inputs needs --older-than, for example --older-than 30d.")
        age = clean.parse_age(args.older_than)
        if database.exists() and Store(database).unfinished():
            sys.exit("Tasks are still queued or running, and may need these inputs. Try later.")
    access = Access(get_bucket(args, get_cloud(args)))
    s3, bucket = access.s3, access.bucket.name
    if age is not None:
        plan = clean.plan_inputs(s3, bucket, args.inputs_prefix, age)
    else:
        plan = clean.plan_run(s3, bucket, args.run, args.force)
    for obj in plan.delete:
        print(
            f"{'deleting' if args.delete else 'would delete'}  {size_text(obj['Size']):>9}"
            f"  s3://{bucket}/{obj['Key']}"
        )
    for obj in plan.keep if args.run else []:
        print(f"keeping  {size_text(obj['Size']):>9}  s3://{bucket}/{obj['Key']}")
    total = f"{len(plan.delete)} files, {size_text(plan.size)}"
    if args.delete:
        clean.delete(s3, bucket, plan)
        print(f"Deleted {total}.")
    else:
        print(f"Would delete {total}. Run again with --delete to delete them.")


def bucket_of_run(folder: Path) -> str:
    record = next((p for p in folder.resolve().rglob(clean.OUTPUTS_FILE) if p.is_file()), None)
    if not record:
        raise clean.CleanError(f"no task output records in {folder}. Is it a run folder?")
    return clean.split_s3(record.read_text().split("\n")[0])[0]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ccloud-tes", description=__doc__)
    common: Any = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state-dir", type=Path, default=default_state_dir())
    common.add_argument("--api-url", default=BASE_URL, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    p = commands.add_parser("serve", parents=[common], help="run the TES server")
    p.add_argument("--bucket", required=True, help="Carolina Cloud burst bucket for task files")
    p.add_argument("--region", help="the bucket's region (default: taken from its address)")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument(
        "--tier",
        default="general-purpose",
        help="CPU tier: general-purpose (default) or high-performance",
        choices=["general-purpose", "high-performance"],
    )
    p.add_argument("--max-hours", type=float, default=24, help="longest a VM may live (default 24)")
    p.add_argument(
        "--vm-credentials",
        choices=["scoped", "bucket"],
        default="scoped",
        help="scoped: each VM can only upload its own task's outputs (default)."
        " bucket: VMs get the bucket's own keys.",
    )
    p.add_argument("--poll", type=float, default=10, help=argparse.SUPPRESS)
    p.set_defaults(run_command=serve)

    p = commands.add_parser("token", parents=[common], help="print the server's bearer token")
    p.set_defaults(run_command=lambda args: print(get_token(args.state_dir)))

    p = commands.add_parser(
        "sprocket-config", parents=[common], help="write a Sprocket config, including its secrets"
    )
    p.add_argument("--bucket", required=True, help="the bucket the server uses")
    p.add_argument("--region", help="the bucket's region (default: taken from its address)")
    p.add_argument("--port", type=int, default=8787, help="the server's port (default 8787)")
    p.set_defaults(run_command=sprocket_config)

    p = commands.add_parser("show", parents=[common], help="show a task and its VM's details")
    p.add_argument("task")
    p.add_argument("--json", action="store_true", help="print everything recorded about it")
    p.set_defaults(run_command=show)

    p = commands.add_parser("clean", parents=[common], help="delete a run's files from the bucket")
    p.add_argument("run", type=Path, nargs="?", help="a finished Sprocket or miniwdl run folder")
    p.add_argument("--delete", action="store_true", help="delete, instead of listing")
    p.add_argument("--force", action="store_true", help="clean a failed or unfinished run")
    p.add_argument("--inputs", action="store_true", help="clean uploaded inputs instead of a run")
    p.add_argument("--older-than", metavar="AGE", help="with --inputs: only files older than this")
    p.add_argument(
        "--inputs-prefix",
        action="append",
        metavar="FOLDER",
        help="with --inputs: bucket folder that holds uploaded inputs"
        " (default: sprocket/inputs and miniwdl/inputs)",
    )
    p.add_argument("--bucket", help="default: the bucket the run used")
    p.add_argument("--region", help=argparse.SUPPRESS)
    p.set_defaults(run_command=run_clean)

    args = parser.parse_args(argv)
    if getattr(args, "inputs_prefix", 0) is None:
        args.inputs_prefix = ["sprocket/inputs", "miniwdl/inputs"]
    args.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        args.run_command(args)
    except (ApiError, AccessError, clean.CleanError) as e:
        sys.exit(f"ccloud-tes: {e}")


if __name__ == "__main__":
    main()
