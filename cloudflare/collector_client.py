"""Authenticated, bounded calls used only by the external WTARG collector."""

from __future__ import annotations

import json
import os
import threading
import time
from urllib.parse import urlsplit

import requests

PRIVATE = "/wtarg/internal/v1"
MAX_RESPONSE = 1_900_000


class CollectorError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class LeaseLost(CollectorError):
    """A collector may no longer fetch providers or publish data."""


class CollectorClient:
    def __init__(self, origin: str, token: str, *, requester=None):
        parsed = urlsplit(origin)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (parsed.scheme != "https" and not (parsed.scheme == "http" and local)) or (
            not parsed.netloc or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
            or parsed.username or parsed.password or any(char.isspace() for char in origin)
        ):
            raise ValueError("WTARG_API_URL must be an HTTPS origin, or HTTP loopback for local tests.")
        if not isinstance(token, str) or len(token) < 32 or "\r" in token or "\n" in token:
            raise ValueError("The collector secret is missing or invalid.")
        self.origin, self._token = origin.rstrip("/"), token
        self._requester = requester or requests.request
        self.job_id = self.lease_token = None
        self.itf_draw_source_enabled = False

    @classmethod
    def from_environment(cls):
        return cls(os.environ.get("WTARG_API_URL", ""), os.environ.get("WTARG_COLLECTOR_TOKEN", ""))

    def call(self, method: str, path: str, payload: dict | None = None, *, fenced: bool = True,
             public: bool = False):
        if not path.startswith("/") or "?" in path or "#" in path or ".." in path:
            raise ValueError("Invalid private collector route.")
        if public and (method != "GET" or path != "/wtarg/v1/manifest"):
            raise ValueError("Only the public read manifest can be inspected by the collector.")
        body = dict(payload or {})
        if fenced and method != "GET":
            if not self.job_id or not self.lease_token:
                raise LeaseLost("No collector lease is held.")
            body = {**body, "jobId": self.job_id, "leaseToken": self.lease_token}
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if method != "GET" and len(encoded) > 1_850_000:
            raise CollectorError("Collector request exceeded the bounded upload limit.")
        try:
            with self._requester(method, self.origin + ("" if public else PRIVATE) + path,
                                 timeout=(10, 30), stream=True, allow_redirects=False,
                                 headers={**({"Authorization": "Bearer " + self._token} if not public else {}),
                                          "Accept": "application/json", "Content-Type": "application/json"},
                                 **({"data": encoded} if method != "GET" else {})) as response:
                chunks, size = [], 0
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    if size > MAX_RESPONSE:
                        raise CollectorError("Collector response exceeded its size limit.")
                    chunks.append(chunk)
                try:
                    result = json.loads(b"".join(chunks))
                except (UnicodeError, ValueError) as error:
                    raise CollectorError("Collector service returned an invalid response.",
                                         response.status_code) from error
                if not isinstance(result, dict):
                    raise CollectorError("Collector service returned an invalid response.", response.status_code)
                if response.status_code in {401, 403} or response.status_code == 409 and fenced:
                    raise LeaseLost("Collector authorization or lease was rejected.", response.status_code)
                if not response.ok:
                    raise CollectorError(f"Collector service rejected {path} (HTTP {response.status_code}).",
                                         response.status_code)
                return result
        except requests.RequestException:
            # Never include HTTP headers or request bodies in diagnostics.
            raise CollectorError("Collector service could not be reached.") from None

    def claim(self, *, website_only: bool = False, itf_only: bool = False):
        body = {key: True for key, enabled in (("websiteOnly", website_only), ("itfOnly", itf_only)) if enabled}
        result = self.call("POST", "/claim", body or None, fenced=False)
        if result.get("jobId"):
            if not isinstance(result.get("leaseToken"), str) or len(result["leaseToken"]) < 16:
                raise CollectorError("Collector service returned an invalid lease.")
            self.job_id, self.lease_token = result["jobId"], result["leaseToken"]
            self.itf_draw_source_enabled = result.get("itfDrawSourceEnabled") is True
        return result

    def heartbeat(self, state: str, progress: str):
        return self.call("POST", "/heartbeat", {"state": state, "progress": progress[:160]})

    def pace(self, provider: str, kind: str = "api", *, sleeper=time.sleep):
        for _ in range(120):
            result = self.call("POST", "/pace", {"provider": provider, "kind": kind})
            if result.get("granted") is True:
                return
            wait = result.get("waitMs")
            if type(wait) is not int or not 0 < wait <= 300000:
                raise CollectorError("Collector service returned an invalid pacing delay.")
            sleeper(wait / 1000)
        raise CollectorError("Provider pacing remained unavailable; collection stopped.")


class Heartbeat:
    def __init__(self, client: CollectorClient, interval: float = 30):
        self.client, self.interval = client, interval
        self.state, self.progress = "collecting", "Restoring saved collection state"
        self._stop = threading.Event()
        self.lost = threading.Event()
        self.error = None
        self._thread = threading.Thread(target=self._run, daemon=True, name="wtarg-collector-heartbeat")

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                self.client.heartbeat(self.state, self.progress)
            except CollectorError as error:
                self.error = error
                self.lost.set()
                return

    def start(self):
        self.client.heartbeat(self.state, self.progress)
        self._thread.start()
        return self

    def check(self):
        if self.lost.is_set():
            raise LeaseLost("Collector heartbeat was lost; the run cannot continue.") from self.error

    def update(self, progress: str, *, state: str | None = None):
        self.check()
        if state:
            self.state = state
        self.progress = progress

    def close(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=45)
