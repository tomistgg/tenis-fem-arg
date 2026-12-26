"""Ranking files are lossless recovery inputs and a guarded external publishing boundary."""

import base64
import csv
import io
import json
import subprocess
from pathlib import Path

import pytest

from canonical_data import RANKING_FILENAMES
from cloudflare import ranking_assets as assets
from cloudflare import source_checkpoint as checkpoint
from cloudflare.assess_import import ARCHIVE_FIELDS
from cloudflare.prepare_read_release import encoded

STAMP = "2026-11-14T12:00:00+00:00"
REVISION = "a" * 40
ORIGIN = "https://abcd1234.wtarg-ranking-files.pages.dev"


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    data, archives = tmp_path / "data", tmp_path / "archives"
    data.mkdir()
    (archives / "rankings").mkdir(parents=True)
    index = []
    dates = ["1999-11-08", "2009-11-09", "2019-11-11", "2026-11-09"]
    for position, (name, week) in enumerate(zip(RANKING_FILENAMES, dates, strict=True)):
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(["week_date", *ARCHIVE_FIELDS])
        writer.writerow([week, str(position + 1), "001", "", 'Café, "Player"', "ARG", ""])
        raw = buffer.getvalue().encode("utf-8")
        (data / name).write_bytes((b"\xef\xbb\xbf" if position == 0 else b"") + raw)
        body = encoded({"schema_version": 1, "series": "wta_singles", "week_date": week,
                        "fields": ARCHIVE_FIELDS, "rows": [[str(position + 1), 1, None, 'Café, "Player"', "ARG", ""]],
                        "raw_overrides": {"0": {"rank": "001"}}})
        checksum = checkpoint.digest(body)
        path = f"rankings/{week}-{checksum}.json"
        (archives / path).write_bytes(body)
        index.append({"week_date": week, "path": path, "sha256": checksum, "bytes": len(body),
                      "rows": 1, "source_file": name})
    (data / "settings.json").write_bytes(b'{"private": "must not publish this input"}\r\n')
    (archives / "ranking-index.json").write_bytes(encoded({"archives": index}))
    monkeypatch.setattr(checkpoint, "source_names", lambda: {*RANKING_FILENAMES, "settings.json"})
    source, blobs = checkpoint.checkpoint_sources(data, REVISION, normalized_at=STAMP,
                                                 captured_at=STAMP, external_rankings=True)
    public = {"bootstrap": {"private": "not a ranking asset"}, "identities": ["not ranking data"],
              "rankings-latest": {"p": [["Player"]], "d": {dates[-1]: [[1, 1, None]]}},
              "rankings-2026": {"p": [["Player"]], "d": {dates[-1]: [[1, 1, None]]}}}
    package = assets.build_ranking_assets(data, public, source, archives, tmp_path / "packages")
    return {"data": data, "archives": archives, "source": source, "blobs": blobs,
            "resources": public, "package": package, "tmp": tmp_path}


def test_external_sources_restore_every_original_byte_without_d1_ranking_blobs(prepared):
    source, blobs, package = (prepared[key] for key in ("source", "blobs", "package"))
    assert len(blobs) == 1
    assert {item["name"] for item in source["files"] if item.get("storage")} == set(RANKING_FILENAMES)
    directory = Path(package["assets"])
    for path in (directory / "source").iterdir():
        raw = path.read_bytes()
        blobs[path.stem] = {"sha256": path.stem, "bytes": len(raw), "base64": base64.b64encode(raw).decode()}
    source["rankingAssets"] = {"schemaVersion": 1, "bundleId": package["bundle_id"], "origin": ORIGIN}
    restored = prepared["tmp"] / "restored"
    checkpoint.unpack_sources(source, restored, blobs.__getitem__)
    assert {path.name: path.read_bytes() for path in prepared["data"].iterdir()} == {
        path.name: path.read_bytes() for path in restored.iterdir()
    }
    core = json.loads((directory / "manifest.json").read_bytes())
    assert checkpoint.digest((directory / "manifest.json").read_bytes()) == package["bundle_id"]
    assert set(core["sources"]) == set(RANKING_FILENAMES)
    assert set(core["resources"]) == {"rankings-latest", "rankings-2026"}
    assert len(core["weeks"]) == 4
    assert not any(path.name in {"settings.json", "bootstrap.json", "identities.json"}
                   for path in directory.rglob("*"))
    for name, resource in core["resources"].items():
        raw = b"".join(json.loads((directory / f"public/{name}/{index}.json").read_bytes())["text"].encode()
                       for index in range(len(resource["parts"])))
        assert json.loads(raw) == prepared["resources"][name]


