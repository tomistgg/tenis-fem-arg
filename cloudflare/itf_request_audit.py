"""Record native ITF requests locally, then upload bounded private D1 batches."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import requests
from selenium.webdriver.remote.command import Command

from cloudflare.collector_client import CollectorClient, CollectorError, log_workflow_error
from time_utils import utc_now

LOG_PATH = "WTARG_ITF_REQUEST_LOG_FILE"
ITF_DOMAINS = {"itftennis.com", "world.tennis"}
QUERY_FIELDS = {
    "circuitcode", "datefrom", "dateto", "days", "eventclassificationcode", "matchtypecode", "page", "playerid",
    "skip", "take", "tournamentid", "tournamentkey", "tourtype", "weeknumber",
}
OBSERVED_COMMANDS = {
    Command.GET, Command.REFRESH, Command.W3C_EXECUTE_SCRIPT,
    Command.W3C_EXECUTE_SCRIPT_ASYNC, Command.GET_PAGE_SOURCE, Command.CLICK_ELEMENT, Command.CLOSE,
}
CHALLENGE = re.compile(rb"noindex\s*,\s*nofollow", re.IGNORECASE)
RATE_LIMIT = re.compile(rb"too many requests|rate limit exceeded|you are being rate limited", re.IGNORECASE)
ACCESS_DENIED = re.compile(rb"access denied|request (?:was )?blocked", re.IGNORECASE)
WTA_SCHEDULE_ASSETS = re.compile(r"/pdf/(?:draws/\d{4}/\d{1,10}/OP|rankings/Doubles_Numeric)\.pdf")
HTML_SAMPLE_BYTES = 8192
logger = logging.getLogger(__name__)


def _stamp(seconds=None):
    instant = utc_now() if seconds is None else datetime.fromtimestamp(seconds, UTC)
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _request(url, method, transport, seconds=None):
    target = urlsplit(url)
    host = target.hostname or ""
    order_of_play = os.environ.get("WTARG_AUDIT_PURPOSE") == "order_of_play"
    wta_asset = order_of_play and host == "wtafiles.wtatennis.com" and WTA_SCHEDULE_ASSETS.fullmatch(target.path)
    if target.scheme not in {"http", "https"} or not wta_asset and (host not in ITF_DOMAINS and not any(
        host.endswith(f".{domain}") for domain in ITF_DOMAINS
    )):
        return None
    path = target.path[:512] or "/"
    lower = path.lower()
    if wta_asset:
        operation = "WTA order of play" if lower.endswith("/op.pdf") else "WTA doubles ranking"
    elif lower.startswith("/tennis/api/"):
        operation = path.rsplit("/", 1)[-1][:120]
    elif re.search(r"/players/[^/]+/\d+/[^/]+/(?:wt/s/overview|jt/s)/?$", lower):
        operation = "WTN profile"
    elif "/tournament-calendar/" in lower:
        operation = "Calendar page"
    else:
        operation = "Other"
    return {"timestamp": _stamp(seconds), "source": "github", "transport": transport, "method": method,
            "http_status": None, "outcome": "incomplete", **({"purpose": "order_of_play"} if order_of_play else {}),
            "host": target.hostname, "path": path, "operation": operation,
            "parameters": {key: value for key, value in parse_qsl(target.query) if key.lower() in QUERY_FIELDS
                           and re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", value)}}


def _response(record, status, mime="", body=b"", retry_after="", mitigation=""):
    body = body[:HTML_SAMPLE_BYTES]
    html = "text/html" in mime.lower() or body.lstrip().startswith(b"<")
    expects_data = record["path"].lower().startswith("/tennis/api/") or record["host"] == "wtafiles.wtatennis.com"
    reason = None
    if status == 429 or html and RATE_LIMIT.search(body):
        reason = "rate_limited"
    elif mitigation.lower() == "challenge" or html and b"/cdn-cgi/challenge-platform/" in body.lower():
        reason = "browser_challenge"
    elif html and ACCESS_DENIED.search(body):
        reason = "access_denied"
    elif status == 403:
        reason = "forbidden"
    if not 100 <= status <= 599:
        status, outcome = None, "network_errors"
    elif status in {403, 429}:
        outcome = f"http_{status}"
    elif 300 <= status < 400:
        outcome = "redirects"
    elif status >= 400:
        outcome = "other_http_errors"
    elif reason or expects_data and html or len(body) < 5000 and CHALLENGE.search(body):
        outcome = "html_blocks"
        reason = reason or "unexpected_html"
    else:
        outcome = "http_success"
    record.update(http_status=status, outcome=outcome)
    if reason:
        record["reason"] = reason
    if re.fullmatch(r"[0-9]{1,8}|[A-Za-z0-9,: ]{12,48} GMT", retry_after):
        record["retry_after"] = retry_after


def _write(record):
    try:
        path = Path(os.environ[LOG_PATH])
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab", buffering=0) as target:
            target.write((json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii"))
    except (OSError, KeyError):
        logger.warning("The private ITF request log could not be written.")


def install_itf_http_audit():
    """Record each HTTP adapter send so redirect hops keep their own status."""
    original = requests.adapters.HTTPAdapter.send
    if not os.environ.get(LOG_PATH) or getattr(original, "_wtarg_itf_audited", False):
        return

    def send(adapter, request, **kwargs):
        record = _request(request.url, request.method, "http")
        if record is None:
            return original(adapter, request, **kwargs)
        try:
            response = original(adapter, request, **kwargs)
            mime = response.headers.get("content-type", "")
            status = response.status_code
            record["http_status"] = status
            inspect_body = not kwargs.get("stream") and ("text/html" in mime.lower() or 200 <= status < 300 and
                                                        record["path"].lower().startswith("/tennis/api/"))
            _response(record, status, mime, response.content if inspect_body else b"",
                      response.headers.get("retry-after", ""), response.headers.get("cf-mitigated", ""))
            return response
        except (OSError, requests.RequestException) as error:
            record["outcome"] = "timeouts" if isinstance(error, requests.Timeout) else "network_errors"
            raise
        finally:
            _write(record)

    send._wtarg_itf_audited = True
    requests.adapters.HTTPAdapter.send = send


def enable_itf_browser_audit(options):
    if os.environ.get(LOG_PATH):
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})


class BrowserAudit:
    def __init__(self, driver):
        self.driver = driver
        self.pending = {}

    def _finish(self, request_id, error=None):
        item = self.pending.pop(request_id, None)
        if not item:
            return
        record = item["record"]
        response = item.get("response")
        if item.get("cached"):
            record.update(http_status=int(response["status"]) if response else None, outcome="cache_hits")
        elif response:
            body = b""
            mime = response.get("mimeType", "")
            if item.get("inspect_html"):
                try:
                    result = self.driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": request_id})
                    raw = result.get("body", "")
                    body = base64.b64decode(raw) if result.get("base64Encoded") else raw.encode()
                except Exception:
                    pass
            headers = {key.lower(): str(value) for key, value in response.get("headers", {}).items()}
            _response(record, int(response["status"]), mime, body, headers.get("retry-after", ""),
                      headers.get("cf-mitigated", ""))
        else:
            record.update(http_status=None, outcome=error or "incomplete")
        _write(record)

    def event(self, method, params):
        request_id = params.get("requestId")
        if method == "Network.requestWillBeSent":
            if request_id in self.pending:
                if params.get("redirectResponse"):
                    redirect = {"requestId": request_id, "response": params["redirectResponse"]}
                    self.event("Network.responseReceived", redirect)
                self._finish(request_id)
            request = params["request"]
            record = _request(request["url"], request["method"], "browser", params.get("wallTime"))
            if record:
                self.pending[request_id] = {"record": record, "resource": params.get("type")}
        elif request_id in self.pending:
            item = self.pending[request_id]
            if method == "Network.requestServedFromCache":
                item["cached"] = True
            elif method == "Network.responseReceived":
                response = params["response"]
                item["response"] = response
                item["cached"] = (
                    item.get("cached") or response.get("fromDiskCache") or response.get("fromPrefetchCache")
                    or response.get("serviceWorkerResponseSource") in {"cache-storage", "http-cache"}
                )
            elif method == "Network.loadingFinished":
                mime = (item.get("response") or {}).get("mimeType", "")
                api = item["record"]["path"].lower().startswith("/tennis/api/")
                inspect = api or item.get("resource") == "Document"
                item["inspect_html"] = (
                    inspect and "text/html" in mime and params.get("encodedDataLength", 0) <= HTML_SAMPLE_BYTES
                )
                self._finish(request_id)
            elif method == "Network.loadingFailed":
                error = params.get("errorText", "")
                self._finish(request_id, "timeouts" if "TIMED_OUT" in error else "network_errors")

    def drain(self):
        try:
            entries = self.driver.get_log("performance")
        except Exception:
            logger.warning("The private ITF browser request log could not be read.")
            return []
        for entry in entries:
            try:
                event = json.loads(entry["message"])["message"]
                if event["method"].startswith("Network."):
                    self.event(event["method"], event["params"])
            except (KeyError, TypeError, ValueError):
                logger.warning("A private ITF browser request event could not be recorded.")
        return entries

    def finish(self):
        self.drain()
        for request_id in list(self.pending):
            self._finish(request_id)


def audit_itf_browser(driver):
    if not os.environ.get(LOG_PATH):
        return driver
    audit = BrowserAudit(driver)
    original_execute, original_quit = driver.execute, driver.quit

    def execute(command, params=None):
        if command in {Command.GET, Command.REFRESH, Command.CLOSE}:
            audit.drain()
        try:
            return original_execute(command, params)
        finally:
            if command in OBSERVED_COMMANDS:
                audit.drain()

    def quit_driver():
        audit.finish()
        return original_quit()

    driver.execute = execute
    driver.quit = quit_driver
    return driver


def upload_itf_audit(path, client, run_id, attempt):
    total = 0
    with path.open(encoding="utf-8") as source:
        for batch in range(256):
            records = [json.loads(line) for line in islice(source, 128)]
            if not records:
                return total
            data = {"runId": run_id, "attempt": attempt, "batch": batch, "records": records}
            for retry in range(3):
                try:
                    result = client.call("POST", "/itf-request-audit", data, fenced=False)
                    break
                except CollectorError as error:
                    if retry == 2 or (error.status is not None and error.status < 500):
                        raise
                    time.sleep(2**retry)
            if result.get("count") != len(records):
                raise CollectorError("The ITF audit upload did not acknowledge the complete batch.")
            total += len(records)
        if source.readline():
            raise CollectorError("The ITF audit upload exceeded the per-run batch limit.")
    return total


def main():
    filename = os.environ.get(LOG_PATH)
    if not filename or not (path := Path(filename)).is_file():
        return 0
    try:
        count = upload_itf_audit(path, CollectorClient.from_environment(),
                                 os.environ["GITHUB_RUN_ID"], int(os.environ["GITHUB_RUN_ATTEMPT"]))
    except CollectorError as error:
        log_workflow_error(str(error))
        return 1
    except (OSError, KeyError, ValueError):
        log_workflow_error("The native ITF request audit could not be uploaded.")
        return 1
    print(f"Uploaded {count} native ITF request records to the private audit.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
