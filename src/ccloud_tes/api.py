"""Carolina Cloud REST client."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

BASE_URL = "https://console.carolinacloud.io/api/"
SECRET_WORDS = ("password", "secret", "access_key", "api_key", "private_key", "token")

Recorder = Callable[[str, Any], None]


def redact(value: Any) -> Any:
    """Drop passwords and keys from an API response, at any depth."""
    if isinstance(value, dict):
        return {
            k: redact(v) for k, v in value.items() if not any(w in k.lower() for w in SECRET_WORDS)
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


class ApiError(Exception):
    """The API refused a request, and repeating it won't help."""

    def __init__(self, message: str, status: int | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class Busy(ApiError):
    """No room or rate limited. Nothing was created; try again after `retry_after` seconds."""

    retry_after: float = 30.0


class Unreachable(ApiError):
    """No answer, or a server error. A create request may or may not have taken effect."""


class CarolinaCloud:
    def __init__(
        self,
        api_key: str,
        base_url: str = BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ):
        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=60,
            transport=transport,
        )

    def _request(
        self, method: str, path: str, record: Recorder | None = None, **kwargs: Any
    ) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            if record:
                record("api_error", {"request": f"{method} {path}", "error": repr(e)})
            raise Unreachable(f"Carolina Cloud API unreachable: {e!r}") from e
        try:
            body = response.json() if response.content else None
        except ValueError:
            body = response.text[:2000]
        if response.is_success:
            return body
        status = response.status_code
        if record and not (status == 404 and method in ("GET", "DELETE")):
            record(
                "api_error", {"request": f"{method} {path}", "status": status, "body": redact(body)}
            )
        raise _classify(status, body, response.headers.get("Retry-After"))

    def create_vm(self, spec: dict[str, Any], record: Recorder | None = None) -> dict[str, Any]:
        return self._request("POST", "instance/", record, json=spec)

    def get_vm(self, name: str, record: Recorder | None = None) -> dict[str, Any] | None:
        """Return the instance record, or None if there's no such instance."""
        try:
            vm = self._request("GET", f"instance/{name}/", record)
        except ApiError as e:
            if e.status == 404:
                return None
            raise
        return None if vm.get("state") == "deleted" else vm

    def delete_vm(self, name: str, record: Recorder | None = None) -> None:
        try:
            self._request("DELETE", f"instance/{name}/", record)
        except ApiError as e:
            if e.status != 404:
                raise

    def whoami(self) -> dict[str, Any]:
        return self._request("GET", "whoami/")

    def pricing(self) -> Any:
        return self._request("GET", "pricing/")

    def bucket(self, name: str) -> dict[str, str]:
        """Return the bucket's `endpoint`, `access_key` and `secret_key`."""
        listing = self._request("GET", "buckets/")["buckets"]
        found = next((b for b in listing if b.get("bucket_name") == name), None)
        if not found:
            raise ApiError(f"no bucket named {name!r} in your Carolina Cloud account")
        keys = self._request("GET", f"buckets/{found['id']}/keys/")
        return {
            "endpoint": keys["endpoint_url"],
            "access_key": keys["access_key"],
            "secret_key": keys["secret_key"],
        }


def _classify(status: int, body: Any, retry_after: str | None) -> ApiError:
    message = ""
    if isinstance(body, dict):
        message = str(body.get("message") or body.get("detail") or body)
    message = f"Carolina Cloud API returned {status}: {message or body}"
    if status == 429:
        error = Busy(message, status, body)
        try:
            error.retry_after = max(1.0, float(retry_after or 30))
        except ValueError:
            pass
        return error
    if status == 422 and isinstance(body, dict) and body.get("bottleneck"):
        limit, requested = body.get("limit"), body.get("requested")
        if isinstance(limit, dict) and isinstance(requested, dict):
            if any(requested.get(k, 0) > v for k, v in limit.items() if v is not None):
                return ApiError(message, status, body)  # larger than the whole account limit
        return Busy(message, status, body)
    if status >= 500:
        return Unreachable(message, status, body)
    return ApiError(message, status, body)