def test_opted_in_public_history_uses_the_same_verified_bundle(prepared):
    history = {"matches": [["Fixture"]]}
    public = {**prepared["resources"], "history": history}
    package = assets.build_ranking_assets(prepared["data"], public, prepared["source"], prepared["archives"],
                                         prepared["tmp"] / "with-history", include_history=True)
    files = Path(package["assets"])
    assert json.loads(json.loads((files / "public/history/0.json").read_bytes())["text"]) == history
    assert set(package["manifest"]["resources"]) == {"rankings-latest", "rankings-2026", "history"}
    assert not (files / "public/bootstrap").exists()
    ref = {"schemaVersion": 1, "bundleId": package["bundle_id"], "origin": ORIGIN}

    def requester(url, **_kwargs):
        body = (files / url.removeprefix(ORIGIN + "/")).read_bytes()
        return Response(body)

    assert assets._verify_reference(ref, ref["bundleId"], "wtarg-ranking-files", requester, check_history=True) == ref

    def corrupt_history(url, **kwargs):
        return Response(b'{"text":"corrupt"}') if "/public/history/" in url else requester(url, **kwargs)

    with pytest.raises(ValueError, match="history.*checksum"):
        assets._verify_reference(ref, ref["bundleId"], "wtarg-ranking-files", corrupt_history, check_history=True)


def test_points_archive_is_verified_with_the_accepted_ranking_bundle(prepared):
    companions = {"points-archive.json": b'{"events":[]}', "points-state.json": b'{}', "points-matches.bin": b"sqlite"}
    companions[assets.ENTRY_SPECIAL_RANKINGS] = b'{"players":{}}'
    package = assets.build_ranking_assets(prepared["data"], prepared["resources"], prepared["source"],
                                         prepared["archives"], prepared["tmp"] / "with-points", points=companions)
    directory = Path(package["assets"])
    reference = {"schemaVersion": 1, "bundleId": package["bundle_id"], "origin": ORIGIN}

    def requester(url, **_kwargs):
        return Response((directory / url.removeprefix(ORIGIN + "/")).read_bytes())

    assert assets.read_points_assets(reference, companions, requester) == companions
    assert assets.read_points_assets(reference, [assets.ENTRY_SPECIAL_HISTORY], requester) == {}
    companions[assets.ENTRY_SPECIAL_HISTORY] = b"two-year singles history"
    with_history = assets.build_ranking_assets(prepared["data"], prepared["resources"], prepared["source"],
                                               prepared["archives"], prepared["tmp"] / "with-history",
                                               points=companions)
    history_ref = {**reference, "bundleId": with_history["bundle_id"]}
    history_path = Path(with_history["assets"]) / assets.ENTRY_SPECIAL_HISTORY

    def with_history_request(url, **_kwargs):
        return Response((history_path.parent / url.removeprefix(ORIGIN + "/")).read_bytes())

    assert assets.read_points_assets(history_ref, companions, with_history_request) == companions
    history_path.write_bytes(b"damaged")
    with pytest.raises(ValueError, match="checksum"):
        assets.read_points_assets(history_ref, [assets.ENTRY_SPECIAL_HISTORY], with_history_request)
    assert b"/points-archive.json\n  Access-Control-Allow-Origin: *" in (directory / "_headers").read_bytes()
    (directory / "points-archive.json").write_bytes(b'{"events":[1]}')
    with pytest.raises(ValueError, match="Points Breakdown"):
        assets._checked_package(package)
    with pytest.raises(ValueError):
        assets.read_points_assets(reference, companions, requester)


