"""Bucket access: signed input links and per-task upload credentials for VMs."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import posixpath
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

UPLOAD_ACTIONS = [
    "HeadObject",
    "PutObject",
    "CreateMultipartUpload",
    "UploadPart",
    "ListParts",
    "CompleteMultipartUpload",
    "AbortMultipartUpload",
]


EXECUTOR_PATHS = ("stdin", "stdout", "stderr", "workdir")


class AccessError(Exception):
    pass


@dataclass(frozen=True)
class Bucket:
    name: str
    endpoint: str
    region: str
    access_key: str
    secret_key: str


def split_s3(url: str) -> tuple[str, str]:
    """Split s3://bucket/key, decoding the key."""
    if not url.startswith("s3://"):
        raise ValueError(f"not an s3:// URL: {url}")
    bucket, _, key = url[5:].partition("/")
    return bucket, unquote(key)


def join_s3(bucket: str, key: str) -> str:
    return f"s3://{bucket}/{quote(key)}"


def tidy(path: str) -> str:
    return "/" + posixpath.normpath(path).strip("/")


def guess_region(endpoint: str) -> str:
    host = urlsplit(endpoint).hostname or ""
    if host.endswith(".r2.cloudflarestorage.com"):
        return "auto"
    match = re.match(r"s3\.([a-z0-9-]+)\.", host)
    return match.group(1) if match else "us-east-1"


def s3_client(
    endpoint: str | None,
    region: str | None,
    access_key: str | None = None,
    secret_key: str | None = None,
    token: str | None = None,
) -> Any:
    """Any setting left as None comes from the usual AWS_* variables."""
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        aws_session_token=token,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"mode": "standard", "max_attempts": 5},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            max_pool_connections=32,
        ),
    )


