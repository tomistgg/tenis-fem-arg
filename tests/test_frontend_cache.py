"""A fresh page cannot mix cached code or lazy bundles from another generated snapshot."""

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup


def integrity(path):
    return "sha256-" + base64.b64encode(hashlib.sha256(path.read_bytes()).digest()).decode("ascii")


def test_generated_scripts_and_styles_pin_versions_and_actual_file_bytes(offline_generated_site):
    site = offline_generated_site
    page = BeautifulSoup((site / "app.html").read_text(encoding="utf-8-sig"), "html.parser")
    code = page.find("meta", attrs={"name": "wtarg-application-version"})["content"]
    baseline = page.find("meta", attrs={"name": "wtarg-baseline-version"})["content"]
    bootstrap = page.find("meta", attrs={"name": "wtarg-bootstrap-sha256"})["content"]
    assert len(code) == len(baseline) == 64 and code != baseline
    assert bootstrap == hashlib.sha256((site / "data/read-bootstrap.json").read_bytes()).hexdigest()
    for tag in page.find_all(["script", "link"]):
        reference = tag.get("data-src") or tag.get("src") or tag.get("href") or ""
        url = urlsplit(reference)
        if url.scheme or not url.path.endswith((".js", ".css")):
            continue
        data = url.path.startswith("data/") or url.path == "assets/js/generated-data.js"
        assert parse_qs(url.query) == {"v": [baseline if data else code]}
        expected = tag.get("data-integrity") if tag.has_attr("data-src") else tag.get("integrity")
        assert expected == integrity(site / url.path), url.path


def test_every_lazy_static_data_bundle_has_snapshot_integrity(offline_generated_site):
    site = offline_generated_site
    source = (site / "assets/js/generated-data.js").read_text(encoding="utf-8")
    data = json.loads(source.removeprefix("window.__WTARG_GENERATED_DATA__ = ")[:-2])
    bundles = data["baselineBundles"]
    assert {"data/history_data_bundle.js", "data/player_aliases_wta_itf_bundle.js",
            "data/wta_rankings_latest_bundle.js"} <= bundles.keys()
    for reference, expected in bundles.items():
        assert expected == integrity(site / reference)
