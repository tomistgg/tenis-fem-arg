"""Authenticated, bounded calls used only by the external WTARG collector."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from urllib.parse import urlsplit

import requests

PRIVATE = "/wtarg/internal/v1"
HISTORY_PATH = "/wtarg/v1/match-history"
PUBLIC_READS = {
    "/wtarg/v1/manifest", "/data/rankings", "/data/wta-calendar", "/entry-lists",
    "/wtarg/v1/itf-calendar", "/wtarg/v1/itf-entries", HISTORY_PATH, "/wtarg/v1/bjkc-results",
    "/wtarg/v1/itf-draws", "/wtarg/v1/wta-draws", "/wtarg/v1/itf-schedule", "/wtarg/v1/wta-schedule",
}
PUBLIC_DRAW_READ = re.compile(
    r"/wtarg/v1/draw-results/(?:itf/w-itf-[a-z]{3}-\d{4}-\d{1,6}/(?:MDS|QS)"
    r"|wta/[1-9]\d{0,9}/\d{4}(?:/(?:MDS|QS|MDD))?)",
)
PUBLIC_SCORE_READ = re.compile(r"/wtarg/v1/(?:wtn-scores|ranking-strength)/20\d{2}")
MAX_RESPONSE = 1_900_000
LEASE_ERRORS = (
    "Collector lease expired or changed.",
    "The collector lease is no longer active.",
    "The collector lease changed while saving content.",
)
WRITE_RESERVATION_FIELDS = ("normalizedBatches", "sourceUploads", "publicUploads", "releaseMetadata")
# Actions logs can be public. Never echo an arbitrary response body.
WORKER_ERRORS = (
    *LEASE_ERRORS,
    "Canonical batch conflicted with the current rows or collector lease.",
    "Canonical batch failed its collector lease or maintenance check.",
    "Canonical batch conflicted with the collector journal.",
    "Canonical batch conflicted with saved rows.",
    "D1 rejected the canonical batch despite matching rows, journal, and lease in the follow-up check.",
    "Canonical recovery conflicted; provider collection must remain stopped.",
    "Collector access is not configured.",
    "The collector's daily write reserve is exhausted; saved data was kept.",
    "The collector cleanup write reserve is exhausted; collection remains stopped.",
    "The free storage reserve would be exceeded. Saved data was kept; review collection storage before retrying.",
    "The database size could not be verified; collection remains stopped.",
    "The saved collector source changed.",
    "ITF entry summaries must remain in the accepted checkpoint.",
    "Calendar positions must remain in the accepted checkpoint.",
    "The staged normalized plan differs from its applied journal.",
    "Ranking assets could not be verified against the release plan.",
    "Ranking assets are unavailable; the saved release was retained.",
    "Resource references must match the accepted base release.",
    "Authored configuration changed; approve its Git revision before publishing collector data.",
    "A reviewed identity correction requires approval of its exact Git revision.",
    "WTARG migration maintenance is active. Saved data remains available.",
)


def log_workflow_error(message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        message = "::error::" + message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(message, flush=True)


class CollectorError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, *, write_reservation: dict | None = None):
        super().__init__(message)
        self.status = status
        self.write_reservation = write_reservation


class LeaseLost(CollectorError):
    """A collector may no longer fetch providers or publish data."""


class CollectorTransportError(CollectorError):
    """A request did not return a usable response from Cloudflare."""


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
        self.itf_entries_managed = False
        self.wta_history_managed = False
        self.bjkc_source_enabled = False
        self.wta_draw_source_enabled = False
        self.wtn_scores_managed = False
        self.ranking_strength_enabled = False

    @classmethod
    def from_environment(cls):
        return cls(os.environ.get("WTARG_API_URL", ""), os.environ.get("WTARG_COLLECTOR_TOKEN", ""))

    def call(self, method: str, path: str, payload: dict | None = None, *, fenced: bool = True,
             public: bool = False, params: dict[str, str] | None = None):
        if not path.startswith("/") or "?" in path or "#" in path or ".." in path:
            raise ValueError("Invalid private collector route.")
        if public and (method != "GET" or not (
            path in PUBLIC_READS or PUBLIC_DRAW_READ.fullmatch(path) or PUBLIC_SCORE_READ.fullmatch(path)
        )):
            raise ValueError("The collector may only use its approved public read routes.")
        if params is not None:
            history = path == HISTORY_PATH and not params.keys() - {"updatedSince", "through", "after"}
            coverage = path == "/wtarg/v1/itf-schedule" and params == {"coverage": "1"}
            if not public or not (history or coverage):
                raise ValueError("Invalid public collector query parameters.")
        route = "/source/blobs/{checksum}" if path.startswith("/source/blobs/") else path
        operation = f"{method} {route}"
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
                                 **({"params": params} if params is not None else {}),
                                 **({"data": encoded} if method != "GET" else {})) as response:
                status = response.status_code
                if status in {401, 403}:
                    raise LeaseLost(f"Collector {operation} failed authorization (HTTP {status}).", status)
                chunks, size = [], 0
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    if size > MAX_RESPONSE:
                        raise CollectorError("Collector response exceeded its size limit.")
                    chunks.append(chunk)
                try:
                    result = json.loads(b"".join(chunks))
                except (UnicodeError, ValueError) as error:
                    raise CollectorError(
                        f"Collector {operation} returned invalid JSON (HTTP {status}).", status,
                    ) from error
                if not isinstance(result, dict):
                    raise CollectorError(f"Collector {operation} returned an invalid object (HTTP {status}).", status)
                if not 200 <= status < 300:
                    detail = result.get("error")
                    message = f"Collector {operation} failed (HTTP {status})."
                    if detail in WORKER_ERRORS:
                        message += f" {detail}"
                    if status == 409 and fenced and detail in LEASE_ERRORS:
                        raise LeaseLost(message, status)
                    reservation = result.get("writeReservation")
                    if path == "/preflight" and status in {429, 507} and isinstance(reservation, dict) and all(
                        type(reservation.get(key)) is int and reservation[key] >= 0 for key in WRITE_RESERVATION_FIELDS
                    ):
                        known_costs = {key: reservation[key] for key in WRITE_RESERVATION_FIELDS}
                        raise CollectorError(message, status, write_reservation=known_costs)
                    raise CollectorError(message, status)
                return result
        except requests.Timeout:
            raise CollectorTransportError(f"Collector {operation} timed out.") from None
        except requests.RequestException:
            # Never include HTTP headers or request bodies in diagnostics.
            raise CollectorTransportError(f"Collector {operation} could not reach Cloudflare.") from None

    def claim(self, *, website_only: bool = False, itf_only: bool = False):
        body = {key: True for key, enabled in (("websiteOnly", website_only), ("itfOnly", itf_only)) if enabled}
        result = self.call("POST", "/claim", body or None, fenced=False)
        if result.get("jobId"):
            if not isinstance(result.get("leaseToken"), str) or len(result["leaseToken"]) < 16:
                raise CollectorError("Collector service returned an invalid lease.")
            self.job_id, self.lease_token = result["jobId"], result["leaseToken"]
            self.itf_draw_source_enabled = result.get("itfDrawSourceEnabled") is True
            self.itf_entries_managed = result.get("itfEntriesManaged") is True
            self.wta_history_managed = result.get("wtaHistoryManaged") is True
            self.bjkc_source_enabled = result.get("bjkcSourceEnabled") is True
            self.wta_draw_source_enabled = result.get("wtaDrawSourceEnabled") is True
            self.wtn_scores_managed = result.get("wtnScoresManaged") is True
            self.ranking_strength_enabled = result.get("rankingStrengthEnabled") is True
        return result

    def heartbeat(self, state: str, progress: str):
        return self.call("POST", "/heartbeat", {"state": state, "progress": progress[:160]})

    def pace(self, provider: str, kind: str = "api", *, sleeper=time.sleep):
        self.paced_request("/pace", {"provider": provider, "kind": kind}, sleeper=sleeper)

    def paced_request(self, path: str, request: dict, *, sleeper=time.sleep) -> dict:
        for _ in range(120):
            try:
                result = self.call("POST", path, request)
            except CollectorTransportError:
                # The Worker may have granted the lost request. Ask for a new grant.
                sleeper(1)
                result = self.call("POST", path, request)
            if result.get("granted") is True:
                return result
            wait = result.get("waitMs")
            if type(wait) is not int or not 0 < wait <= 300000:
                raise CollectorError("Collector service returned an invalid pacing delay.")
            sleeper(wait / 1000)
        raise CollectorError("Provider pacing remained unavailable; collection stopped.")


def fetch_source_blob(client, checksum: str, *, sleeper=time.sleep) -> dict:
    path = "/source/blobs/" + checksum
    for delay in (1, 2):
        try:
            return client.call("GET", path)
        except CollectorTransportError:
            sleeper(delay)
    return client.call("GET", path)


class Heartbeat:
    def __init__(self, client: CollectorClient, interval: float = 45):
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
            raise LeaseLost(f"Collector heartbeat was lost. {self.error}", self.error.status) from self.error

    def update(self, progress: str, *, state: str | None = None):
        self.check()
        if state:
            self.state = state
        self.progress = progress

    def close(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=45)


def read_match_history(client: CollectorClient, since: str = "1970-01-01T00:00:00.000Z") -> dict:
    """Read one consistent update window, even if a Worker refreshes a draw during pagination."""
    events, through, after = [], "", ""
    for _ in range(512):
        page = client.call("GET", HISTORY_PATH, public=True,
                           params={"updatedSince": since, "through": through, "after": after})
        chunk, stamp, cursor = page.get("events"), page.get("through"), page.get("next")
        if (not isinstance(chunk, list) or not isinstance(stamp, str) or not stamp.endswith("Z")
                or through and stamp != through
                or cursor is not None and (not isinstance(cursor, str) or cursor <= after)
                or any(not isinstance(event, dict) or not isinstance(event.get("scope"), str)
                       or not isinstance(event.get("rows"), list) for event in chunk)):
            raise ValueError("The public match history backup is incomplete.")
        datetime.fromisoformat(stamp)
        events.extend(chunk)
        through = stamp
        if cursor is None:
            return {"through": through, "events": events}
        after = cursor
    raise ValueError("The public match history backup exceeded its page limit.")