def test_source_storage_migration_never_loses_recovery_bytes(prepared):
    data = prepared["data"]
    legacy, legacy_blobs = checkpoint.checkpoint_sources(data, REVISION, normalized_at=STAMP, captured_at=STAMP)
    external, blobs = checkpoint.checkpoint_sources(data, REVISION, previous=legacy, normalized_at=STAMP,
                                                   captured_at=STAMP, external_rankings=True)
    assert blobs == {} and len(legacy_blobs) == 5
    assert external["sourceVersion"] == legacy["sourceVersion"]
    assert sum(item.get("storage") == "ranking-assets" for item in external["files"]) == 4
    external["rankingAssets"] = {"schemaVersion": 1, "bundleId": prepared["package"]["bundle_id"], "origin": ORIGIN}
    repeated, blobs = checkpoint.checkpoint_sources(data, REVISION, previous=external, normalized_at=STAMP,
                                                   captured_at=STAMP, external_rankings=True)
    assert repeated == external and blobs == {}
    back, back_blobs = checkpoint.checkpoint_sources(data, REVISION, previous=external,
                                                     normalized_at=STAMP, captured_at=STAMP)
    assert all("storage" not in item for item in back["files"])
    assert "rankingAssets" not in back and len(back_blobs) == 4


@pytest.mark.parametrize("origin", ["https://wtarg-ranking-files.pages.dev", "http://abcd1234.wtarg-ranking-files.pages.dev",
                                    ORIGIN + "/", ORIGIN + "?token=x", "https://abcd1234.attacker.pages.dev"])
def test_asset_origins_require_the_configured_immutable_pages_project(origin):
    with pytest.raises(ValueError):
        checkpoint.validate_ranking_reference({"schemaVersion": 1, "bundleId": "a" * 64, "origin": origin},
                                               "wtarg-ranking-files")


def test_nonranking_sources_cannot_be_externalized(prepared):
    source = json.loads(json.dumps(prepared["source"]))
    next(item for item in source["files"] if item["name"] == "settings.json")["storage"] = "ranking-assets"
    with pytest.raises(ValueError, match="Only complete WTA"):
        checkpoint.validate_manifest(source)


@pytest.mark.parametrize("corruption", ["missing", "path", "bytes"])
def test_package_rejects_missing_or_changed_historical_archives(prepared, corruption):
    path = prepared["archives"] / "ranking-index.json"
    index = json.loads(path.read_bytes())
    if corruption == "missing":
        index["archives"].pop()
    elif corruption == "path":
        index["archives"][0]["path"] = "../settings.json"
    else:
        (prepared["archives"] / index["archives"][0]["path"]).write_text("{}", encoding="utf-8")
    path.write_bytes(encoded(index))
    with pytest.raises(ValueError):
        assets.build_ranking_assets(prepared["data"], prepared["resources"], prepared["source"],
                                    prepared["archives"], prepared["tmp"] / "broken")
    assert not (prepared["tmp"] / "broken").exists()


class Response:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status
        self.headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def iter_content(self, _size):
        yield self.body


def forbidden(*args, **kwargs):
    raise AssertionError("A disabled or unchanged package must not deploy")


def test_publication_is_explicitly_disabled_even_with_existing_credentials(prepared, monkeypatch):
    monkeypatch.delenv("WTARG_RANKING_PUBLISH_ENABLED", raising=False)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-pages-token")
    with pytest.raises(ValueError, match="disabled"):
        assets.publish_ranking_assets(prepared["package"], REVISION, executor=forbidden, requester=forbidden)


