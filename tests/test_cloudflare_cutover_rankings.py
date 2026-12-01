"""Ranking bootstrap cannot publish stale or unexpected frozen inputs or expose raw source artifacts."""

import json
import sys
from pathlib import Path

import pytest
import yaml

from cloudflare import bootstrap_cutover_rankings as bootstrap
from cloudflare import rehearse_import as legacy
from cloudflare import source_checkpoint as checkpoints
from cloudflare.prepare_read_release import digest, encoded

REVISION = "a" * 40
STATE = "b" * 40
BUNDLE = "c" * 64
STAMP = "2026-11-15T00:00:00+00:00"


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy, "LOCAL", tmp_path)
    for name in ("GITHUB_REF", "GITHUB_SHA"):
        monkeypatch.delenv(name, raising=False)
    names = {"settings.json", "player_aliases_wta_itf.json", "history.csv"}
    monkeypatch.setattr(bootstrap, "source_names", lambda: names)
    monkeypatch.setattr(checkpoints, "source_names", lambda: names)
    monkeypatch.setattr(bootstrap, "authored_names", lambda: {"settings.json", "player_aliases_wta_itf.json"})
    old = {"settings.json": b'{"points":"old"}\n',
           "player_aliases_wta_itf.json": b'[{"id":"new-discovery"}]\r\n',
           "history.csv": b"id,result\r\n1,6-0\r\n"}
    authored = {**old, "settings.json": b'{"points":"reviewed"}\n',
                "player_aliases_wta_itf.json": b'[{"id":"stale-git-registry"}]\n'}
    values = {"head": REVISION, "status": "", "producer": REVISION, "diff": b"data/cache.json\0README.md\0"}
    calls = {"normalizer": 0, "renderer": 0, "publisher": 0, "remoteHead": 0}

    def git(*arguments):
        if arguments == ("rev-parse", "HEAD"):
            return values["head"].encode()
        if arguments[:1] == ("status",):
            return values["status"].encode()
        if arguments[:2] == ("cat-file", "-t"):
            return b"commit\n"
        if arguments[:3] == ("show", "-s", "--format=%B"):
            return ("Saved data\n\nSource revision: " + values["producer"] + "\n").encode()
        if arguments[:1] == ("diff",):
            return values["diff"]
        if arguments[:2] == ("ls-remote", "--heads"):
            calls["remoteHead"] += 1
            return (values["head"] + "\trefs/heads/main\n").encode()
        reference = arguments[-1]
        commit, name = reference.split(":data/", 1)
        raw = (authored if commit == REVISION else old)[name]
        return str(len(raw)).encode() if arguments[:2] == ("cat-file", "-s") else raw

    monkeypatch.setattr(bootstrap, "_git", git)

    def normalize(data, output, stamp):
        calls["normalizer"] += 1
        assert stamp == STAMP
        output.mkdir()
        path = output / "model.sqlite"
        path.write_bytes(b"fixture model")
        return path

    def render(data, site, instant, api):
        calls["renderer"] += 1
        assert instant == STAMP and api == bootstrap.API
        site.mkdir()

    def ranking(data, resources, source, archives, output):
        output.mkdir()
        assets = output / "assets"
        assets.mkdir()
        (assets / "manifest.json").write_bytes(b"{}")
        (assets / "ranking.json").write_bytes(b"[]")
        return {"bundle_id": BUNDLE, "assets": str(assets), "files": 2, "bytes": 4}

    monkeypatch.setattr(bootstrap, "normalized_model", normalize)
    monkeypatch.setattr(bootstrap, "_render", render)
    monkeypatch.setattr(bootstrap, "resources_from_site", lambda site: {"rankings-latest": {}})
    monkeypatch.setattr(bootstrap, "build_ranking_assets", ranking)
    monkeypatch.setattr(bootstrap, "_checked_package", lambda package: package)

    def publisher(package, revision):
        calls["publisher"] += 1
        assert package["bundle_id"] == BUNDLE and revision == REVISION
        return {"schemaVersion": 1, "bundleId": BUNDLE,
                "origin": "https://deadbeef.wtarg-ranking-files.pages.dev"}

    monkeypatch.setattr(bootstrap, "publish_ranking_assets", publisher)
    monkeypatch.setattr(bootstrap, "verify_published_ranking", lambda release: {"filesVerified": 2, "bytesVerified": 4})
    expected = {**old, "settings.json": authored["settings.json"]}
    source = [{"name": name, "bytes": len(expected[name]), "sha256": digest(expected[name])}
              for name in sorted(names)]
    kwargs = {"revision": REVISION, "data_state_commit": STATE, "source_fingerprint": digest(encoded(source)),
              "captured_at": STAMP, "normalized_at": STAMP, "expected_bundle_id": BUNDLE,
              "output": tmp_path / "bootstrap"}
    return kwargs, calls, values, expected


def test_default_prepares_only_and_preserves_state_registry_discoveries(frozen):
    kwargs, calls, _, expected = frozen
    report = bootstrap.prepare(**kwargs)
    assert not report["published"] and not report["providersFetched"]
    assert calls == {"normalizer": 1, "renderer": 1, "publisher": 0, "remoteHead": 0}
    work = Path(report["output"])
    assert {name: (work / "data" / name).read_bytes() for name in expected} == expected
    assert not (work / "publication").exists()


