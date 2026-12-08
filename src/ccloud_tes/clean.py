"""Delete a finished run's files from the bucket, keeping the workflow's outputs."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .access import list_keys, split_s3

OUTPUTS_FILE = "tes_outputs"  # both engines record an attempt's output URL in this file
MINIWDL_MARK = "miniwdl"  # our plugin adds this on a second line


class CleanError(Exception):
    pass


@dataclass
class Plan:
    engine: str
    delete: list[dict[str, Any]] = field(default_factory=list)  # objects, as S3 lists them
    keep: list[dict[str, Any]] = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(o["Size"] for o in self.delete)


def strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = [*value.keys(), *value.values()]
    return [s for v in value for s in strings(v)] if isinstance(value, list) else []


def plan_run(s3: Any, bucket: str, folder: Path, force: bool = False) -> Plan:
    folder = folder.resolve()
    if not folder.is_dir():
        raise CleanError(f"no such folder: {folder}")
    if not (folder / "inputs.json").is_file():  # for example, a folder that holds several runs
        raise CleanError(f"{folder} isn't a run folder: it has no inputs.json")
    above = folder.parent
    if (above / "workflow.log").is_file() and not (above / "outputs.json").is_file() and not force:
        raise CleanError(f"{folder} is part of {above}, which failed or is still going")
    prefixes, engines = set(), set()
    for path in sorted(folder.rglob(OUTPUTS_FILE)):
        if not path.is_file():
            continue
        url, _, mark = path.read_text().strip().partition("\n")
        engines.add("miniwdl" if mark.strip() == MINIWDL_MARK else "sprocket")
        found, prefix = split_s3(url)
        if found != bucket:
            raise CleanError(f"{path} points to bucket {found}, not {bucket}")
        prefix = prefix.strip("/")
        if "/" not in prefix:  # a task's folder is always below the configured outputs folder
            raise CleanError(f"{path} doesn't point to a task's own folder: {url}")
        prefixes.add(prefix + "/")
    if not prefixes:
        raise CleanError(f"no task output records in {folder}. Is it a run folder?")
    if len(engines) > 1:
        raise CleanError(f"{folder} holds both Sprocket and miniwdl runs. Clean one run at a time.")
    engine = engines.pop()
    outputs_json = folder / "outputs.json"
    if not outputs_json.is_file() and not force:
        raise CleanError(
            f"{folder} has no outputs.json, so the run failed or is still going."
            " Pass --force to clean it anyway."
        )
    outputs = strings(json.loads(outputs_json.read_text())) if outputs_json.is_file() else []

    keep: set[str] = set()
    if engine == "sprocket":
        keep = {split_s3(s)[1].rstrip("/") for s in outputs if s.startswith(f"s3://{bucket}/")}
    elif not force:
        for value in outputs:
            here = os.path.realpath(value).startswith(f"{folder}/")
            if value.startswith("/") and here and not os.path.exists(value):
                raise CleanError(
                    f"output {value} is missing locally. Pass --force to clean anyway."
                )

    plan = Plan(engine)
    for prefix in sorted(prefixes):
        for obj in list_keys(s3, bucket, prefix):
            parts = obj["Key"].split("/")
            kept = any("/".join(parts[:i]) in keep for i in range(1, len(parts) + 1))
            (plan.keep if kept else plan.delete).append(obj)
    return plan


def parse_age(text: str) -> timedelta:
    match = re.fullmatch(r"(\d+)([dh])", text)
    if not match:
        raise CleanError(f"--older-than takes days or hours, like 30d or 12h: {text!r}")
    count = int(match.group(1))
    return timedelta(days=count) if match.group(2) == "d" else timedelta(hours=count)


def plan_inputs(s3: Any, bucket: str, prefixes: list[str], age: timedelta) -> Plan:
    """Find uploaded inputs last written more than `age` ago."""
    cutoff = datetime.now(timezone.utc) - age
    plan = Plan("inputs")
    for prefix in prefixes:
        if not prefix.strip("/"):
            raise CleanError("refusing to clean the whole bucket")
        for obj in list_keys(s3, bucket, prefix.strip("/") + "/"):
            (plan.delete if obj["LastModified"] < cutoff else plan.keep).append(obj)
    return plan


def delete(s3: Any, bucket: str, plan: Plan) -> None:
    keys = [{"Key": o["Key"]} for o in plan.delete]
    errors = []
    for i in range(0, len(keys), 1000):
        batch = {"Objects": keys[i : i + 1000], "Quiet": True}
        errors += s3.delete_objects(Bucket=bucket, Delete=batch).get("Errors", [])
    if errors:
        first = f"{errors[0]['Key']}: {errors[0].get('Message')}"
        raise CleanError(f"{len(errors)} files weren't deleted. The first: {first}")