def test_unchanged_bundle_reuses_a_verified_deployment_without_credentials(prepared, monkeypatch):
    monkeypatch.delenv("WTARG_RANKING_PUBLISH_ENABLED", raising=False)
    monkeypatch.setenv("WTARG_RANKING_PAGES_PROJECT", "wtarg-ranking-files")
    ref = {"schemaVersion": 1, "bundleId": prepared["package"]["bundle_id"], "origin": ORIGIN}
    calls = []

    def requester(url, **kwargs):
        calls.append((url, kwargs))
        assert kwargs["allow_redirects"] is False
        assert "Authorization" not in kwargs["headers"]
        return Response((Path(prepared["package"]["assets"]) / "manifest.json").read_bytes())

    assert assets.publish_ranking_assets(prepared["package"], REVISION, previous=ref,
                                         executor=forbidden, requester=requester) == ref
    assert len(calls) == 1 and calls[0][0] == ORIGIN + "/manifest.json"


@pytest.mark.parametrize("outcome", ["success", "exit", "alias", "checksum", "missing-project"])
def test_publisher_checks_project_execution_and_remote_content(prepared, monkeypatch, outcome):
    monkeypatch.setenv("WTARG_RANKING_PUBLISH_ENABLED", "1")
    monkeypatch.setenv("WTARG_RANKING_PAGES_PROJECT", "wtarg-ranking-files")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "b" * 32)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-pages-token")
    monkeypatch.setenv("WTARG_COLLECTOR_TOKEN", "do-not-forward-this-token")
    monkeypatch.setenv("WTARG_COLLECTOR_LEASE_TOKEN", "do-not-forward-this-lease")
    monkeypatch.setenv("GITHUB_TOKEN", "do-not-forward-gh-token")
    calls = []

    def requester(url, **kwargs):
        calls.append(url)
        assert kwargs["allow_redirects"] is False
        if url.startswith("https://api.cloudflare.com/"):
            assert kwargs["headers"]["Authorization"] == "Bearer test-pages-token"
            return Response(encoded({"success": outcome != "missing-project", "result": {
                "name": "wtarg-ranking-files", "subdomain": "wtarg-ranking-files.pages.dev", "source": None,
            }}))
        assert "Authorization" not in kwargs["headers"]
        raw = (Path(prepared["package"]["assets"]) / "manifest.json").read_bytes()
        return Response(b"{}" if outcome == "checksum" else raw)

    def execute(command, **kwargs):
        calls.append("deploy")
        assert command[2:5] == ["wrangler@4.160.1", "pages", "deploy"]
        assert kwargs["env"]["CLOUDFLARE_API_TOKEN"] == "test-pages-token"
        assert kwargs["env"]["WRANGLER_LOG"] == "log"  # "info" hides the real CLI's deployment URL.
        assert not any(key.startswith("WTARG_") for key in kwargs["env"])
        assert "GITHUB_TOKEN" not in kwargs["env"] and "test-pages-token" not in command
        url = "https://ranking-files.wtarg-ranking-files.pages.dev" if outcome == "alias" else ORIGIN
        output = "Deployment complete: " + url + "\nDeployment alias URL: https://ranking-files.wtarg-ranking-files.pages.dev\n"
        return subprocess.CompletedProcess(command, 1 if outcome == "exit" else 0, stdout=output)

    if outcome == "success":
        assert assets.publish_ranking_assets(prepared["package"], REVISION, executor=execute,
                                             requester=requester) == {
            "schemaVersion": 1, "bundleId": prepared["package"]["bundle_id"], "origin": ORIGIN,
        }
    else:
        with pytest.raises(ValueError):
            assets.publish_ranking_assets(prepared["package"], REVISION, executor=execute, requester=requester)
    if outcome == "missing-project":
        assert "deploy" not in calls


def test_extra_executable_or_altered_package_is_never_sent_to_pages(prepared, monkeypatch):
    monkeypatch.setenv("WTARG_RANKING_PUBLISH_ENABLED", "1")
    (Path(prepared["package"]["assets"]) / "_worker.js").write_text("export default {}", encoding="utf-8")
    with pytest.raises(ValueError, match="declared static"):
        assets.publish_ranking_assets(prepared["package"], REVISION, executor=forbidden, requester=forbidden)