@pytest.mark.parametrize("field,value,match", [
    ("source_fingerprint", "f" * 64, "source fingerprint"),
    ("expected_bundle_id", "f" * 64, "expected reviewed bundle"),
    ("captured_at", "2026-11-15", "timezone-aware"),
])
def test_wrong_explicit_inputs_never_publish(frozen, field, value, match):
    kwargs, calls, _, _ = frozen
    with pytest.raises(ValueError, match=match):
        bootstrap.prepare(**{**kwargs, field: value})
    assert calls["publisher"] == 0 and calls["remoteHead"] == 0


@pytest.mark.parametrize("changed", ["head", "status", "producer"])
def test_unreviewed_checkout_or_wrong_producing_code_fails_before_model_build(frozen, changed):
    kwargs, calls, values, _ = frozen
    values[changed] = "M app.html" if changed == "status" else "f" * 40
    if changed == "producer":
        values["diff"] = b"web/js/app.js\0"
    with pytest.raises(ValueError):
        bootstrap.prepare(**kwargs)
    assert calls["normalizer"] == calls["publisher"] == 0


@pytest.mark.parametrize("changed_path,accepted", [("data/cache.json\0README.md\0", True),
                                                   ("web/js/app.js\0", False)])
def test_later_data_only_head_can_reuse_equivalent_producing_code(frozen, changed_path, accepted):
    kwargs, calls, values, _ = frozen
    values["producer"] = "d" * 40
    values["diff"] = changed_path.encode()
    if accepted:
        report = bootstrap.prepare(**kwargs)
        assert report["inputs"]["sourceRevision"] == REVISION and calls["normalizer"] == 1
    else:
        with pytest.raises(ValueError, match="different producing code"):
            bootstrap.prepare(**kwargs)
        assert calls["normalizer"] == 0
    assert calls["publisher"] == calls["remoteHead"] == 0


def test_explicit_publication_saves_only_matching_public_reference_and_complete_proof(frozen):
    kwargs, calls, _, _ = frozen
    report = bootstrap.prepare(**kwargs)
    result = bootstrap.publish_prepared(Path(report["output"]) / "bootstrap-rankings.json", inputs=report["inputs"])
    assert result["published"] and calls["publisher"] == 1 and calls["remoteHead"] == 2
    directory = Path(result["output"])
    assert {path.name for path in directory.iterdir()} == {
        "ranking-production-reference.json", "ranking-deployment-verification.json",
    }
    proof = json.loads((directory / "ranking-deployment-verification.json").read_bytes())
    assert proof["verified"] and proof["reference"] == result["reference"]
    assert proof["filesVerified"] == proof["filesExpected"] == 2
    assert proof["bytesVerified"] == proof["bytesExpected"] == 4
    assert "sourceManifest" not in proof and "sourceSnapshot" not in proof


def test_superseded_revision_and_partial_verification_cannot_produce_publication_metadata(frozen, monkeypatch):
    kwargs, calls, values, _ = frozen
    report = bootstrap.prepare(**kwargs)
    path = Path(report["output"]) / "bootstrap-rankings.json"
    monkeypatch.setenv("GITHUB_SHA", "f" * 40)
    with pytest.raises(ValueError, match="workflow revision"):
        bootstrap.publish_prepared(path, inputs=report["inputs"])
    assert calls["publisher"] == 0
    monkeypatch.delenv("GITHUB_SHA")
    with pytest.raises(ValueError, match="completely verified"):
        bootstrap.publish_prepared(path, inputs=report["inputs"], verifier=lambda release: {
            "filesVerified": 1, "bytesVerified": 2,
        })
    assert calls["publisher"] == 1 and not (Path(report["output"]) / "publication").exists()


def test_default_cli_does_not_publish(frozen, monkeypatch, capsys):
    kwargs, calls, _, _ = frozen
    argv = ["bootstrap-cutover-rankings"]
    for name, value in kwargs.items():
        argv.extend(["--" + name.replace("_", "-"), str(value)])
    monkeypatch.setattr(sys, "argv", argv)
    bootstrap.main()
    assert json.loads(capsys.readouterr().out)["published"] is False and calls["publisher"] == 0


def test_manual_workflow_keeps_publishing_independent_and_exposes_only_public_metadata():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/cloudflare-cutover-rankings.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["group"] == "refresh-and-deploy-pages"
    job = workflow["jobs"]["publish"]
    assert "default_branch" in job["if"] and "github.sha == inputs.revision" in job["if"]
    assert "WTARG_CLOUDFLARE_ENABLED" not in job["if"]
    publishing = [step for step in job["steps"] if "CLOUDFLARE_API_TOKEN" in step.get("env", {})]
    assert len(publishing) == 1 and "--publish" in publishing[0]["run"]
    assert "secrets.CLOUDFLARE_PAGES_API_TOKEN" in publishing[0]["env"]["CLOUDFLARE_API_TOKEN"]
    artifact = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert artifact["with"]["path"].splitlines() == [
        "cloudflare/.local/bootstrap-run/publication/ranking-production-reference.json",
        "cloudflare/.local/bootstrap-run/publication/ranking-deployment-verification.json",
    ]
    assert "WTARG_COLLECTOR_TOKEN" not in path.read_text() and "schedule:" not in path.read_text()
