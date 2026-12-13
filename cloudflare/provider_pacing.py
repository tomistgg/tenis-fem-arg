"""Opt-in durable pacing shared by every subprocess in one external collector run."""

from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

from cloudflare.collector_client import CollectorClient
from cloudflare.itf_request_audit import install_itf_http_audit

_client = None


def collector_client() -> CollectorClient:
    global _client
    if _client is None:
        _client = CollectorClient.from_environment()
        _client.job_id = os.environ.get("WTARG_COLLECTOR_JOB_ID")
        _client.lease_token = os.environ.get("WTARG_COLLECTOR_LEASE_TOKEN")
    return _client


def wait_for_provider(provider: str, kind: str = "api") -> None:
    if os.environ.get("WTARG_CLOUDFLARE_PACING") == "1":
        collector_client().pace(provider, kind)


def report_provider_backoff(provider: str, milliseconds: int = 60000) -> None:
    if os.environ.get("WTARG_CLOUDFLARE_PACING") == "1":
        collector_client().call("POST", "/pace", {"provider": provider, "kind": "api",
                                                   "backoffMs": min(300000, max(1000, milliseconds))})


def provider_for_url(url: str) -> str | None:
    host = urlsplit(str(url)).hostname or ""
    if host in {"itftennis.com", "www.itftennis.com", "world.tennis", "www.world.tennis"}:
        return "itf"
    if host in {"api.wtatennis.com", "www.wtatennis.com", "wtatennis.com"}:
        return "wta"
    return None


def install_request_pacing() -> None:
    """Cover actual HTTP sends, including redirect/retry attempts across subprocesses."""
    install_itf_http_audit()
    if os.environ.get("WTARG_CLOUDFLARE_PACING") != "1":
        return
    import requests

    original = requests.sessions.Session.send
    if getattr(original, "_wtarg_paced", False):
        return

    def send(session, request, *args, **kwargs):
        provider = provider_for_url(request.url)
        if provider:
            path = urlsplit(str(request.url)).path
            wait_for_provider(provider, "profile" if provider == "itf" and "/players/" in path else "api")
        response = original(session, request, *args, **kwargs)
        if (provider and response.status_code in {403, 429}) or (
            provider == "itf" and not kwargs.get("stream") and len(response.content) < 5000
            and re.search(r"noindex\s*,\s*nofollow", response.text, re.IGNORECASE)
        ):
            report_provider_backoff(provider)
        return response

    send._wtarg_paced = True
    requests.sessions.Session.send = send
