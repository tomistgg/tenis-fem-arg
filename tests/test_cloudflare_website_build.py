"""Website code builds restore accepted inputs and refuse incompatible or moving releases."""

import copy
import json
from pathlib import Path

import pytest

from cloudflare import build_website as website
from cloudflare import prepare_read_release as release
from cloudflare import rehearse_import as rehearsal
from cloudflare import source_checkpoint as checkpoint

APP = "a" * 64
REVISION = "b" * 40
STAMP = "2026-11-15T00:00:00+00:00"
ORIGIN = "https://tennis-wta-api.example.workers.dev"
DRAW_PATH = "/wtarg/v1/draw-results/itf/w-itf-per-2026-003/QS"
HISTORY_THROUGH = "2026-11-15T00:05:00.000Z"


def public_resources():
    return {"bootstrap": {"schemaVersion": 1, "applicationVersion": APP, "data": {}, "fragments": {}},
            "history": [{"result": "6-2"}], "identities": [{"name": "Player"}],
            "rankings-latest": {"p": [], "d": {}}}


def reseal(manifest):
    core = {key: value for key, value in manifest.items() if key != "releaseId"}
    return {**core, "releaseId": release.digest(release.encoded(core))}


class Client:
    origin = ORIGIN

    def __init__(self, manifest, source, blobs):
        self.manifest, self.source, self.blobs = manifest, source, blobs
        self.public_after = None
        self.public_reads = 0
        self.calls = []
        self.entry_snapshot = {"saved_at": STAMP, "models": [
            {"week": "2027-01-04", "name": "WTA Auckland", "main": [{"id": "123", "name": "Example"}]},
        ]}
        self.saved_feeds = {
            "/data/rankings": {"date": "2026-11-09", "rows": [{"id": "123"}]},
            "/data/wta-calendar": {"schema_version": 2, "fetched_at": STAMP, "items": []},
            "/wtarg/v1/itf-draws": {"tournaments": [{"key": "w-itf-per-2026-003", "types": ["QS"]}]},
            "/wtarg/v1/order-of-play": {"limoges": {"days": [{"date": "2026-12-20"}]}},
            DRAW_PATH: {"fetched_at": STAMP, "matches": [{"winner": "Example"}]},
        }

    def call(self, method, path, payload=None, *, fenced=True, public=False, params=None):
        self.calls.append((method, path, public))
        assert method == "GET", "A website build must never acquire a lease or mutate remote state"
        assert payload is None
        if public:
            if path == "/entry-lists":
                return {"snapshot": copy.deepcopy(self.entry_snapshot)}
            if path == website.HISTORY_PATH:
                if not params["after"]:
                    assert not params["through"]
                    return {"through": HISTORY_THROUGH, "next": "first", "events": [{"scope": "first", "rows": []}]}
                assert params["through"] == HISTORY_THROUGH and params["after"] == "first"
                return {"through": HISTORY_THROUGH, "next": None, "events": [{"scope": "second", "rows": []}]}
            if path in website.SAVED_FEEDS or path == DRAW_PATH:
                return {"snapshot": copy.deepcopy(self.saved_feeds.get(path))}
            assert path == "/wtarg/v1/manifest"
            self.public_reads += 1
            result = self.public_after if self.public_reads > 1 and self.public_after else self.manifest
            return copy.deepcopy(result)
        if path == "/source":
            return {"manifest": copy.deepcopy(self.source)}
        if path == "/order-of-play":
            return {"snapshot": copy.deepcopy(self.saved_feeds.get("/wtarg/v1/order-of-play"))}
        prefix = "/source/blobs/"
        assert path.startswith(prefix)
        return copy.deepcopy(self.blobs[path.removeprefix(prefix)])


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    import html_generator

    monkeypatch.setattr(rehearsal, "LOCAL", tmp_path)
    monkeypatch.setattr(website, "LOCAL", tmp_path)
    monkeypatch.setattr(html_generator, "frontend_application_version", lambda: APP)
    monkeypatch.setattr(website, "resources_from_site", lambda site: public_resources())
    source_dir = tmp_path / "original"
    source_dir.mkdir()
    originals = {"history.csv": b'week,id,points,name\r\n2026-11-09,1,,"Name, original"\r\n',
                 "settings.json": b'\xef\xbb\xbf{"null":null,"name":"caf\xc3\xa9"}\r\n'}
    for name, raw in originals.items():
        (source_dir / name).write_bytes(raw)
    monkeypatch.setattr(checkpoint, "source_names", lambda: set(originals))
    source, blobs = checkpoint.checkpoint_sources(source_dir, REVISION, normalized_at=STAMP, captured_at=STAMP)
    packaged = release.package_resources(public_resources(),
                                         {"source_sha256": source["sourceVersion"], "frozen_at": STAMP},
                                         tmp_path / "release", STAMP)
    client = Client(packaged["manifest"], source, blobs)
    renders = []

    def render(data_dir, site_dir, instant, api_origin):
        data_dir, site_dir = Path(data_dir), Path(site_dir)
        renders.append((data_dir, site_dir, instant, api_origin))
        assert {path.name: path.read_bytes() for path in data_dir.iterdir() if path.is_file()} == originals
        assert api_origin == ORIGIN
        site_dir.mkdir(parents=True, exist_ok=True)
        (site_dir / "app.html").write_text("<!doctype html><title>Reviewed WTARG</title>", encoding="utf-8")
        (site_dir / "index.html").write_text("Reviewed artifact", encoding="utf-8")
        return {"success": True, "sources_unchanged": True, "network_attempts": 0}

    return {"root": tmp_path, "source_dir": source_dir, "originals": originals, "client": client,
            "render": render, "renders": renders}


