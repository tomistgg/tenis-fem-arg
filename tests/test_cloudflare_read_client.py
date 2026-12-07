"""Exercise read-release integrity, pinning and atomic fallback without provider requests."""

import shutil
import subprocess
from html import unescape
from pathlib import Path

import pytest

from build_deploy_site import configure_read_api
from html_generator import _read_api_base, frontend_application_version


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_read_client_integrity_contract():
    script = Path(__file__).with_name("cloudflare_read_client.test.mjs")
    result = subprocess.run([shutil.which("node"), "--test", str(script)],
                            text=True, capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("origin", ["https://example.com", "http://127.0.0.1:8799", "/", ""])
def test_read_api_configuration_accepts_origins_and_preserves_the_code_version(monkeypatch, origin):
    original = frontend_application_version()
    monkeypatch.setenv("WTARG_READ_API", origin)
    assert _read_api_base() == origin
    assert frontend_application_version() == original


@pytest.mark.parametrize("origin", [
    "javascript:alert(1)", "http://example.com", "https://user:secret@example.com",
    "https://example.com/api", "https://example.com?token=test", "https://example.com#fragment",
    'https://example.com\"', "https://example.com\\foo", "https://example.com:bad",
    "https://example.com\n.invalid", "https://example.com; default-src *",
])
def test_read_api_configuration_rejects_nonorigins_and_markup(monkeypatch, origin):
    monkeypatch.setenv("WTARG_READ_API", origin)
    with pytest.raises(ValueError):
        _read_api_base()


def test_configuring_prepared_site_changes_only_api_meta_and_connect_policy(tmp_path, monkeypatch):
    monkeypatch.delenv("WTARG_READ_API", raising=False)
    page = tmp_path / "app.html"
    page.write_text('<meta name="wtarg-api" content="">'
                    '<meta http-equiv="Content-Security-Policy" content="connect-src &#x27;self&#x27;;">'
                    '<meta name="wtarg-application-version" content="stable">', encoding="utf-8")
    configure_read_api(tmp_path, "https://example.com")
    content = page.read_text(encoding="utf-8-sig")
    assert '<meta name="wtarg-api" content="https://example.com">' in content
    assert "connect-src 'self' https://example.com;" in unescape(content)
    assert 'name="wtarg-application-version" content="stable"' in content
    assert sorted(path.name for path in tmp_path.iterdir()) == ["app.html"]


def test_generator_exports_pure_json_matching_the_static_frontend_and_all_fragment_slots(offline_generated_site):
    import json
    import re

    bootstrap = json.loads((offline_generated_site / "data/read-bootstrap.json").read_text(encoding="utf-8"))
    generated = (offline_generated_site / "assets/js/generated-data.js").read_text(encoding="utf-8")
    static = json.loads(generated.removeprefix("window.__WTARG_GENERATED_DATA__ = ")[:-2])
    html = (offline_generated_site / "app.html").read_text(encoding="utf-8-sig")
    assert bootstrap["data"] == static
    assert bootstrap["schemaVersion"] == 1
    assert bootstrap["applicationVersion"] == frontend_application_version()
    slots = re.findall(r'data-wtarg-fragment="([A-Z0-9_]+)"', html)
    assert len(slots) == len(set(slots)) == len(bootstrap["fragments"])
    assert set(slots) == bootstrap["fragments"].keys()
    assert all(isinstance(value, str) for value in bootstrap["fragments"].values())
    assert '<meta name="wtarg-api" content="">' in html
    # These scripts must use the final data and option elements before routing.
    for path in ("app.js", "refresh.js", "tabs/draws.js", "router.js"):
        versioned_path = f'assets/js/{path}?v={bootstrap["applicationVersion"]}'
        assert f'<script type="application/wtarg-script" data-src="{versioned_path}" data-integrity="sha256-' in html
