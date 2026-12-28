import json

import pytest
import requests

from cloudflare.collector_client import CollectorError
from cloudflare.itf_request_audit import (
    LOG_PATH,
    BrowserAudit,
    _request,
    _response,
    install_itf_http_audit,
    upload_itf_audit,
)


def _read(path):
    return [json.loads(row) for row in path.read_text(encoding="utf-8").splitlines()]


def test_native_http_audit_keeps_actual_attempts_and_strips_credentials(tmp_path, monkeypatch):
    path = tmp_path / "itf-requests.jsonl"
    monkeypatch.setenv(LOG_PATH, str(path))
    outcomes = iter([(302, "text/html"), (200, "text/html"), (429, "text/plain"), None, (200, "text/html")])

    def fake_send(*args, **kwargs):
        outcome = next(outcomes)
        if outcome is None:
            raise requests.Timeout("fixture timeout")
        response = requests.Response()
        response.status_code, mime = outcome
        response.headers.update({"Content-Type": mime, "Retry-After": "120", "Set-Cookie": "private"})
        response._content = b"<html>private body</html>"
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    install_itf_http_audit()
    adapter = requests.adapters.HTTPAdapter()
    url = "https://www.world.tennis/tennis/api/TournamentApi/GetDrawsheet?tournamentId=123&token=private"
    request = requests.Request("GET", url, headers={"Authorization": "private"}).prepare()
    for expected in [302, 200, 429]:
        assert adapter.send(request).status_code == expected
    with pytest.raises(requests.Timeout):
        adapter.send(request)
    adapter.send(requests.Request("GET", "https://example.test/itftennis.com").prepare())
    audit = _read(path)
    assert [row["outcome"] for row in audit] == ["redirects", "html_blocks", "http_429", "timeouts"]
    assert all(row["parameters"] == {"tournamentId": "123"} and row["source"] == "github" for row in audit)
    assert audit[2]["retry_after"] == "120"
    assert [row.get("reason") for row in audit] == [None, "unexpected_html", "rate_limited", None]
    assert "private" not in path.read_text(encoding="utf-8")


def test_order_of_play_audit_distinguishes_rate_limits_challenges_and_empty_data(monkeypatch):
    monkeypatch.setenv("WTARG_AUDIT_PURPOSE", "order_of_play")
    record = _request("https://wtafiles.wtatennis.com/pdf/draws/2026/1072/OP.pdf", "GET", "http")
    assert record["purpose"] == "order_of_play"
    _response(record, 200, "text/html", b"<html>Too many requests</html>")
    assert (record["outcome"], record["reason"]) == ("html_blocks", "rate_limited")
    record = _request("https://www.world.tennis/tennis/api/TournamentApi/GetOrderOfPlay", "GET", "browser")
    _response(record, 200, "application/json", b"[]")
    assert record["outcome"] == "http_success" and "reason" not in record
    _response(record, 403, "text/html", mitigation="challenge")
    assert (record["outcome"], record["reason"]) == ("http_403", "browser_challenge")


def test_browser_audit_records_redirect_wtn_challenge_and_separate_cache_hits(tmp_path, monkeypatch):
    path = tmp_path / "itf-requests.jsonl"
    monkeypatch.setenv(LOG_PATH, str(path))

    class Driver:
        def execute_cdp_cmd(self, method, params):
            assert method == "Network.getResponseBody" and params == {"requestId": "1"}
            return {"body": '<meta name="robots" content="noindex, nofollow">', "base64Encoded": False}

    audit = BrowserAudit(Driver())
    profile = "www.itftennis.com/en/players/test-player/80001234/arg/wt/s/overview/"

    def start(identifier, url, **extra):
        audit.event("Network.requestWillBeSent", {"requestId": identifier, "type": "Document", "wallTime": 1797171600,
                                                 "request": {"url": url, "method": "GET"}, **extra})

    start("1", "https://" + profile)
    start("1", "https://" + profile.replace("itftennis.com", "world.tennis"), redirectResponse={"status": 302})
    audit.event("Network.responseReceived", {"requestId": "1", "response": {"status": 200, "mimeType": "text/html"}})
    audit.event("Network.loadingFinished", {"requestId": "1", "encodedDataLength": 80})
    start("2", "https://www.world.tennis/assets/cached.css")
    audit.event("Network.requestServedFromCache", {"requestId": "2"})
    audit.event("Network.loadingFinished", {"requestId": "2"})
    assert [(row["host"], row["operation"], row["transport"], row["outcome"]) for row in _read(path)] == [
        ("www.itftennis.com", "WTN profile", "browser", "redirects"),
        ("www.world.tennis", "WTN profile", "browser", "html_blocks"),
        ("www.world.tennis", "Other", "browser", "cache_hits"),
    ]


def test_native_upload_retries_and_acknowledges_batches(tmp_path, monkeypatch):
    path = tmp_path / "itf-requests.jsonl"
    records = [{"http_status": 429}] * 129
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    monkeypatch.setattr("cloudflare.itf_request_audit.time.sleep", lambda _: None)
    calls = []

    class Client:
        def call(self, method, route, body, *, fenced):
            assert (method, route, fenced) == ("POST", "/itf-request-audit", False)
            calls.append(body)
            if len(calls) == 1:
                raise CollectorError("temporary storage failure", status=503)
            return {"count": len(body["records"])}

    assert upload_itf_audit(path, Client(), "123", 2) == len(records)
    assert calls == [
        {"runId": "123", "attempt": 2, "batch": 0, "records": records[:128]},
        {"runId": "123", "attempt": 2, "batch": 0, "records": records[:128]},
        {"runId": "123", "attempt": 2, "batch": 1, "records": records[128:]},
    ]
