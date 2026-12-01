"""Exercise global refresh coordination and version-safe adoption without provider requests."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_refresh_client_coordination_contract():
    script = Path(__file__).with_name("cloudflare_refresh_client.test.mjs")
    result = subprocess.run([shutil.which("node"), "--test", str(script)],
                            text=True, capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
