"""Recover only pending singles WTN checkpoints from the previous private runner artifact."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import stat
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests

from cloudflare.collector_client import log_workflow_error
from time_utils import utc_now

ROOT = Path(__file__).resolve().parents[1]
MAX_ARCHIVE = 10 * 1024 * 1024
MAX_JSON = 5 * 1024 * 1024
MAX_ARTIFACTS = 1000
FIELDS = {"name", "country", "wtn", "source", "profile_url", "retrieved_at", "source_key",
          "observed_on", "no_wtn_checked_at", "last_profile_url"}


class RecoveryError(ValueError):
    """A bounded or invalid recovery response must stop collection before provider work."""


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RecoveryError("Recovery JSON contains duplicate keys.")
        result[key] = value
    return result


def _json(body: bytes):
    def invalid_constant(value):
        raise RecoveryError("Recovery JSON contains a nonfinite number.")

    return json.loads(body.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=invalid_constant)


def pending_observations(payload: dict) -> dict:
    """Retain original dates and values; the runner validates provider-specific WTN semantics."""
    records = payload.get("pending_wtn_observations") if isinstance(payload, dict) else None
    if not isinstance(records, dict) or len(records) > 10000:
        raise RecoveryError("The recovery checkpoint has no bounded pending-observation map.")
    for player_id, record in records.items():
        if (not isinstance(player_id, str) or not re.fullmatch(r"800\d{1,20}", player_id)
                or not isinstance(record, dict) or not record or not record.keys() <= FIELDS):
            raise RecoveryError("The recovery checkpoint contains an invalid player observation.")
        for value in record.values():
            valid = value is None or isinstance(value, str) and len(value) <= 4096 or (
                type(value) in (int, float) and -1000000 < value < 1000000 and math.isfinite(value)
            )
            if not valid:
                raise RecoveryError("The recovery checkpoint contains an invalid observation field.")
    return records


def archive_observations(body: bytes) -> dict:
    if not body or len(body) > MAX_ARCHIVE:
        raise RecoveryError("The recovery archive exceeds its size limit.")
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        members = archive.infolist()
        if len(members) > 16:
            raise RecoveryError("The recovery archive has too many members.")

        def read_member(name: str, *, required: bool) -> dict | None:
            matches = [member for member in members if member.filename == name]
            if not matches and not required:
                return None
            if len(matches) != 1:
                raise RecoveryError("The recovery archive has a missing or duplicate checkpoint.")
            member = matches[0]
            if (member.is_dir() or member.flag_bits & 1 or member.file_size > MAX_JSON
                    or stat.S_ISLNK(member.external_attr >> 16)):
                raise RecoveryError("The recovery archive contains an unsafe checkpoint.")
            with archive.open(member) as source:
                raw = source.read(MAX_JSON + 1)
            if len(raw) > MAX_JSON:
                raise RecoveryError("The recovery checkpoint exceeds its size limit.")
            payload = _json(raw)
            if not isinstance(payload, dict):
                raise RecoveryError("The recovery checkpoint is not an object.")
            return payload

        pending = read_member("cloudflare-wtn-pending.json", required=False)
        if pending is not None:
            if pending.get("schemaVersion") != 1:
                raise RecoveryError("The durable WTN checkpoint has an incompatible schema.")
            # This file is updated after acknowledgements; even an empty map supersedes an older summary.
            return pending_observations(pending)
        summary = read_member("cloudflare-latest.json", required=True)
        return pending_observations(summary)


def _bytes(response, limit: int) -> bytes:
    parts, size = [], 0
    for part in response.iter_content(65536):
        size += len(part)
        if size > limit:
            raise RecoveryError("The recovery response exceeds its size limit.")
        parts.append(part)
    return b"".join(parts)


def _instant(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("Timezone missing")
        return parsed.astimezone(UTC)
    except (AttributeError, TypeError, ValueError) as error:
        raise RecoveryError("Artifact metadata contains an invalid timestamp.") from error


def _latest_artifact(session, repository: str, run_id: int, run_attempt: int,
                     branch: str, headers: dict, now: datetime):
    candidates, seen = [], set()
    url = f"https://api.github.com/repos/{repository}/actions/artifacts"
    for page in range(1, MAX_ARTIFACTS // 100 + 1):
        with session.get(url, params={"per_page": 100, "page": page}, headers=headers,
                         timeout=(10, 30), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise RecoveryError(f"GitHub artifact listing failed (HTTP {response.status_code}).")
            has_next = "next" in response.links
            payload = _json(_bytes(response, 2 * 1024 * 1024))
        count = payload.get("total_count") if isinstance(payload, dict) else None
        items = payload.get("artifacts") if isinstance(payload, dict) else None
        if (type(count) is not int or not 0 <= count <= MAX_ARTIFACTS or not isinstance(items, list)
                or len(items) > 100 or (has_next and not items) or (not has_next and count > page * 100)):
            raise RecoveryError("The GitHub artifact listing is incomplete or exceeds its recovery budget.")
        for artifact in items:
            if (not isinstance(artifact, dict) or type(artifact.get("id")) is not int or artifact["id"] <= 0
                    or artifact["id"] in seen):
                raise RecoveryError("The GitHub artifact listing contains invalid or repeated records.")
            seen.add(artifact["id"])
            name = artifact.get("name", "")
            match = re.fullmatch(r"wtarg-cloudflare-report-(\d+)(?:-(\d+))?", name) if isinstance(name, str) else None
            if not match or artifact.get("expired") is True:
                continue
            attempt = int(match[2] or "1")
            if attempt < 1:
                raise RecoveryError("A collector artifact has an invalid run attempt.")
            if int(match[1]) == run_id and attempt >= run_attempt:
                continue
            run = artifact.get("workflow_run")
            if not isinstance(run, dict) or run.get("id") != int(match[1]):
                raise RecoveryError("A collector artifact has inconsistent run metadata.")
            if (run.get("head_branch") != branch or not run.get("repository_id")
                    or run.get("head_repository_id") != run.get("repository_id")):
                continue
            if artifact.get("expired") is not False:
                raise RecoveryError("A collector artifact has no verified expiry state.")
            if _instant(artifact.get("expires_at")) <= now:
                continue
            created = _instant(artifact.get("created_at"))
            candidates.append((created, artifact["id"], artifact))
        if not has_next:
            # GitHub's total can exceed the visible artifacts. A count mismatch requires a real checkpoint.
            if not candidates and len(seen) != count:
                raise RecoveryError("The GitHub artifact listing ended without a verifiable recovery checkpoint.")
            return max(candidates, default=(None, None, None), key=lambda row: row[:2])[2]
    raise RecoveryError("The GitHub artifact listing did not complete within its recovery budget.")


def recover(repository: str, run_id: int, token: str, branch: str, *, run_attempt: int = 1,
            session=None, now=None) -> dict:
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or type(run_id) is not int
            or run_id <= 0 or type(run_attempt) is not int or run_attempt < 1
            or not token or not branch or len(branch) > 255
            or any(ord(character) < 32 for character in branch)):
        raise RecoveryError("GitHub recovery configuration is missing or invalid.")
    if session is None:
        with requests.Session() as configured:
            return recover(repository, run_id, token, branch, run_attempt=run_attempt, session=configured, now=now)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2026-03-10"}
    artifact = _latest_artifact(session, repository, run_id, run_attempt, branch, headers, now or utc_now())
    if artifact is None:
        return {"schemaVersion": 1, "pending_wtn_observations": {}}
    if type(artifact.get("size_in_bytes")) is not int or not 0 < artifact["size_in_bytes"] <= MAX_ARCHIVE:
        raise RecoveryError("The latest collector artifact exceeds its recovery size limit.")
    url = f"https://api.github.com/repos/{repository}/actions/artifacts/{artifact['id']}/zip"
    with session.get(url, headers=headers, timeout=(10, 30), stream=True, allow_redirects=False) as response:
        if response.status_code != 302:
            raise RecoveryError(f"GitHub did not issue an artifact download redirect (HTTP {response.status_code}).")
        location = response.headers.get("Location", "")
    for _ in range(3):
        target = urlsplit(location)
        if target.scheme != "https" or not target.hostname or target.username or target.password or target.fragment:
            raise RecoveryError("GitHub returned an unsafe artifact download location.")
        # Never forward the GitHub token to a signed storage download URL or its redirects.
        with session.get(location, headers={"Accept": "application/zip"}, timeout=(10, 30),
                         stream=True, allow_redirects=False) as response:
            if response.status_code == 302:
                location = response.headers.get("Location", "")
                continue
            if response.status_code != 200:
                raise RecoveryError(f"The collector artifact storage download failed (HTTP {response.status_code}).")
            body = _bytes(response, MAX_ARCHIVE)
        checksum = artifact.get("digest")
        if checksum is not None and checksum != "sha256:" + hashlib.sha256(body).hexdigest():
            raise RecoveryError("The latest collector artifact failed its checksum.")
        return {"schemaVersion": 1, "pending_wtn_observations": archive_observations(body)}
    raise RecoveryError("The collector artifact download redirected too many times.")


def main() -> int:
    try:
        payload = recover(os.environ.get("GITHUB_REPOSITORY", ""), int(os.environ.get("GITHUB_RUN_ID", "0")),
                          os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REF_NAME", ""),
                          run_attempt=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")))
        output = ROOT / ".run_state/cloudflare-recovery.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(payload, handle, ensure_ascii=False, allow_nan=False)
            os.replace(temporary, output)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        print(f"Recovered {len(payload['pending_wtn_observations'])} pending singles WTN observations.")
        return 0
    except RecoveryError as error:
        reason = str(error)
    except requests.RequestException as error:
        reason = f"GitHub artifact recovery request failed ({type(error).__name__})."
    except zipfile.BadZipFile:
        reason = "The downloaded checkpoint is not a valid ZIP archive."
    except (json.JSONDecodeError, UnicodeError):
        reason = "GitHub returned invalid artifact metadata or checkpoint JSON."
    except OSError:
        reason = "The recovery checkpoint could not be saved to the runner."
    except ValueError:
        reason = "GitHub recovery configuration or artifact metadata is invalid."
    log_workflow_error(f"WTN recovery failed. {reason} Provider collection was not started.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
