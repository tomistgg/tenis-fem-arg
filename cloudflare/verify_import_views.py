"""Compare legacy site output from frozen and restored local import sources."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_VIEWS = (
    "app.html", "assets/js/generated-data.js", "data/history_data_bundle.js",
    "data/player_aliases_wta_itf_bundle.js", "data/wta_rankings_latest_bundle.js",
)


def _instant(now: str) -> datetime:
    value = datetime.fromisoformat(now.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("View verification requires a timezone-aware timestamp.")
    return value.astimezone(UTC)


def _local_output(path: Path) -> Path:
    resolved = path.resolve()
    local = (ROOT / "cloudflare" / ".local").resolve()
    if resolved == local or not resolved.is_relative_to(local):
        raise ValueError("Render output must be a child of cloudflare/.local.")
    return resolved


def _files(directory: Path) -> dict[str, dict]:
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Generated view output must not contain symlinks.")
        if path.is_file():
            with path.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            files[path.relative_to(directory).as_posix()] = {"bytes": path.stat().st_size, "sha256": digest}
    if missing := set(REQUIRED_VIEWS) - files.keys():
        raise ValueError(f"Render omitted required views: {sorted(missing)}")
    return files


def _run_render(data_dir: Path, site_dir: Path, now: str) -> dict:
    environment = dict(os.environ)
    environment.update(
        WTARG_DATA_DIR=str(data_dir), WTARG_SITE_ROOT=str(site_dir),
        WTARG_RUN_STATUS_PATH=str(site_dir.parent / f"{site_dir.name}.status.json"),
        PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0", PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
    )
    logs = {name: site_dir.parent / f"{site_dir.name}.{name}.log" for name in ("stdout", "stderr")}
    command = [sys.executable, "-B", "-m", "cloudflare.verify_import_views", "--render-only",
               "--data-dir", str(data_dir), "--site-root", str(site_dir), "--now", now]
    with logs["stdout"].open("x", encoding="utf-8") as stdout, logs["stderr"].open("x", encoding="utf-8") as stderr:
        try:
            result = subprocess.run(command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL,
                                    stdout=stdout, stderr=stderr, timeout=1800, check=False)
        except subprocess.TimeoutExpired:
            return {"success": False, "error": "Offline render exceeded 30 minutes.",
                    "logs": {key: str(path) for key, path in logs.items()}}
    if result.returncode:
        return {"success": False, "returncode": result.returncode,
                "logs": {key: str(path) for key, path in logs.items()}}
    metadata = json.loads((site_dir.parent / f"{site_dir.name}.render.json").read_text(encoding="utf-8"))
    return {**metadata, "logs": {key: str(path) for key, path in logs.items()}}


def verify_views(baseline_dir: Path, restored_dir: Path, output_root: Path, now: str) -> dict:
    """Re-render both inputs offline in fresh processes; never replace existing directories."""
    stamp = _instant(now).isoformat()
    baseline, restored = Path(baseline_dir).resolve(), Path(restored_dir).resolve()
    output = _local_output(Path(output_root))
    if baseline == restored or not baseline.is_dir() or not restored.is_dir():
        raise ValueError("View verification needs two distinct source directories.")
    if any(output.is_relative_to(source) or source.is_relative_to(output) for source in (baseline, restored)):
        raise ValueError("Render output and source directories must not overlap.")
    run_root = output / uuid.uuid4().hex
    run_root.mkdir(parents=True, exist_ok=False)
    renders = {label: _run_render(source, run_root / label, stamp)
               for label, source in (("baseline", baseline), ("restored", restored))}
    report = {
        "scope": "Legacy site output parity; does not verify a future normalized API or browser interactions.",
        "fixed_instant": stamp, "output_root": str(run_root), "renders": renders, "success": False,
    }
    if not all(item.get("success") and item.get("sources_unchanged") and item.get("network_attempts") == 0
               for item in renders.values()):
        return report
    baseline_files, restored_files = _files(run_root / "baseline"), _files(run_root / "restored")
    missing = sorted(baseline_files.keys() - restored_files.keys())
    extra = sorted(restored_files.keys() - baseline_files.keys())
    changed = sorted(key for key in baseline_files.keys() & restored_files.keys()
                     if baseline_files[key] != restored_files[key])
    report.update(
        baseline_files=len(baseline_files), restored_files=len(restored_files),
        baseline_bytes=sum(item["bytes"] for item in baseline_files.values()),
        restored_bytes=sum(item["bytes"] for item in restored_files.values()),
        missing_files=missing, extra_files=extra, changed_files=changed,
        file_hashes={"baseline": baseline_files, "restored": restored_files},
        success=not (missing or extra or changed),
    )
    return report


def _render_child(data_dir: Path, site_root: Path, now: str) -> None:
    instant = _instant(now)
    data_dir, site_root = data_dir.resolve(), _local_output(site_root)
    if site_root.exists() or not data_dir.is_dir() or site_root.is_relative_to(data_dir):
        raise ValueError("Child render requires existing sources and a fresh separate output directory.")
    if os.environ.get("WTARG_DATA_DIR") != str(data_dir) or os.environ.get("WTARG_SITE_ROOT") != str(site_root):
        raise ValueError("Set isolated runtime paths before importing the site renderer.")
    import requests

    import time_utils
    from cloudflare.assess_import import fingerprints

    attempts = []

    def deny_network(*args, **kwargs):
        attempts.append(True)
        raise RuntimeError("Network requests are forbidden during import view verification.")

    before = fingerprints(data_dir)
    with (
        patch.object(time_utils, "utc_now", return_value=instant),
        patch.object(requests.sessions.Session, "request", side_effect=deny_network),
        patch.object(socket.socket, "connect", side_effect=deny_network),
        patch.object(socket, "getaddrinfo", side_effect=deny_network),
    ):
        from site_renderer import render_site_from_data

        render_site_from_data(data_dir, site_root)
    unchanged = before == fingerprints(data_dir)
    if attempts or not unchanged:
        raise RuntimeError("Offline render attempted a network request or changed source data.")
    status = site_root.parent / f"{site_root.name}.status.json"
    issues = json.loads(status.read_text(encoding="utf-8")).get("issues", []) if status.exists() else []
    metadata = {"success": True, "sources_unchanged": unchanged, "network_attempts": len(attempts),
                "issue_count": len(issues), "fixed_instant": instant.isoformat()}
    (site_root.parent / f"{site_root.name}.render.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--render-only", action="store_true", required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--site-root", type=Path, required=True)
    parser.add_argument("--now", required=True)
    args = parser.parse_args()
    _render_child(args.data_dir, args.site_root, args.now)


if __name__ == "__main__":
    main()