def list_keys(s3: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
    return [obj for page in pages for obj in page.get("Contents", [])]


def r2_upload_credentials(
    bucket: Bucket, prefixes: list[str], objects: list[str], seconds: int
) -> dict[str, str]:
    """Derive R2 credentials that can only upload to the given prefixes and objects.

    https://developers.cloudflare.com/r2/examples/authenticate-r2-temp-credentials/
    """

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    host = urlsplit(bucket.endpoint).netloc
    issued = int(time.time())
    claims = {
        "bucket": bucket.name,
        "actions": UPLOAD_ACTIONS,
        "paths": {"prefixPaths": prefixes, "objectPaths": objects},
        "sub": host.split(".")[0],  # the Cloudflare account ID
        "iss": bucket.access_key,
        "aud": host,
        "iat": issued,
        "exp": issued + seconds,
    }
    parts = [{"alg": "HS256", "typ": "JWT"}, claims]
    body = ".".join(b64(json.dumps(p, separators=(",", ":")).encode()) for p in parts)
    signature = hmac.new(bucket.secret_key.encode(), body.encode(), hashlib.sha256).digest()
    jwt = f"{body}.{b64(signature)}"
    return {
        "AWS_ACCESS_KEY_ID": bucket.access_key,
        "AWS_SECRET_ACCESS_KEY": hashlib.sha256(jwt.encode()).hexdigest(),
        "AWS_SESSION_TOKEN": base64.b64encode(f"jwt/{jwt}".encode()).decode(),
    }


class Access:
    def __init__(self, bucket: Bucket, scoped: bool = True):
        self.bucket = bucket
        self.scoped = scoped
        self.s3 = s3_client(bucket.endpoint, bucket.region, bucket.access_key, bucket.secret_key)

    def check(self, wait: float = 90) -> None:
        """Confirm the bucket works and, if scoped, that R2 enforces per-task credentials."""
        advice = "To give VMs the bucket's own keys instead, pass --vm-credentials bucket."
        host = urlsplit(self.bucket.endpoint).hostname or ""
        if self.scoped and not host.endswith(".r2.cloudflarestorage.com"):
            raise AccessError(
                f"bucket {self.bucket.name!r} is at {host}, not on Cloudflare R2, so per-task"
                f" credentials aren't available. Use a burst bucket. {advice}"
            )
        deadline = time.monotonic() + wait  # new burst keys can be refused for up to a minute
        while True:
            try:
                self.s3.list_objects_v2(Bucket=self.bucket.name, MaxKeys=1)
                break
            except (ClientError, BotoCoreError) as e:
                if time.monotonic() >= deadline:
                    raise AccessError(f"can't list bucket {self.bucket.name!r}: {e}") from e
                time.sleep(5)
        if self.scoped:
            self._check_scope(advice)

    def _check_scope(self, advice: str) -> None:
        folder = f".ccloud-tes-check/{secrets.token_hex(8)}"
        inside, outside = f"{folder}/in", f"{folder}-out"
        creds = r2_upload_credentials(self.bucket, [f"{folder}/"], [], 300)
        temp = s3_client(self.bucket.endpoint, self.bucket.region, *creds.values())
        try:
            try:
                temp.put_object(Bucket=self.bucket.name, Key=inside, Body=b"")
            except (ClientError, BotoCoreError) as e:
                raise AccessError(f"R2 refused per-task credentials: {e}. {advice}") from e
            try:
                temp.put_object(Bucket=self.bucket.name, Key=outside, Body=b"")
            except (ClientError, BotoCoreError) as e:
                response = getattr(e, "response", {}).get("ResponseMetadata", {})
                if response.get("HTTPStatusCode") != 403:
                    raise AccessError(f"couldn't check per-task credentials: {e}") from e
            else:
                raise AccessError(f"R2 didn't restrict per-task credentials. {advice}")
        finally:
            for key in (inside, outside):
                self.s3.delete_object(Bucket=self.bucket.name, Key=key)

    def _expand(self, item: dict[str, Any]) -> list[dict[str, Any]]:
        """List the files behind one input, as {key, path, size} or {url, path, size}."""
        url, path = item["url"], item["path"]
        if not url.startswith("s3://"):
            try:
                head = httpx.head(url, follow_redirects=True, timeout=30)
                size = int(head.headers.get("Content-Length", 0)) if head.is_success else 0
            except (httpx.HTTPError, ValueError):
                size = 0
            return [{"url": url, "path": path, "size": size}]
        _, key = split_s3(url)
        try:
            if item.get("type") != "DIRECTORY":
                head = self.s3.head_object(Bucket=self.bucket.name, Key=key)
                return [{"key": key, "path": path, "size": head["ContentLength"]}]
            prefix = key.rstrip("/") + "/"
            files = []
            for obj in list_keys(self.s3, self.bucket.name, prefix):
                rel = obj["Key"][len(prefix) :]
                if not rel or rel.endswith("/"):
                    continue
                if ".." in PurePosixPath(rel).parts or rel.startswith("/"):
                    raise AccessError(f"unsafe file name in input folder {url}: {rel}")
                dest = f"{path.rstrip('/')}/{rel}"
                files.append({"key": obj["Key"], "path": dest, "size": obj["Size"]})
            return files
        except (ClientError, BotoCoreError) as e:
            raise AccessError(f"can't read input {url}: {e}") from e

    def input_bytes(self, request: dict[str, Any]) -> int:
        inputs = [i for i in request.get("inputs") or [] if i.get("url")]
        return sum(f["size"] for i in inputs for f in self._expand(i))

    def worker_task(
        self, task_id: str, request: dict[str, Any], seconds: int
    ) -> tuple[dict[str, Any], dict[str, str | None]]:
        """Build the task for the worker, and the S3 access it uploads with."""
        inputs: list[dict[str, Any]] = []
        volumes = [tidy(v) for v in request.get("volumes") or []]
        for item in request.get("inputs") or []:
            if not item.get("url"):
                inputs.append({"path": tidy(item["path"]), "content": item["content"]})
                continue
            if item.get("type") == "DIRECTORY":
                volumes.append(tidy(item["path"]))  # even an empty folder has to exist
            for f in self._expand(item):
                url = f.get("url") or self.s3.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": self.bucket.name, "Key": f["key"]},
                    ExpiresIn=seconds,
                )
                # a public URL's size comes from a HEAD request, which can be wrong
                size = f["size"] if "key" in f else None
                inputs.append({"url": url, "path": tidy(f["path"]), "size": size})

        outputs, prefixes, objects = [], [], []
        for item in request.get("outputs") or []:
            _, key = split_s3(item["url"])
            kind = item.get("type") or "FILE"
            if kind == "DIRECTORY":
                key = key.rstrip("/") + "/"
                prefixes.append(key)
            else:
                objects.append(key)
            outputs.append({"path": tidy(item["path"]), "key": key, "type": kind})

        task = {
            "id": task_id,
            "inputs": inputs,
            "outputs": outputs,
            "volumes": volumes,
            "executors": [
                {**e, **{k: tidy(e[k]) for k in EXECUTOR_PATHS if e.get(k)}}
                for e in request["executors"]
            ],
        }
        if self.scoped:
            creds = r2_upload_credentials(self.bucket, prefixes, objects, seconds)
            access_key, secret_key, token = creds.values()
        else:
            access_key, secret_key, token = self.bucket.access_key, self.bucket.secret_key, None
        return task, {
            "endpoint": self.bucket.endpoint,
            "region": self.bucket.region,
            "bucket": self.bucket.name,
            "access_key": access_key,
            "secret_key": secret_key,
            "token": token,
        }

    def lost(self, request: dict[str, Any], uploaded: list[dict[str, Any]]) -> list[str]:
        """Compare what the worker uploaded with the bucket. Returns paths that don't match."""
        found: dict[str, int] = {}
        try:
            for item in request.get("outputs") or []:
                _, key = split_s3(item["url"])
                if item.get("type") == "DIRECTORY":
                    objects = list_keys(self.s3, self.bucket.name, key.rstrip("/") + "/")
                    found.update({o["Key"]: o["Size"] for o in objects})
                elif any(u["key"] == key for u in uploaded):
                    try:
                        head = self.s3.head_object(Bucket=self.bucket.name, Key=key)
                        found[key] = head["ContentLength"]
                    except ClientError as e:
                        if e.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                            raise
        except (ClientError, BotoCoreError) as e:
            raise AccessError(f"can't check the task's outputs in the bucket: {e}") from e
        return [u["path"] for u in uploaded if found.get(u["key"]) != u["size"]]