def test_website_build_restores_exact_accepted_bytes_using_get_requests_only(inputs):
    output = inputs["root"] / "review-site"
    website.prepare(output, inputs["client"], renderer=inputs["render"])
    assert (output / "index.html").read_text(encoding="utf-8") == "Reviewed artifact"
    assert len(inputs["renders"]) == 1
    assert {path.name: path.read_bytes() for path in inputs["source_dir"].iterdir()} == inputs["originals"]
    assert all(method == "GET" for method, _, _ in inputs["client"].calls)
    assert inputs["client"].public_reads >= 2
    assert json.loads((output / "data/wta-entry-lists.json").read_bytes()) == inputs["client"].entry_snapshot
    for path in ("/data/rankings", "/data/wta-calendar", "/wtarg/v1/itf-draws", "/wtarg/v1/order-of-play", DRAW_PATH):
        assert json.loads((output / f"data/live{path}.json").read_bytes())["snapshot"] == (
            inputs["client"].saved_feeds[path]
        )
    history = json.loads((output / f"data/live{website.HISTORY_PATH}.json").read_bytes())["snapshot"]
    assert history["through"] == HISTORY_THROUGH
    assert [event["scope"] for event in history["events"]] == ["first", "second"]
    assert not (output / "data/settings.json").exists()


def test_new_website_code_requires_a_matching_accepted_api_release_before_render(inputs):
    inputs["client"].manifest = reseal({**inputs["client"].manifest, "applicationVersion": "c" * 64})
    output = inputs["root"] / "wrong-code"
    with pytest.raises((ValueError, RuntimeError)):
        website.prepare(output, inputs["client"], renderer=inputs["render"])
    assert inputs["renders"] == [] and not output.exists()


def test_public_and_private_sources_must_name_the_same_accepted_data(inputs):
    inputs["client"].manifest = reseal({**inputs["client"].manifest, "sourceVersion": "c" * 64})
    output = inputs["root"] / "wrong-source"
    with pytest.raises((ValueError, RuntimeError)):
        website.prepare(output, inputs["client"], renderer=inputs["render"])
    assert inputs["renders"] == [] and not output.exists()


def test_corrupt_recovery_blob_cannot_produce_a_website_artifact(inputs):
    blob = next(iter(inputs["client"].blobs.values()))
    blob["base64"] = "Y29ycnVwdA=="
    output = inputs["root"] / "corrupt-source"
    with pytest.raises((ValueError, RuntimeError)):
        website.prepare(output, inputs["client"], renderer=inputs["render"])
    assert inputs["renders"] == [] and not output.exists()


def test_changed_public_pointer_during_build_keeps_the_artifact_unpublished(inputs):
    inputs["client"].public_after = reseal({**inputs["client"].manifest, "preparedAt": "2026-11-15T00:00:01+00:00"})
    output = inputs["root"] / "moving-source"
    with pytest.raises((ValueError, RuntimeError)):
        website.prepare(output, inputs["client"], renderer=inputs["render"])
    assert len(inputs["renders"]) == 1 and not output.exists()


def test_an_existing_review_artifact_is_never_overwritten(inputs):
    output = inputs["root"] / "existing-site"
    output.mkdir()
    marker = output / "index.html"
    marker.write_text("User's existing preview", encoding="utf-8")
    with pytest.raises((ValueError, RuntimeError)):
        website.prepare(output, inputs["client"], renderer=inputs["render"])
    assert marker.read_text(encoding="utf-8") == "User's existing preview"
    assert inputs["renders"] == []


def test_build_output_cannot_be_written_inside_the_repository_data_directory(inputs):
    output = website.ROOT / "data/forbidden-website-output"
    assert not output.exists()
    with pytest.raises((ValueError, RuntimeError)):
        website.prepare(output, inputs["client"], renderer=inputs["render"])
    assert not output.exists()


def test_a_failed_render_cannot_promote_its_partial_website(inputs):
    def fail(data_dir, site_dir, instant, api_origin):
        Path(site_dir).mkdir(parents=True, exist_ok=True)
        (Path(site_dir) / "index.html").write_text("Partial render", encoding="utf-8")
        raise RuntimeError("Rendering stopped")

    output = inputs["root"] / "failed-site"
    with pytest.raises(RuntimeError):
        website.prepare(output, inputs["client"], renderer=fail)
    assert not output.exists()


def test_render_child_receives_only_safe_runtime_settings_and_no_publishing_secrets(inputs, monkeypatch):
    secrets = {"WTARG_COLLECTOR_TOKEN": "private-collector-token", "WTARG_COLLECTOR_LEASE_TOKEN": "private-lease",
               "WTARG_RANKING_PUBLISH_ENABLED": "1", "CLOUDFLARE_API_TOKEN": "private-pages-token",
               "CLOUDFLARE_PAGES_API_TOKEN": "private-publishing-token", "GH_TOKEN": "private-github-token",
               "GITHUB_TOKEN": "private-github-token"}
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    data, site = inputs["root"] / "isolated-data", inputs["root"] / "isolated-site"
    environment = website._renderer_env(data, site, ORIGIN)
    assert not set(secrets) & environment.keys()
    assert environment["WTARG_DATA_DIR"] == str(data)
    assert environment["WTARG_SITE_ROOT"] == str(site)
    assert environment["WTARG_READ_API"] == ORIGIN


def test_rendered_bootstrap_must_match_the_accepted_code_version(inputs, monkeypatch):
    resources = public_resources()
    resources["bootstrap"]["applicationVersion"] = "c" * 64
    monkeypatch.setattr(website, "resources_from_site", lambda site: resources)
    output = inputs["root"] / "mixed-artifact"
    with pytest.raises((ValueError, RuntimeError)):
        website.prepare(output, inputs["client"], renderer=inputs["render"])
    assert not output.exists()
