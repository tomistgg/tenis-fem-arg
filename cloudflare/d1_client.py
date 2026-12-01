"""Private local RPC to Wrangler's authenticated remote D1 binding."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
from contextlib import suppress
from pathlib import Path

from cloudflare.assess_import import ROOT, read_json
from cloudflare.prepare_read_release import encoded

ACCOUNT = "ea20587143961855be85592973f8357d"
DATABASE = "98da27cd-2d9d-4380-bedd-362ecb462719"
LOCAL = ROOT / "cloudflare/.local/d1-staging"


class D1Error(RuntimeError):
    """An administrative D1 request failed without exposing credentials or source data."""


class D1Client:
    def __init__(self):
        cache = Path(os.environ.get("LOCALAPPDATA", "")) / "npm-cache/_npx"
        candidates = sorted(cache.glob("*/node_modules/wrangler/package.json"))
        wrangler = next((path.parent / "wrangler-dist/cli.js" for path in candidates
                         if read_json(path).get("version") == "4.160.1"), None)
        if wrangler is None:
            raise D1Error("Pinned Wrangler 4.160.1 must be available in the existing npm cache.")
        LOCAL.mkdir(parents=True, exist_ok=True)
        config = {"name": "wtarg-import-admin", "account_id": ACCOUNT, "compatibility_date": "2026-11-04",
                  "d1_databases": [{"binding": "ENTRY_LISTS_DB", "database_name": "wta-entry-lists",
                                    "database_id": DATABASE, "remote": True}]}
        config_path = LOCAL / "wrangler.json"
        config_path.write_bytes(encoded(config))
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("WTARG_") and key not in {"GH_TOKEN", "GITHUB_TOKEN"}}
        environment.update(WRANGLER_LOG="error", WRANGLER_SEND_METRICS="false", NO_COLOR="1", CI="true")
        self.process = subprocess.Popen(
            ["node", str(ROOT / "cloudflare/d1-bridge.cjs"), "--wrangler", str(wrangler),
             "--config", str(config_path)], cwd=ROOT, env=environment, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self.lines, self.sequence = queue.Queue(), 0
        threading.Thread(target=self._read, daemon=True).start()
        try:
            if self._receive().get("ready") is not True:
                raise D1Error("The authenticated D1 bridge did not become ready.")
        except BaseException:
            self.close()
            raise

    def _read(self):
        try:
            while raw := self.process.stdout.readline(5_000_001):
                if len(raw.encode("utf-8")) > 5_000_000:
                    break
                self.lines.put(json.loads(raw))
        except (OSError, ValueError):
            pass
        self.lines.put(None)

    def _receive(self):
        try:
            result = self.lines.get(timeout=90)
        except queue.Empty:
            raise D1Error("D1 did not respond in time; resume through its durable receipts.") from None
        if not isinstance(result, dict):
            raise D1Error("D1 connection ended; resume through its durable receipts.")
        return result

    def _call(self, command):
        self.sequence += 1
        command = {"id": self.sequence, **command}
        raw = json.dumps(command, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        if len(raw.encode("utf-8")) > 1_100_000:
            raise D1Error("D1 administrative request exceeds its reviewed size bound.")
        try:
            self.process.stdin.write(raw)
            self.process.stdin.flush()
        except OSError:
            raise D1Error("D1 connection ended; check its durable receipts before retrying.") from None
        response = self._receive()
        if response.get("id") != self.sequence or response.get("ok") is not True:
            raise D1Error("D1 request failed; staged progress and reserved quota must be checked before retrying.")
        return response["result"]

    def query(self, sql, params=None):
        return self._call({"op": "query", "sql": sql, "params": params or []})

    def batch(self, statements):
        return self._call({"op": "batch", "statements": statements})

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.close()
                self.process.wait(timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
                else:
                    self.process.kill()
                self.process.wait(timeout=10)
        for stream in (self.process.stdin, self.process.stdout):
            with suppress(OSError):
                stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
