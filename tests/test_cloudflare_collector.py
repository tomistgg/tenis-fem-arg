"""Collector checkpoints, fencing, normalized deltas and singles WTN recovery are integrity boundaries."""

import base64
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, call

import pytest
import requests

from canonical_data import RANKING_FILENAMES, PlayerIdentityIndex
from cloudflare import collector_delta as delta
from cloudflare import collector_runner as runner
from cloudflare import provider_pacing as pacing
from cloudflare import source_checkpoint as checkpoint
from cloudflare import tournament_strength_backfill
from cloudflare import wtn_recovery as wtn
from cloudflare.assess_import import ROOT, json_text
from cloudflare.collector_client import (
    CollectorClient,
    CollectorError,
    CollectorTransportError,
    Heartbeat,
    LeaseLost,
    fetch_source_blob,
)
from cloudflare.import_rankings import prepare_rankings

STAMP = "2026-11-14T02:22:42+00:00"
REVISION = "a" * 40
PLAYER = "800123"
PROFILE = f"https://www.itftennis.com/en/players/example/{PLAYER}/arg/wt/s/overview/"
STORAGE = {"databaseBytes": 1000000, "limitBytes": 400000000,
           "recoveryReserveBytes": 33554432, "availableBytes": 365445568}


@pytest.fixture
def small_sources(tmp_path, monkeypatch):
    data = tmp_path / "source"
    data.mkdir()
    (data / "history.csv").write_bytes(b'week,id,points,name\r\n2026-11-09,1,,"Name, original"\r\n')
    (data / "settings.json").write_bytes(b'\xef\xbb\xbf{"null":null,"name":"caf\xc3\xa9"}\r\n')
    monkeypatch.setattr(checkpoint, "source_names", lambda: {"history.csv", "settings.json"})
    manifest, blobs = checkpoint.checkpoint_sources(data, REVISION, normalized_at=STAMP, captured_at=STAMP)
    return data, manifest, blobs


def test_wta_draw_coverage_records_only_valid_source_observations(tmp_path):
    log = tmp_path / "collector.log"
    log.write_text(
        "INFO wtarg.draws: WTA draw source 1072/2026 2026-12-14 QS cloudflare 2026-12-12T09:00:00+00:00\n"
        "INFO wtarg.draws: WTA draw source 1072/2026 2026-12-14 MDD pdf 2026-12-13T09:00:00+00:00\n"
        "INFO wtarg.draws: WTA draw source 1072/2026 2026-12-14 QS pdf 2026-12-12T09:10:00+00:00 draw-size\n"
        "INFO wtarg.draws: WTA draw source 1118/2026 2026-11-30 MDS pdf 2026-12-21T19:03:12+00:00 wtn-roster\n"
        "WARNING WTA draw source invalid private diagnostic\n",
        encoding="utf-8",
    )
    assert runner.read_wta_draw_sources(log) == [
        {"edition": "1072/2026", "start_date": "2026-12-14", "draw": "MDD", "source": "pdf",
         "observed_at": "2026-12-13T09:00:00+00:00"},
        {"edition": "1072/2026", "start_date": "2026-12-14", "draw": "QS", "source": "cloudflare",
         "observed_at": "2026-12-12T09:00:00+00:00"},
        {"edition": "1072/2026", "start_date": "2026-12-14", "draw": "QS", "source": "pdf",
         "observed_at": "2026-12-12T09:10:00+00:00", "purpose": "draw-size"},
        {"edition": "1118/2026", "start_date": "2026-11-30", "draw": "MDS", "source": "pdf",
         "observed_at": "2026-12-21T19:03:12+00:00", "purpose": "wtn-roster"},
    ]


def test_source_checkpoint_retains_every_byte_and_reuses_unchanged_blobs(small_sources, tmp_path):
    data, manifest, blobs = small_sources
    checkpoint.unpack_sources(manifest, tmp_path / "restored", blobs.__getitem__)
    assert {path.name: path.read_bytes() for path in data.iterdir()} == {
        path.name: path.read_bytes() for path in (tmp_path / "restored").iterdir()
    }
    repeated, changes = checkpoint.checkpoint_sources(data, REVISION, previous=manifest,
                                                     normalized_at=STAMP, captured_at=STAMP)
    assert repeated == manifest and changes == {}
    (data / "settings.json").write_text('{"updated":true}', encoding="utf-8")
    updated, changes = checkpoint.checkpoint_sources(data, REVISION, previous=manifest,
                                                    normalized_at=STAMP, captured_at=STAMP)
    assert updated["files"][0] == manifest["files"][0]
    assert len(changes) == 1 and updated["sourceVersion"] != manifest["sourceVersion"]


def test_source_checkpoint_rejects_corruption_inventory_escape_and_zip_bombs(small_sources, tmp_path):
    _, manifest, blobs = small_sources
    changed = json.loads(json.dumps(manifest))
    changed["files"][0]["name"] = "../private.json"
    with pytest.raises(ValueError, match="filename"):
        checkpoint.unpack_sources(changed, tmp_path / "escape", blobs.__getitem__)
    assert not (tmp_path / "escape").exists()
    corrupt = dict(blobs)
    key = next(iter(corrupt))
    corrupt[key] = {**corrupt[key], "base64": base64.b64encode(b"corrupt").decode()}
    with pytest.raises(ValueError, match="checksum"):
        checkpoint.unpack_sources(manifest, tmp_path / "corrupt", corrupt.__getitem__)
    changed = json.loads(json.dumps(manifest))
    item = changed["files"][0]
    item["rawBytes"], item["rawSha256"] = 1, checkpoint.digest(b"x")
    changed["totalRawBytes"] = sum(item["rawBytes"] for item in changed["files"])
    raw_index = [{"name": item["name"], "bytes": item["rawBytes"], "sha256": item["rawSha256"]}
                 for item in changed["files"]]
    changed["sourceVersion"] = checkpoint.digest(json_text(raw_index).encode())
    with pytest.raises(ValueError, match="decompression"):
        checkpoint.unpack_sources(changed, tmp_path / "bomb", blobs.__getitem__)


class Response:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status
        self.ok = 200 <= status < 300

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def iter_content(self, size):
        yield json.dumps(self.body).encode()


def test_client_keeps_secret_out_of_public_reads_and_fences_private_mutations():
    calls = []

    def requester(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return Response({"ok": True})

    client = CollectorClient("https://example.workers.dev", "s" * 40, requester=requester)
    with pytest.raises(LeaseLost):
        client.call("POST", "/part", {})
    client.job_id, client.lease_token = "job", "private-lease"
    client.call("POST", "/part", {"jobId": "wrong", "text": "saved"})
    assert json.loads(calls[0][2]["data"])["jobId"] == "job"
    assert calls[0][2]["headers"]["Authorization"] == "Bearer " + "s" * 40
    assert calls[0][2]["allow_redirects"] is False
    client.call("GET", "/wtarg/v1/manifest", public=True)
    assert "Authorization" not in calls[-1][2]["headers"]
    assert calls[-1][1] == "https://example.workers.dev/wtarg/v1/manifest"
    with pytest.raises(ValueError):
        client.call("GET", "/source", public=True)


def test_pacing_recovers_from_one_timeout_and_waits_for_an_explicit_grant():
    responses = iter([requests.ReadTimeout(), Response({"waitMs": 12000}), Response({"granted": True})])
    calls, waits = [], []

    def requester(method, url, **kwargs):
        calls.append((method, url, json.loads(kwargs["data"])))
        response = next(responses)
        if isinstance(response, requests.ReadTimeout):
            raise response
        return response

    client = CollectorClient("https://example.workers.dev", "s" * 40, requester=requester)
    client.job_id, client.lease_token = "job", "private-lease"
    client.pace("itf", "browser", sleeper=waits.append)
    assert waits == [1, 12]
    assert calls == [("POST", "https://example.workers.dev/wtarg/internal/v1/pace", {
        "provider": "itf", "kind": "browser", "jobId": "job", "leaseToken": "private-lease",
    })] * 3


def test_source_blob_download_recovers_from_transport_failures():
    checksum = "a" * 64
    blob = {"sha256": checksum}
    requester = Mock(side_effect=[requests.ConnectionError(), requests.ReadTimeout(), Response(blob)])
    client = CollectorClient("https://example.workers.dev", "s" * 40, requester=requester)
    sleeper = Mock()

    assert fetch_source_blob(client, checksum, sleeper=sleeper) == blob

    assert sleeper.call_args_list == [call(1), call(2)]
    assert [request.args for request in requester.call_args_list] == [
        ("GET", "https://example.workers.dev/wtarg/internal/v1/source/blobs/" + checksum),
    ] * 3


@pytest.mark.parametrize(("response", "error", "reason", "attempts"), [
    (requests.ConnectionError(), CollectorTransportError, "could not reach Cloudflare", 3),
    (Response({"error": "Forbidden"}, 403), LeaseLost, "HTTP 403", 1),
])
def test_source_blob_download_stops_on_persistent_or_authorization_failure(response, error, reason, attempts):
    requester = Mock(side_effect=[response] * attempts)
    client = CollectorClient("https://example.workers.dev", "s" * 40, requester=requester)
    sleeper = Mock()

    with pytest.raises(error, match=reason):
        fetch_source_blob(client, "a" * 64, sleeper=sleeper)

    assert requester.call_count == attempts
    assert sleeper.call_count == attempts - 1


def test_heartbeat_failure_prevents_continued_provider_work():
    class Client:
        calls = 0

        def heartbeat(self, *args):
            self.calls += 1
            if self.calls > 1:
                raise CollectorError("unavailable")

    heartbeat = Heartbeat(Client(), interval=0.001).start()
    try:
        assert heartbeat.lost.wait(1)
        with pytest.raises(LeaseLost, match="heartbeat was lost.*unavailable"):
            heartbeat.check()
    finally:
        heartbeat.close()


@pytest.mark.parametrize(("http_status", "detail", "exception_type", "reason"), [
    (409, "Canonical batch conflicted with the current rows or collector lease.", CollectorError, "batch conflicted"),
    (409, "Canonical batch conflicted with saved rows.", CollectorError, "conflicted with saved rows"),
    (409, "Collector lease expired or changed.", LeaseLost, "lease expired"),
    (429, "The collector's daily write reserve is exhausted; saved data was kept.", CollectorError, "write reserve"),
    (503, "unexpected response with token=do-not-log", CollectorError, "HTTP 503"),
])
def test_worker_failures_report_the_operation_and_only_known_safe_details(http_status, detail, exception_type, reason):
    client = CollectorClient("https://example.workers.dev", "s" * 40,
                             requester=lambda *args, **kwargs: Response({"error": detail}, http_status))
    client.job_id, client.lease_token = "job", "private-lease"
    with pytest.raises(exception_type, match=reason) as failure:
        client.call("POST", "/delta")
    assert type(failure.value) is exception_type
    assert f"POST /delta failed (HTTP {http_status})" in str(failure.value)
    assert "private-lease" not in str(failure.value) and "do-not-log" not in str(failure.value)


def test_refused_preflight_retains_only_the_write_reservation():
    reservation = {"normalizedBatches": 18, "sourceUploads": 2, "publicUploads": 4, "releaseMetadata": 20}
    response = Response({"writeReservation": {**reservation, "unexpected": "private"}}, 429)
    client = CollectorClient("https://example.workers.dev", "s" * 40, requester=lambda *args, **kwargs: response)
    client.job_id, client.lease_token = "job", "private-lease"
    with pytest.raises(CollectorError, match="HTTP 429") as failure:
        client.call("POST", "/preflight")
    assert failure.value.write_reservation == reservation


def test_failed_workflow_logs_safe_phase_and_error_without_printing_private_report(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["collector_runner"])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(runner, "collect", lambda **kwargs: {
        "status": "failed", "published": False, "error": "private provider detail",
        "failure_phase": "apply normalized changes", "failure_reason": "Cloudflare HTTP 409.",
        "job_id": "dd67b90e-8fdd-44da-93d6-0c7782fb8421",
    })
    with pytest.raises(SystemExit) as failure:
        runner.main()
    assert failure.value.code == 1
    output = capsys.readouterr().out
    assert "::error::Cloudflare collector could not apply normalized changes. Cloudflare HTTP 409." in output
    assert "Cloudflare Worker job dd67b90e-8fdd-44da-93d6-0c7782fb8421." in output
    assert "private provider detail" not in output


def positive(value="11.2", day="2026-11-13"):
    return {"name": "Example", "country": "ARG", "wtn": value, "source": "profile",
            "profile_url": PROFILE, "retrieved_at": day}


def test_negative_recovery_keeps_newer_positive_and_its_original_date():
    old_positive = positive()
    negative = {**positive("14.6", "2026-11-09"), "no_wtn_checked_at": "2026-11-14",
                "last_profile_url": PROFILE}
    merged = wtn.merge_observations({PLAYER: old_positive}, {PLAYER: negative})[PLAYER]
    assert merged["wtn"] == "11.2" and merged["retrieved_at"] == "2026-11-13"
    assert merged["no_wtn_checked_at"] == "2026-11-14"
    assert "observed_on" not in merged
    reverse = wtn.merge_observations({PLAYER: negative}, {PLAYER: old_positive})[PLAYER]
    assert reverse == merged


def test_negative_without_value_survives_and_doubles_profile_links_are_rejected():
    record = {"name": "Example", "no_wtn_checked_at": "2026-11-14", "last_profile_url": PROFILE}
    assert wtn.merge_observations({PLAYER: record})[PLAYER] == record
    invalid = {**record, "last_profile_url": PROFILE.replace("/wt/s/", "/wt/d/")}
    with pytest.raises(ValueError, match="profile link"):
        wtn.merge_observations({PLAYER: invalid})


def test_failed_old_wtn_does_not_starve_new_profile_uploads(tmp_path):
    path = tmp_path / "pending.json"
    other = "800124"
    older = positive(day="2026-11-01")
    newer = {**positive(), "profile_url": PROFILE.replace(PLAYER, other)}
    wtn.save_pending(path, {PLAYER: older, other: newer})
    calls = []

    class Client:
        def call(self, method, endpoint, payload):
            player_id = payload["observations"][0]["playerId"]
            calls.append(player_id)
            if player_id == PLAYER:
                raise CollectorError("old checkpoint rejected", status=400)

    with pytest.raises(CollectorError):
        wtn.upload_pending(Client(), path)
    assert calls == [other, PLAYER]
    assert wtn.load_pending(path) == {PLAYER: older}


def model(path: Path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        db.execute("INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at) VALUES(?,?,?,?)",
                   ("wta:1", "Example", "example", STAMP))
        db.commit()


def test_normalized_delta_sends_full_default_rows_and_retains_permanent_deletions(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    shutil.copy2(before, after)
    with closing(sqlite3.connect(after)) as db:
        db.execute("UPDATE wtarg_players SET display_name='Updated'")
        db.commit()
    operations = list(delta.delta_operations(before, after))
    assert len(operations) == 1 and operations[0]["key"] == {"player_key": "wta:1"}
    assert operations[0]["before"]["profile_json"] == "{}"
    assert operations[0]["before"]["dob"] is None
    report = delta.write_delta_plan(before, after, tmp_path / "plan.json")
    assert report["operations"] == 1
    with closing(sqlite3.connect(after)) as db:
        db.execute("DELETE FROM wtarg_players")
        db.commit()
    assert list(delta.delta_operations(before, after)) == []


def test_reappearing_tournament_source_keeps_the_retained_row_for_rollback(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    shutil.copy2(before, after)
    source_key, stable = "wta:808:2025", "wta:808:2025:wta-finals-riyadh"
    renamed = "wta:808:2025:wta-finals-riyadh-presented-by-pif"
    with closing(sqlite3.connect(after)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("INSERT INTO wtarg_tournaments(tournament_key,source,source_id,season,name,start_date,updated_at) "
                   "VALUES(?,'wta','808',2025,'WTA Finals Riyadh presented by PIF','2025-11-01',?)", (renamed, STAMP))
        db.execute("INSERT INTO wtarg_tournament_sources(source,source_event_key,tournament_key) VALUES('wta',?,?)",
                   (source_key, renamed))
        following = {**dict(db.execute("SELECT * FROM wtarg_tournament_sources").fetchone()), "tournament_key": stable}
        tournament = dict(db.execute("SELECT * FROM wtarg_tournaments").fetchone())
    retained = {**following, "payload_json": '{"records":[{"name":"WTA Finals"}]}', "updated_at": STAMP}
    old_tournament = {**tournament, "tournament_key": stable, "name": "WTA Finals Riyadh", "start_date": "2025-10-27"}

    class Client:
        def call(self, method, path, body):
            assert (method, path, body) == ("POST", "/tournament-source-baselines", {"keys": [("wta", source_key)]})
            return {"rows": [retained], "tournaments": [old_tournament]}

    baselines = runner.read_tournament_source_baselines(Client(), before, after)
    with pytest.raises(ValueError, match="conflicts with its planned edition"):
        runner.restore_tournament_source_baselines(
            before, after, [(retained, {**old_tournament, "start_date": "2025-10-20"})], None,
        )
    history = runner.restore_tournament_source_baselines(before, after, baselines, None)
    assert history["keys"] == {"wta:808:2025:2025-11-01": stable}
    runner.reconcile_tournament_history(after, history, before_model=before)
    target = tmp_path / "plan.json"
    delta.write_delta_plan(before, after, target)
    operations = [item for batch in json.loads(target.read_text(encoding="utf-8")) for item in batch]
    changed_tournament, source = operations
    assert changed_tournament["before"] == old_tournament
    assert changed_tournament["after"]["tournament_key"] == stable
    assert source["before"] == retained
    assert source["after"] == following


def test_tournament_delta_uses_exact_saved_before_images_for_changed_keys(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    for path in (before, after):
        model(path)
    with closing(sqlite3.connect(before)) as db, db:
        db.executemany("INSERT INTO wtarg_tournaments(tournament_key,source,name,updated_at) VALUES(?,'itf',?,?)",
                       [(key, "Before", STAMP) for key in ("current", "synced")])
        db.execute("UPDATE wtarg_tournaments SET source_id='old' WHERE tournament_key='synced'")
    with closing(sqlite3.connect(after)) as db, db:
        db.row_factory = sqlite3.Row
        keys = ["current", "new", "returning", "synced"]
        db.executemany("INSERT INTO wtarg_tournaments(tournament_key,source,name,updated_at) VALUES(?,'itf',?,?)",
                       [(key, "Collected", STAMP) for key in keys])
        db.execute("UPDATE wtarg_tournaments SET source_id='new' WHERE tournament_key='synced'")
        wanted = {row["tournament_key"]: dict(row) for row in db.execute("SELECT * FROM wtarg_tournaments")}
    saved = {
        "current": {**wanted["current"], "country": "ARG", "name": "Live"},
        "returning": {**wanted["returning"], "name": "Retained"},
        "synced": {**wanted["synced"], "updated_at": "different timestamp"},
    }

    class Client:
        def call(self, method, path, body):
            assert (method, path, body) == ("POST", "/tournament-source-baselines", {"tournamentKeys": keys})
            return {"tournaments": list(saved.values())}

    baselines = runner.read_tournament_baselines(Client(), before, after)
    target = tmp_path / "tournaments.json"
    delta.write_delta_plan(before, after, target, tournament_baselines=baselines)
    operations = json.loads(target.read_text(encoding="utf-8"))[0]
    assert {row["key"]["tournament_key"]: row["before"] for row in operations} == {
        "current": saved["current"], "new": None, "returning": saved["returning"],
    }
    assert [row["after"] for row in operations] == [wanted[key] for key in ("current", "new", "returning")]
    with pytest.raises(ValueError, match="conflicts with its planned edition"):
        delta.write_delta_plan(before, after, tmp_path / "conflict.json", tournament_baselines={
            **baselines, "returning": {**saved["returning"], "source": "wta"},
        })


def test_rejected_plan_counts_changes_across_tables_after_crossing_the_limit(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    shutil.copy2(before, after)
    with closing(sqlite3.connect(after)) as db, db:
        db.execute("UPDATE wtarg_players SET display_name='Updated'")
        db.execute("INSERT INTO wtarg_entry_changes(change_key,tournament_key,list_key,source,action,list_type,name) "
                   "VALUES ('change','event','list','itf','withdrawn','ALT','Player')")
    allowed = delta.write_delta_plan(before, after, tmp_path / "allowed.json")
    rejected = tmp_path / "rejected.json"
    with pytest.raises(delta.DeltaBudgetExceeded) as failure:
        delta.write_delta_plan(before, after, rejected, max_writes=1)
    plan = failure.value.plan
    assert plan["operationsByTable"] == {"wtarg_players": 1, "wtarg_entry_changes": 1}
    assert plan["estimatedWritesByTable"] == allowed["estimatedWritesByTable"]
    assert plan["estimatedWrites"] == allowed["estimatedWrites"] == sum(plan["estimatedWritesByTable"].values())
    assert not rejected.exists()


def test_normalized_metadata_only_change_does_not_mass_rewrite_rows(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    shutil.copy2(before, after)
    with closing(sqlite3.connect(after)) as db:
        db.execute("UPDATE wtarg_players SET updated_at='2026-11-15T00:00:00Z'")
        db.commit()
    assert list(delta.delta_operations(before, after)) == []


def test_stable_entry_keys_survive_reordering_and_legacy_slots_remain_compatible(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    shutil.copy2(before, after)
    for path, order in ((before, ("41", "42")), (after, ("42", "41"))):
        with closing(sqlite3.connect(path)) as db, db:
            for key in ("legacy", "stable"):
                db.executemany(
                    "INSERT INTO wtarg_entries(list_key,list_version,row_key,list_type,source_player_id,name) "
                    "VALUES (?,1,?,'ALT',?,?)",
                    [(key, f"row:{slot}", player, player) for slot, player in enumerate(order)],
                )
    with closing(sqlite3.connect(after)) as db, db:
        db.execute("INSERT INTO wtarg_entries(list_key,list_version,row_key,list_type,source_player_id,name) "
                   "VALUES ('new',1,'row:0','ALT','43','43')")
    assert delta.stabilize_entry_keys(before, after, ["stable"]) == ["new", "stable"]
    changes = list(delta.delta_operations(before, after))
    assert [row["key"]["list_key"] for row in changes] == ["legacy", "legacy", "new"]
    assert changes[-1]["key"]["row_key"].startswith("player:")


def test_legacy_entry_key_migration_fits_remaining_budget_and_preserves_real_changes(tmp_path):
    before, after, following = (tmp_path / f"{name}.sqlite" for name in ("before", "after", "following"))
    for path, order in ((before, ("41", "42")), (after, ("42", "41")), (following, ("41", "42"))):
        model(path)
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany(
                "INSERT INTO wtarg_entries(list_key,list_version,row_key,list_type,source_player_id,name) "
                "VALUES ('legacy',1,?,'ALT',?,?)",
                [(f"row:{slot}", player, player) for slot, player in enumerate(order)] + [("row:2", None, "No ID")],
            )
    baseline = delta.write_delta_plan(before, after, tmp_path / "baseline.json")
    assert baseline["operations"] == 2
    assert delta.migrate_legacy_entry_keys(before, after, baseline, [], daily_remaining=20) is None
    assert delta.migrate_legacy_entry_keys(before, after, baseline, []) == "legacy"
    replacement = list(delta.delta_operations(before, after))
    assert len(replacement) == 4
    assert sum(row["after"] is None for row in replacement) == 2
    assert all(row["key"]["row_key"] != "row:2" for row in replacement)

    reconstructed = tmp_path / "reconstructed.sqlite"
    shutil.copy2(following, reconstructed)
    delta.stabilize_entry_keys(reconstructed, following, ["legacy"])
    assert list(delta.delta_operations(after, following)) == []
    with closing(sqlite3.connect(following)) as db, db:
        db.execute("UPDATE wtarg_entries SET position_label='7' WHERE source_player_id='41'")
    corrected, = delta.delta_operations(after, following)
    assert corrected["before"]["source_player_id"] == "41"
    assert corrected["after"]["position_label"] == "7"


def test_optional_entry_key_migration_defers_to_ordinary_release_on_quota_refusal(tmp_path):
    class Client:
        def __init__(self):
            self.sources = []

        def call(self, method, path, body):
            assert (method, path) == ("POST", "/preflight")
            self.sources.append(body["sourceManifest"]["stableEntryLists"])
            if "legacy" in self.sources[-1]:
                raise CollectorError("Daily write reserve exhausted.", status=429,
                                     write_reservation={"normalizedBatches": 30})
            return {"approved": True}

    ordinary = {"path": str(tmp_path / "ordinary.json")}
    migrated = {"path": str(tmp_path / "migrated.json")}
    Path(ordinary["path"]).write_text('[[{"table":"wtarg_entry_lists"}]]', encoding="utf-8")
    Path(migrated["path"]).write_text('[[{"table":"wtarg_entries"}]]', encoding="utf-8")
    client = Client()
    source = {"stableEntryLists": ["stable"]}
    approval, batches, used = runner.preflight_release(client, {}, source, ordinary, ("legacy", migrated))
    assert approval == {"approved": True}
    assert client.sources == [["legacy", "stable"], ["stable"]]
    assert batches == [[{"table": "wtarg_entry_lists"}]]
    assert used is ordinary
    assert source["stableEntryLists"] == ["stable"]


def test_new_itf_roster_uses_one_summary_and_preserves_legacy_rows(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    legacy, compact = "w-itf-fra-2027-001", "w-itf-fra-2027-002"
    with closing(sqlite3.connect(before)) as db, db:
        db.execute("INSERT INTO wtarg_entry_lists(list_key,version,tournament_key,source) VALUES (?,1,'event','itf')",
                   (legacy,))
        db.execute("INSERT INTO wtarg_entries(list_key,list_version,row_key,list_type,name) "
                   "VALUES (?,1,'row:0','ALT','Legacy')", (legacy,))
    shutil.copy2(before, after)
    with closing(sqlite3.connect(after)) as db, db:
        db.executemany("INSERT INTO wtarg_entry_lists(list_key,version,tournament_key,source) VALUES (?,1,'event',?)",
                       [(compact, "itf"), ("different-wta-list", "wta")])
        db.executemany("INSERT INTO wtarg_entries(list_key,list_version,row_key,list_type,name,country) "
                       "VALUES (?,1,?,'ALT','Player',?)",
                       [(compact, f"row:{slot}", "FRA") for slot in range(150)] + [
                           (compact, "row:150", ""), ("different-wta-list", "row:0", "FRA"),
                       ])
        db.execute("INSERT INTO wtarg_entry_changes(change_key,tournament_key,list_key,source,action,list_type,name) "
                   "VALUES ('withdrawal','event',?,'itf','withdrawn','QUAL','Player')", (compact,))
    raw_after = tmp_path / "raw.sqlite"
    shutil.copy2(after, raw_after)
    legacy_plan = delta.write_delta_plan(before, after, tmp_path / "legacy-plan.json")

    assert delta.summarize_itf_entry_lists(before, after, []) == [compact]
    plan = delta.write_delta_plan(before, after, tmp_path / "summary-plan.json")
    assert plan["operationsByTable"] == {"wtarg_entry_lists": 2, "wtarg_entries": 1, "wtarg_entry_changes": 1}
    assert legacy_plan["estimatedWrites"] - plan["estimatedWrites"] == 151 * 7
    with closing(sqlite3.connect(after)) as db:
        assert {key for (key,) in db.execute("SELECT list_key FROM wtarg_entries")} == {legacy, "different-wta-list"}
        raw, = db.execute("SELECT payload_json FROM wtarg_entry_lists WHERE list_key=?", (compact,)).fetchone()
        assert json.loads(raw)["entrySummary"] == {"entryCount": 151, "hasArgOrUnknown": 1}

    fresh_before, fresh_after = tmp_path / "fresh-before.sqlite", tmp_path / "fresh-after.sqlite"
    shutil.copy2(raw_after, fresh_before)
    shutil.copy2(raw_after, fresh_after)
    with closing(sqlite3.connect(fresh_after)) as db, db:
        db.execute("UPDATE wtarg_entries SET country='fra',position_label='20' WHERE list_key=?", (compact,))
    assert delta.summarize_itf_entry_lists(fresh_before, fresh_after, [compact]) == [compact]
    change, = delta.delta_operations(fresh_before, fresh_after)
    assert change["table"] == "wtarg_entry_lists"
    assert change["before"]["payload_json"] == raw
    assert json.loads(change["after"]["payload_json"])["entrySummary"] == {"entryCount": 151, "hasArgOrUnknown": 0}

    shutil.copy2(raw_after, fresh_before)
    shutil.copy2(raw_after, fresh_after)
    with closing(sqlite3.connect(fresh_after)) as db, db:
        db.execute("DELETE FROM wtarg_entries WHERE list_key=?", (compact,))
        db.execute("DELETE FROM wtarg_entry_lists WHERE list_key=?", (compact,))
    assert delta.summarize_itf_entry_lists(fresh_before, fresh_after, [compact]) == []
    retirement, = delta.delta_operations(fresh_before, fresh_after)
    assert retirement["table"] == "wtarg_entry_lists" and retirement["after"] is None


def test_runtime_delta_keeps_withdrawals_but_omits_duplicate_checkpoint_baselines(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    shutil.copy2(before, after)
    with closing(sqlite3.connect(after)) as db, db:
        db.executemany(
            "INSERT INTO wtarg_entry_changes(change_key,tournament_key,list_key,source,action,list_type,name) "
            "VALUES (?,'event','list','itf',?,'ALT','Player')",
            [("last-seen", "baseline"), ("confirmed", "withdrawn")],
        )
    target = tmp_path / "delta.json"
    report = delta.write_delta_plan(before, after, target, checkpoint_entry_baselines=True)
    assert report["operationsByTable"] == {"wtarg_entry_changes": 1}
    assert json.loads(target.read_text(encoding="utf-8"))[0][0]["after"]["action"] == "withdrawn"
    assert len(list(delta.delta_operations(before, after))) == 2


def test_disabled_runner_preserves_recovered_wtn_without_calling_service(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.delenv("WTARG_COLLECTOR_ENABLED", raising=False)
    recovery = tmp_path / "recovered.json"
    wtn.save_pending(recovery, {PLAYER: positive()})
    result = runner.collect(recovery_status=recovery)
    assert result["status"] == "failed" and not result["claimed"]
    assert result["pending_wtn_observations"][PLAYER]["wtn"] == positive()["wtn"]
    assert result["pending_wtn_observations"][PLAYER]["retrieved_at"] == positive()["retrieved_at"]
    assert runner.SUMMARY.exists() and runner.EMAIL.exists()


def test_provider_pacing_is_opt_in_and_covers_actual_sends_and_backoff(monkeypatch):
    original = requests.sessions.Session.send
    monkeypatch.delenv("WTARG_CLOUDFLARE_PACING", raising=False)
    pacing.install_request_pacing()
    assert requests.sessions.Session.send is original
    calls, feedback = [], []

    def send(session, request, **kwargs):
        response = requests.Response()
        response.status_code = 429 if "limited" in request.url else 200
        response._content = b'{"saved":true}'
        return response

    monkeypatch.setattr(requests.sessions.Session, "send", send)
    monkeypatch.setenv("WTARG_CLOUDFLARE_PACING", "1")
    monkeypatch.setattr(pacing, "wait_for_provider", lambda *args: calls.append(args))
    monkeypatch.setattr(pacing, "report_provider_backoff", lambda provider: feedback.append(provider))
    pacing.install_request_pacing()
    with requests.Session() as session:
        for url in ("https://api.wtatennis.com/tennis/limited", PROFILE,
                    "https://example.workers.dev/wtarg/internal/v1/pace"):
            session.send(requests.Request("GET", url).prepare())
    assert calls == [("wta", "api"), ("itf", "profile")]
    assert feedback == ["wta"]


def test_scheduled_run_catches_up_on_an_overdue_full_refresh_and_uses_draws_between_runs(monkeypatch):
    clock = Mock()
    monkeypatch.setattr(runner, "time", clock)
    clock.time.return_value = datetime.fromisoformat("2026-12-26T23:39:17+00:00").timestamp()
    next_full = int((clock.time() + 7200) * 1000)
    client = Mock()
    client.claim.side_effect = [
        {"jobId": "full", "nextCollectionAt": next_full},
        {"jobId": None, "nextCollectionAt": next_full},
        {"jobId": "draws", "nextCollectionAt": next_full},
    ]

    lease, job = runner.claim_collection(client, "auto", website_only=False, retry_points_coverage=False)
    assert (lease["jobId"], job) == ("full", "full")
    clock.time.return_value += 1800
    lease, job = runner.claim_collection(client, "auto", website_only=False, retry_points_coverage=False)
    assert (lease["jobId"], job) == ("draws", "draws")
    assert client.claim.call_args_list == [call(), call(), call(itf_only=True)]
    clock.sleep.assert_not_called()


@pytest.mark.parametrize("state,ranking_week,should_retry", [
    ({"audited": {"2026-12-28": "checksum"}}, None, False),
    ({"manualRefreshAttempt": ["2026-12-28", "2026-12-28"]}, None, False),
    ({}, "2026-12-21", False),
    ({}, "2026-12-28", True),
])
def test_monday_retry_checks_the_audit_before_claiming(tmp_path, monkeypatch, state, ranking_week, should_retry):
    from cloudflare import points_publication

    monkeypatch.setattr(runner, "utc_now", lambda: datetime.fromisoformat("2026-12-28T12:00:00+00:00"))
    monkeypatch.setenv("WTARG_COLLECTOR_ENABLED", "1")
    monkeypatch.setattr(runner, "PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "source_revision", lambda: REVISION)
    monkeypatch.setattr(runner, "cleanup", lambda *args, **kwargs: {})
    client = Mock(origin="http://localhost:8766")
    client.call.return_value = {"manifest": {"rankingAssets": {"accepted": True}}}
    client.claim.return_value = {"jobId": None}
    saved = {"pending": [], "audited": {}, **state}
    monkeypatch.setattr(points_publication, "read_points_assets",
                        lambda reference, names: {"points-state.json": json.dumps(saved).encode()})
    ranking = Mock(return_value=(ranking_week, []))
    monkeypatch.setattr(points_publication, "published_ranking", ranking)

    result = runner.collect(client=client, retry_monday_points=True)

    assert result["status"] == "skipped" and not result["notification_needed"]
    client.call.assert_called_once_with("GET", "/source")
    if ranking_week:
        ranking.assert_called_once_with(client, date(2026, 12, 28))
    else:
        ranking.assert_not_called()
    if should_retry:
        client.claim.assert_called_once_with(itf_only=True)
    else:
        client.claim.assert_not_called()


@pytest.mark.parametrize("repair_keys,publication_failure,cleanup_fails,scheduled_job,identity_only", [
    (None, None, False, None, False), (None, "preflight", False, None, False), (None, None, True, None, False),
    (None, "ranking", False, None, False), (None, "planning", False, None, False), ([], None, False, None, False),
    (None, None, False, "draws", False), (None, None, False, "history", False), (None, None, False, None, True),
    (None, None, False, "retry-points", False), (None, None, False, "monday-points", False),
    (None, None, False, "calendar", False),
])
@pytest.mark.parametrize("outcome", ["success", "degraded"])
def test_runner_publishes_only_after_bounded_deltas_checkpoint_and_parts(
    small_sources, tmp_path, monkeypatch, repair_keys, publication_failure, cleanup_fails, scheduled_job, identity_only,
    outcome,
):
    _, source, blobs = small_sources
    source["gitIdentityHash"] = "f" * 64
    catching_up = scheduled_job in {"draws", "history"}
    silent_repair = scheduled_job == "calendar"
    monday_retry = scheduled_job == "monday-points"
    retrying_points = scheduled_job == "retry-points" or monday_retry
    unchanged_sources = catching_up or retrying_points
    source["matchHistorySince"] = "2026-11-07T01:22:42+00:00" if catching_up else "2026-11-14T01:22:42+00:00"
    retry_event = {"startDate": "2026-10-19", "endDate": "2026-10-25", "title": "Saved Event",
                   "country": "ARG", "level": "WTA 125", "surface": "Clay", "inOutdoor": "Outdoor"}
    if scheduled_job == "history":
        source[runner.RETRIES_CHECKPOINT_KEY] = {"wta": {"1166/2026": retry_event}}
    started = "2026-11-16T12:00:00+00:00" if monday_retry else "2026-11-14T03:22:42+00:00"
    monkeypatch.setattr(runner, "utc_now", lambda: datetime.fromisoformat(started))
    if monday_retry:
        source["rankingAssets"] = {"schemaVersion": 1, "bundleId": "e" * 64,
                                   "origin": "https://12345678.wtarg-ranking-files.pages.dev"}
        saved = {"pending": ["2026-11-16"], "audited": {}, "refreshAttempt": ["2026-11-16", "2026-11-16"]}
        monkeypatch.setattr("cloudflare.points_publication.read_points_assets",
                            lambda reference, names: {"points-state.json": json.dumps(saved).encode()})
    monkeypatch.setenv("WTARG_COLLECTOR_ENABLED", "1")
    monkeypatch.setattr(runner, "WORK_ROOT", tmp_path / "runs")
    monkeypatch.setattr(runner, "PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "source_revision", lambda: REVISION)
    monkeypatch.setattr(runner, "reviewed_identity_hash", lambda revision: "f" * 64)
    monkeypatch.setattr(runner, "checkout_authored", lambda *args: None)
    monkeypatch.setattr(runner, "overlay_authored", lambda *args: [])
    monkeypatch.setattr(runner, "restore_verified_profiles", lambda *args: None)
    draw_alias_calls = []
    alias_rendered = []
    changes_aliases = repair_keys is None and not identity_only and scheduled_job in {None, "draws"}

    def alias_audit(*args):
        draw_alias_calls.append(args)
        return {"checked": 1, "added": int(changes_aliases), "linked": 0, "missing_aliases": [],
                "unlinked": [], "unavailable": []}

    def render_new_site(data, site, instant, origin):
        if not retrying_points:
            assert (site.parent / "site").is_dir()
        assert not site.exists()
        site.mkdir()
        alias_rendered.append(site)

    monkeypatch.setattr("cloudflare.draw_aliases.audit_draw_aliases", alias_audit)
    directory = {"800565717": {"name": "Disha Behera", "country": "IND", "checked": "2026-11-14", "matches": {}}}
    monkeypatch.setattr("cloudflare.draw_aliases.review_wta_directory", lambda *args: directory)
    monkeypatch.setattr("cloudflare.build_website._render", render_new_site)
    points_calls = []
    if retrying_points:
        monkeypatch.setenv("WTARG_POINTS_ENABLED", "1")

        def prepare_points(*args, **kwargs):
            points_calls.append(kwargs)
            return {}, {"points_audits": [{"cutoff": "2026-11-09", "error": "Pending verification."}],
                        "points_warnings": ["Missing singles results."]}

        monkeypatch.setattr("cloudflare.points_publication.prepare_points", prepare_points)
    monkeypatch.setattr(runner, "runtime_ranking_archives", lambda *args: {})
    monkeypatch.setattr("cloudflare.import_catalog.legacy_calendar_positions", lambda *args: {})
    catalog_keys = {filename: {"slots": [], "next": 1}
                    for filename in ("calendar_snapshot.json", "tournament_draw_sizes.json")}
    monkeypatch.setattr("cloudflare.import_catalog.reconcile_catalog_row_keys", lambda *args: catalog_keys)
    patch_path = None
    if identity_only:
        patch_path = tmp_path / "reviewed.json"
        patch_path.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(runner, "identity_basis", lambda *args, **kwargs: {"rawSha256": "a" * 64})
        monkeypatch.setattr("cloudflare.identity_patch.apply_identity_patch",
                            lambda *args, **kwargs: {"added": 1, "merges": {}})
    metric_calls = []

    def apply_reviewed_metrics(*args):
        metric_calls.append(args)
        return {"ranking_scores": 0, "wtn_scores": 0}

    monkeypatch.setattr(tournament_strength_backfill, "apply_reviewed_metrics", apply_reviewed_metrics)

    def normalized(directory, output, *args, **kwargs):
        output.mkdir(parents=True)
        path = output / "model.sqlite"
        model(path)
        with closing(sqlite3.connect(path)) as db:
            db.execute("INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary) "
                       "VALUES('wta','1','wta:1',1)")
            if '"updated"' in (directory / "settings.json").read_text(encoding="utf-8-sig"):
                db.execute("UPDATE wtarg_players SET display_name='Updated'")
            db.commit()
        return path

    monkeypatch.setattr(runner, "normalized_model", normalized)
    if publication_failure == "planning":
        def limited_plan(*args, **kwargs):
            kwargs["max_writes"] = 1
            return delta.write_delta_plan(*args, **kwargs)

        monkeypatch.setattr(runner, "write_delta_plan", limited_plan)
    monkeypatch.setattr("html_generator.frontend_application_version", lambda: "b" * 64)
    resources = {"bootstrap": {"schemaVersion": 1, "applicationVersion": "b" * 64, "data": {}, "fragments": {}},
                 "identities": [], "history": [{"new": True}], "rankings-latest": {"p": [], "d": {}}}
    def read_resources(site):
        if changes_aliases:
            assert alias_rendered == [site]
        return resources

    monkeypatch.setattr(runner, "resources_from_site", read_resources)
    ranking_ref = {"schemaVersion": 1, "bundleId": "e" * 64,
                   "origin": "https://12345678.wtarg-ranking-files.pages.dev"}
    monkeypatch.setattr(runner, "build_ranking_assets", lambda *args, **kwargs: {"bundle_id": ranking_ref["bundleId"]})

    def publish_fixture(*args, **kwargs):
        if publication_failure == "ranking":
            raise ValueError("The immutable ranking deployment could not be verified")
        return ranking_ref

    class Client:
        origin = "http://127.0.0.1:8766"
        job_id, lease_token = "job", "lease"

        def __init__(self):
            self.calls = []
            self.current = {"releaseId": "c" * 64, "applicationVersion": "b" * 64, "resources": {}}
            self.committed = False

        def claim(self, **options):
            if identity_only or repair_keys == []:
                assert options == {"website_only": True}
            else:
                assert options == ({"itf_only": True} if unchanged_sources or silent_repair else {})
            return {"jobId": self.job_id, "leaseToken": self.lease_token, "baseSourceVersion": source["sourceVersion"],
                    "baseReleaseId": self.current["releaseId"], "repairing": False,
                    "paidPublication": identity_only,
                    "pointsEmailSupported": retrying_points, "identityEmailSupported": changes_aliases,
                    "wtnEmailSupported": silent_repair,
                    "entryDuplicateEmailSupported": not identity_only, "wtaDirectorySupported": True,
                    "wtaDirectoryCache": {}}

        def heartbeat(self, state, progress):
            return {}

        def call(self, method, path, body=None, **kwargs):
            self.calls.append((method, path, body))
            if path == "/gc":
                if self.committed and cleanup_fails:
                    raise CollectorError("Cleanup temporarily unavailable")
                return {"continuation": False, "complete": True, "deleted": 0}
            if path == "/storage":
                return STORAGE
            if path == "/write-budget":
                assert method == "GET"
                return {"utcDate": "2026-11-14", "limit": 80000, "reserved": 1234, "remaining": 78766}
            if path == "/preflight":
                expected_batches = 0 if unchanged_sources else 1
                assert body["deltaBudget"]["operations"] == body["deltaBudget"]["batches"] == expected_batches
                if publication_failure == "preflight":
                    raise CollectorError("Saved data kept; storage capacity exceeded.", status=507, write_reservation={
                        "normalizedBatches": 18, "sourceUploads": 2, "publicUploads": 4, "releaseMetadata": 20,
                    })
                return {"approved": True}
            if path == "/finish":
                return {"needsRollback": False}
            if path == "/source":
                return {"manifest": source, "wtnObservations": {}}
            if path.startswith("/source/blobs/") and method == "GET":
                return blobs[path.rsplit("/", 1)[1]]
            if path == "/wtarg/v1/manifest":
                return self.current
            if path == "/delta":
                assert len(body["operations"]) == 1
                assert body["operations"][0]["after"]["display_name"] == "Updated"
                return {"operationsHash": "d" * 64}
            if path == "/stage":
                assert body["expectedBatches"] == (0 if unchanged_sources else 1)
                assert body["deltaHashes"] == ([] if unchanged_sources else ["d" * 64])
                self.staged = body
            if path == "/commit":
                if retrying_points:
                    assert body["pointsEmail"]["cutoff"] == "2026-11-09"
                    assert "Missing singles results." in body["pointsEmail"]["body"]
                    assert "Pending verification." in body["pointsEmail"]["body"]
                elif scheduled_job == "history":
                    assert body["entryDuplicateEmail"] == "Duplicate players removed from W35 Santiago."
                elif changes_aliases:
                    assert body == {"outcome": outcome, "wtaDirectory": directory}
                else:
                    assert body == {"outcome": outcome}
                self.current = self.staged["manifest"]
                self.committed = True
                return {"pointsQueued": retrying_points and outcome == "success",
                        "entryDuplicatesQueued": scheduled_job == "history" and outcome == "success"}
            return {}

    def collect_fixture(work, client, heartbeat, **options):
        assert not retrying_points
        (work / "site").mkdir()
        if scheduled_job == "history":
            retries = work / runner.RETRIES_FILENAME
            assert runner.load_result_retries(retries) == source[runner.RETRIES_CHECKPOINT_KEY]
            runner._atomic_json(retries, {"wta": {"1167/2026": retry_event}})
        if catching_up:
            assert options == {"scheduled_itf_job": "history", "itf_history_start": "2026-11-02"}
        else:
            if silent_repair:
                assert options == {"scheduled_itf_job": "calendar"}
            elif identity_only:
                assert options == {"identity_only": True}
            else:
                assert options == ({"repair_keys": repair_keys} if repair_keys is not None
                                   else {"itf_history_start": "2026-11-09"})
            (work / "data/settings.json").write_text('{"updated":true}', encoding="utf-8")
        notices = [{"component": "entry-list", "operation": "remove duplicate players",
                    "message": "Duplicate players removed from W35 Santiago."}] if scheduled_job in {
                        "history", "calendar",
                    } else []
        return {"status": outcome, "started_at": STAMP, "finished_at": "2026-11-14T03:00:00+00:00", "issues": [],
                "notices": notices,
                "promotion": {"deploy_site_promoted": True}}

    client = Client()
    result = runner.collect(
        client=client, pipeline=collect_fixture, asset_publisher=publish_fixture, repair_keys=repair_keys,
        scheduled_itf_job=None if retrying_points else scheduled_job, identity_patch=patch_path,
        retry_points_coverage=scheduled_job == "retry-points", retry_monday_points=monday_retry,
        no_email=silent_repair,
    )
    paths = [path for method, path, body in client.calls]
    initial_calls = (["/source"] if monday_retry else []) + ["/gc", "/gc", "/storage"]
    assert paths[:len(initial_calls)] == initial_calls
    full_job = repair_keys is None and not unchanged_sources and not identity_only and not silent_repair
    assert len(metric_calls) == (1 if full_job or repair_keys == [] else 0)
    assert len(draw_alias_calls) == (1 if full_job or scheduled_job == "draws" else 0)
    if publication_failure:
        assert result["published"] is False and result["status"] == "failed"
        assert all(path not in paths for path in ("/delta", "/stage", "/part", "/commit", "/rollback"))
        assert client.current["releaseId"] == "c" * 64
        assert paths[-2:] == ["/finish", "/gc"]
        report = runner.EMAIL.read_text(encoding="utf-8")
        assert "78,766 of 80,000 writes" in report
        assert "Players (**" in report
        if publication_failure != "preflight":
            assert "/preflight" not in paths
        if publication_failure == "planning":
            assert "exceeds the **1-write local limit**" in report
            assert result["normalized_delta"]["estimatedWrites"] > result["normalized_delta"]["planningAllowance"]
        if publication_failure == "preflight":
            assert "44-write reservation" in report
            assert "would leave **78,722 writes**" in report
            assert "Public data uploads (**4 reserved writes**)" in report
        return
    assert result["published"] is True
    assert result["normalized_delta"]["planningAllowance"] == (80_000 if identity_only else 60_000)
    assert result["status"] == ("success" if retrying_points else "degraded" if cleanup_fails else outcome)
    assert paths.index("/preflight") < paths.index("/stage") < paths.index("/part")
    if unchanged_sources:
        assert "/delta" not in paths
    if catching_up:
        assert result["match_history_recovery"] is True
    if scheduled_job == "history":
        assert ("Duplicate players removed" in runner.EMAIL.read_text(encoding="utf-8")) == (outcome != "success")
    if not unchanged_sources:
        assert paths.index("/preflight") < paths.index("/delta") < paths.index("/stage")
    if retrying_points:
        assert points_calls == [{"restored": None, "refresh_provider_matches": True, "retry_coverage": True}]
        assert result["notification_needed"] == (outcome != "success")
        assert ("Missing singles results." in runner.EMAIL.read_text(encoding="utf-8")) == (outcome != "success")
    if changes_aliases:
        assert not result.get("identity_email_queued")
        assert "## Draw player aliases" not in runner.EMAIL.read_text(encoding="utf-8")
    assert paths.index("/part") < paths.index("/commit") < len(paths) - 1 and paths[-1] == "/gc"
    assert "/finish" not in paths
    assert "/rollback" not in paths
    assert bool(result.get("cleanup_warning")) == cleanup_fails
    accepted = client.staged["sourceManifest"]
    assert accepted["catalogRowKeys"] == catalog_keys
    if scheduled_job == "history":
        assert accepted[runner.RETRIES_CHECKPOINT_KEY] == {"wta": {"1167/2026": retry_event}}
    assert (accepted["sourceVersion"] == source["sourceVersion"]) == unchanged_sources
    expected_history_start = (STAMP if outcome == "success" and (full_job or catching_up)
                              else source["matchHistorySince"])
    assert accepted["matchHistorySince"] == expected_history_start
    if identity_only:
        assert accepted["identityPatchRevision"] == REVISION
        assert "authored_overlays" not in result


@pytest.mark.parametrize("capacity_ready", [True, False])
def test_nonpromotable_run_keeps_saved_release_and_does_not_invent_pending_rollback(
    small_sources, tmp_path, monkeypatch, capacity_ready,
):
    _, source, blobs = small_sources
    source["gitIdentityHash"] = "f" * 64
    source["matchHistorySince"] = STAMP
    monkeypatch.setattr(runner, "utc_now", lambda: datetime.fromisoformat("2026-11-14T03:22:42+00:00"))
    monkeypatch.setenv("WTARG_COLLECTOR_ENABLED", "1")
    monkeypatch.setenv("WTARG_COLLECTOR_TOKEN", "auth-token-test-fixture")
    for key, value in (("WORK_ROOT", tmp_path / "runs"), ("PENDING", tmp_path / "pending.json"),
                       ("SUMMARY", tmp_path / "summary.json"), ("EMAIL", tmp_path / "email.md")):
        monkeypatch.setattr(runner, key, value)
    monkeypatch.setattr(runner, "source_revision", lambda: REVISION)
    monkeypatch.setattr(runner, "reviewed_identity_hash", lambda revision: "f" * 64)
    monkeypatch.setattr(runner, "checkout_authored", lambda *args: None)
    monkeypatch.setattr(runner, "overlay_authored", lambda *args: [])
    monkeypatch.setattr(runner, "restore_verified_profiles", lambda *args: None)

    class Client:
        origin = "http://127.0.0.1:8766"
        job_id, lease_token = "job", "lease"

        def __init__(self):
            self.calls = []

        def claim(self):
            return {"jobId": self.job_id, "leaseToken": self.lease_token, "baseSourceVersion": source["sourceVersion"]}

        def heartbeat(self, *args):
            return {}

        def call(self, method, path, body=None, **kwargs):
            self.calls.append(path)
            if path == "/gc":
                return {"continuation": False, "complete": True, "deleted": 0}
            if path == "/storage":
                return STORAGE if capacity_ready else {**STORAGE, "databaseBytes": 390000000, "availableBytes": 0}
            if path == "/source":
                return {"manifest": source}
            if path.startswith("/source/blobs/"):
                return blobs[path.rsplit("/", 1)[1]]
            if path == "/finish":
                self.diagnostics = body["details"]
                return {"needsRollback": False}
            raise AssertionError(f"Unexpected API call: {path}")

    def failed_pipeline(work, *args, **kwargs):
        (work / "collector.log").write_text(
            "older logs " + "x" * 9000 + "\nValueError: malformed singles draw auth-token-test-fixture lease\n",
            encoding="utf-8",
        )
        return {"status": "partial", "finished_at": STAMP, "issues": [], "promotion": {"deploy_site_promoted": False}}

    client = Client()
    result = runner.collect(client=client, pipeline=failed_pipeline)
    assert result["status"] == ("partial" if capacity_ready else "failed") and result["published"] is False
    assert "/commit" not in client.calls and "/rollback" not in client.calls
    assert not result.get("rollback_pending")
    assert client.calls[-1] == "/gc"
    assert ("/source" in client.calls) == capacity_ready
    if capacity_ready:
        assert client.diagnostics["phase"] == "collect and validate provider data"
        assert client.diagnostics["collector_log_tail"] == "ValueError: malformed singles draw [redacted] [redacted]\n"
        assert "malformed singles draw" not in runner.SUMMARY.read_text(encoding="utf-8")
        assert "malformed singles draw" not in runner.EMAIL.read_text(encoding="utf-8")
    else:
        assert "collector_log_tail" not in client.diagnostics


def test_runtime_ranking_archive_uri_reconstructs_exact_nullable_week(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    identity = {"player_key": "wta:1", "display_name": "Example", "wta_id": "1", "country": "ARG"}
    (data / "player_aliases_wta_itf.json").write_text(json.dumps([identity]), encoding="utf-8")
    for index, name in enumerate(RANKING_FILENAMES):
        body = "week_date,id,rank,points,player,country,dob\n"
        if index == 3:
            body += "2026-11-09,1,001,,Example,ARG,\n"
        (data / name).write_text(body, encoding="utf-8")
    for name, value in (("tournament_snapshot.json", {}),
                        ("wta_ranking_refresh_status.json", {"requested_date": "2026-11-09"})):
        (data / name).write_text(json.dumps(value), encoding="utf-8")
    archives = prepare_rankings(data, PlayerIdentityIndex([identity]), tmp_path / "archives", STAMP)
    archived = archives["archive_index"][0]
    body = delta.resolve_checkpoint_ranking(data, "2026-11-09", archived["sha256"])
    assert body == (tmp_path / "archives" / archived["path"]).read_bytes()
    assert json.loads(body)["rows"][0][2] is None
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    shutil.copy2(before, after)
    with closing(sqlite3.connect(after)) as db:
        db.execute("INSERT INTO wtarg_ranking_weeks(series,week_date,status,content_hash,archive_path) "
                   "VALUES('wta_singles','2026-11-09','imported',?,?)", (archived["sha256"], archived["path"]))
        db.commit()
    mapping = delta.runtime_ranking_archives(before, after, {})
    assert mapping == {"2026-11-09": archived["sha256"]}
    with closing(sqlite3.connect(after)) as db:
        assert db.execute("SELECT archive_path FROM wtarg_ranking_weeks").fetchone()[0] == (
            "ranking-assets:wta_singles:2026-11-09:" + archived["sha256"]
        )


def test_pending_gm_job_completes_only_with_complete_metric_evidence(tmp_path):
    before, after = tmp_path / "before.sqlite", tmp_path / "after.sqlite"
    model(before)
    with closing(sqlite3.connect(before)) as db:
        db.execute("INSERT INTO wtarg_tournaments(tournament_key,source,name,updated_at) "
                   "VALUES('event','itf','Event',?)", (STAMP,))
        db.execute("INSERT INTO wtarg_jobs(job_key,source,kind,scope,tournament_key,discipline,draw_code,status) "
                   "VALUES('wtarg:wtn_gm:example','itf','wtn_gm','event','event','S','MDS','waiting')")
        db.commit()
    shutil.copy2(before, after)
    with closing(sqlite3.connect(after)) as db:
        db.execute("DELETE FROM wtarg_jobs")
        db.commit()
    assert list(delta.delta_operations(before, after)) == []
    with closing(sqlite3.connect(after)) as db:
        db.execute("INSERT INTO wtarg_tournament_metrics(tournament_key,draw_code,metric,version,status,value,"
                   "expected_count,covered_count,frozen,roster_hash,formula_version,computed_at) "
                   "VALUES('event','MDS','wtn_gm',1,'complete',12,1,1,1,'roster','v1','2026-11-14')")
        db.commit()
    operations = list(delta.delta_operations(before, after))
    job = next(item for item in operations if item["table"] == "wtarg_jobs")
    assert job["after"]["status"] == "complete" and job["after"]["lease_token"] is None
    assert job["after"]["last_success_at"] == "2026-11-14"
    assert [item["table"] for item in operations].index("wtarg_tournament_metrics") < [
        item["table"] for item in operations
    ].index("wtarg_jobs")


def test_official_world_tennis_checkpoint_recovery_preserves_profile_day(tmp_path, monkeypatch):
    import itf_wtn

    monkeypatch.setattr(itf_wtn, "madrid_today", lambda: date(2026, 11, 14))
    record = {**positive(), "profile_url": PROFILE.replace("www.itftennis.com", "www.world.tennis")}
    journal, cache = tmp_path / "journal.json", tmp_path / "cache.json"
    journal.write_text(json.dumps({PLAYER: record}), encoding="utf-8")
    assert itf_wtn.recover_profile_wtn_checkpoints(journal, cache) == 1
    recovered = json.loads(cache.read_bytes())[PLAYER]
    assert recovered["retrieved_at"] == "2026-11-13" and "observed_on" not in recovered
    assert recovered["wtn"] == "11.2"


def test_private_success_report_never_mutates_accepted_identities(tmp_path, monkeypatch):
    import generate_run_report

    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    identities = [{"player_key": "wta:1", "display_name": "Example", "wta_id": "1", "country": "ARG"}]
    header = ("matchId,date,tournamentId,winnerId,winnerName,winnerCountry,loserId,loserName,loserCountry,"
              "tournamentName,tournamentCategory,roundName,draw,result,surface\n")
    for directory in (before, after):
        (directory / "player_aliases_wta_itf.json").write_text(json.dumps(identities), encoding="utf-8")
        (directory / "wta_matches_arg.csv").write_text(header, encoding="utf-8")
    with (after / "wta_matches_arg.csv").open("a", encoding="utf-8") as handle:
        handle.write("M1,2026-11-09,10,1,Example,ARG,2,Other,FRA,Event,WTA 250,F,MAIN,6-2 6-2,Hard\n")
    original = (after / "player_aliases_wta_itf.json").read_bytes()

    def no_write(*args, **kwargs):
        raise AssertionError("Report attempted to change accepted identities")

    monkeypatch.setattr(generate_run_report, "sync_itf_players", no_write)
    monkeypatch.setattr(generate_run_report, "sync_wta_match_players", no_write)
    report = generate_run_report.compute_report(str(before), str(after), sync_identities=False)
    assert report["added_matches"]["wta_matches_arg.csv"]["count"] == 1
    assert (after / "player_aliases_wta_itf.json").read_bytes() == original


@pytest.mark.parametrize("with_details", [False, True])
def test_private_report_describes_failed_publication_after_successful_collection(tmp_path, monkeypatch, with_details):
    import generate_run_report

    email = tmp_path / "email.md"
    monkeypatch.setattr(runner, "EMAIL", email)
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    summary = {"status": "failed", "finished_at": STAMP, "published": False,
               "run_status": {"status": "success", "finished_at": STAMP},
               "error": "Cloudflare refused publication."}
    if with_details:
        (tmp_path / "before").mkdir()
        (tmp_path / "data").mkdir()
        summary["work_dir"] = str(tmp_path)
        monkeypatch.setattr(generate_run_report, "compute_report", lambda *args, **kwargs: {})

    runner.write_private_report(summary)

    body = email.read_text(encoding="utf-8")
    assert body.count("## Data publication") == 1
    assert "The latest published data stays available." in body
    assert "Cloudflare refused publication." in body
    assert "Review the technical details" in body
    assert "No action is required" not in body


def test_collector_omits_only_itf_changes_already_queued_by_worker(tmp_path, monkeypatch):
    before, after = tmp_path / "before", tmp_path / "data"
    before.mkdir()
    after.mkdir()
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    key = "w-itf-tun-2027-009"
    monastir = {"calendarKey": f"itf:{key}", "name": "W15 Monastir 7", "startDate": "2027-03-01", "column": "itf"}
    other = {"calendarKey": "WTA:100:2027", "name": "WTA Example", "startDate": "2027-03-08", "surface": "Clay"}
    (before / "calendar_snapshot.json").write_text(json.dumps([other]), encoding="utf-8")
    (after / "calendar_snapshot.json").write_text(json.dumps([other, monastir]), encoding="utf-8")
    client = Mock()
    client.call.return_value = {"events": [{"action": "added", "key": f"itf:{key}", "startDate": "2027-03-01"}]}
    summary = {"status": "success", "published": True, "finished_at": STAMP, "work_dir": str(tmp_path),
               "notification_needed": False}
    runner.write_private_report(summary, client)
    client.call.assert_called_once_with("GET", "/update-email")
    assert not summary["notification_needed"]

    mixed = [monastir, {**other, "surface": "Hard"}]
    (after / "calendar_snapshot.json").write_text(json.dumps(mixed), encoding="utf-8")
    runner.write_private_report(summary, client)
    assert summary["notification_needed"]
    body = runner.EMAIL.read_text(encoding="utf-8")
    assert "WTA Example" in body
    assert "Monastir" not in body

    client.call.side_effect = CollectorError("unavailable")
    runner.write_private_report(summary, client)
    assert "Monastir" in runner.EMAIL.read_text(encoding="utf-8")


def test_worker_draw_failure_suppresses_only_the_matching_collector_warning(tmp_path, monkeypatch):
    before, after = tmp_path / "before", tmp_path / "data"
    before.mkdir()
    after.mkdir()
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    key = "w-itf-arg-2026-100"
    block = {"endpoint": "itf", "tournament_id": "100", "tournament_name": "W15 Example",
             "code": "QS", "week_number": "0"}
    (after / "itf_blocked_responses.json").write_text(json.dumps([block]), encoding="utf-8")
    issue = {"component": "itf-loader", "operation": "fetch drawsheet", "severity": "degraded",
             "message": "drawsheet blocked after throttled retry with no cached fallback",
             "context": {"tournament_id": "100", "classification": "Q", "week_number": 0}}
    summary = {"status": "degraded", "published": True, "finished_at": STAMP, "work_dir": str(tmp_path),
               "notification_needed": True, "run_status": {
                   "status": "degraded", "started_at": "2026-11-14T02:00:00Z", "finished_at": STAMP,
                   "issues": [issue],
               }}
    alert = {"action": "itf-draw-failure", "key": key, "tournament_id": "100", "type": "QS", "week_number": 0,
             "observed_at": "2026-11-14T01:40:00Z", "blocked": True}
    client = Mock()
    client.call.return_value = {"events": [alert]}
    runner.write_private_report(summary, client)
    assert not summary["notification_needed"]
    assert summary["status"] == "degraded"
    assert summary["run_status"]["issues"] == [issue]
    assert runner.EMAIL.read_text(encoding="utf-8").rstrip().endswith("None detected.")

    other = {**issue, "component": "wta-draws", "operation": "fetch published draw", "message": "WTA unavailable"}
    summary["run_status"]["issues"].append(other)
    (after / "itf_blocked_responses.json").write_text(json.dumps([block, {**block, "week_number": "2"}]),
                                                       encoding="utf-8")
    (after / "draw_fetch_errors.json").write_text(json.dumps([
        {"key": key, "name": "W15 Example", "startDate": "2026-11-09", "drawTypes": ["MDS", "QS"],
         "reason": "MD and QS are empty"},
    ]), encoding="utf-8")
    runner.write_private_report(summary, client)
    body = runner.EMAIL.read_text(encoding="utf-8")
    assert summary["notification_needed"]
    assert "WTA unavailable" in body
    assert "weeks: 2" in body
    assert "MD is empty" in body
    assert "MD and QS are empty" not in body
    assert issue["message"] not in body

    for changed in ({"observed_at": "2026-11-13T23:59:00Z"}, {"type": "MDS"}, {"blocked": False}):
        client.call.return_value = {"events": [{**alert, **changed}]}
        runner.write_private_report(summary, client)
        assert issue["message"] in runner.EMAIL.read_text(encoding="utf-8")
    client.call.side_effect = CollectorError("unavailable")
    runner.write_private_report(summary, client)
    assert issue["message"] in runner.EMAIL.read_text(encoding="utf-8")


def test_confirmed_wta_failures_and_singles_wtn_leave_only_uncovered_warnings(tmp_path, monkeypatch):
    (tmp_path / "before").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    key = "https://www.wtatennis.com/tournaments/10/example/2026/player-list"
    wta = {"component": "wta-draws", "operation": "fetch published draw", "severity": "degraded",
           "message": "WTA unavailable", "context": {"tournament_key": key, "draw_types": ["MDS", "QS"]}}
    player = {"name": "Ana Dos", "draw": "QS", "tournament": key, "reason": "Blocked profile"}
    wtn_issue = {"component": "itf-wtn", "severity": "degraded", "message": "WTN unavailable",
                 "context": {"players": [player, {**player, "draw": "MDD", "name": "Doubles Only"}]}}
    state = {"status": "degraded", "started_at": "2026-11-14T02:00:00Z", "finished_at": STAMP,
             "issues": [wta, wtn_issue], "notices": [
                 {"component": "itf-wtn", "context": {"players": [
                     {**player, "name": "Bea", "reason": "Deferred by 40-profile run limit"},
                 ]}},
             ]}
    summary = {"status": "degraded", "published": True, "finished_at": STAMP, "work_dir": str(tmp_path),
               "notification_needed": True, "run_status": state}
    client = Mock()
    event = {"action": "wta-draw-failure", "key": key, "type": "MDS", "observed_at": "2026-11-14T01:40:00Z"}
    client.call.return_value = {"events": [event]}
    request = {}
    prepared = runner.prepare_publication_emails(summary, client, request, {"wtnEmailSupported": True})
    assert "Ana Dos: Blocked profile" in request["wtnEmail"]
    assert "WTN updates deferred" not in request["wtnEmail"]
    assert "Bea" not in request["wtnEmail"]
    assert "Doubles Only" not in request["wtnEmail"]
    runner.write_private_report(summary, prepared=prepared)
    assert "Ana Dos" in runner.EMAIL.read_text(encoding="utf-8")
    summary["wtn_email_queued"] = True
    runner.write_private_report(summary, client)
    body = runner.EMAIL.read_text(encoding="utf-8")
    assert "WTA unavailable" in body
    assert "Ana Dos" not in body and "WTN updates deferred" not in body
    client.call.return_value = {"events": [event, {**event, "type": "QS"}]}
    runner.write_private_report(summary, client)
    assert not summary["notification_needed"]
    assert state["issues"] == [wta, wtn_issue]
    assert runner.EMAIL.read_text(encoding="utf-8").rstrip().endswith("None detected.")


def test_old_score_receipts_cannot_hide_actual_wtn_profile_failures(tmp_path, monkeypatch):
    (tmp_path / "before").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    key = "https://www.wtatennis.com/tournaments/10/example/2026/player-list"
    player = {"name": "Ana Dos", "itf_id": "800001", "draw": "MDS", "tournament": key,
              "reason": "ITF profile has no valid singles WTN"}
    issue = {"component": "itf-wtn", "severity": "degraded", "context": {"players": [
        player, {**player, "name": "Bea", "itf_id": "800002", "reason": "Blocked profile"},
        {**player, "draw": "entry"}, {**player, "draw": "QS"},
    ]}}
    state = {"status": "degraded", "finished_at": STAMP, "issues": [issue]}
    summary = {"status": "degraded", "published": True, "finished_at": STAMP, "work_dir": str(tmp_path),
               "notification_needed": True, "run_status": state}
    client = Mock()
    client.call.return_value = {"events": [{"action": "missing-singles-wtn", "key": key, "type": "MDS",
                                            "players": [player, {"name": "Bea", "itf_id": "800002"}]}]}
    request = {}
    prepared = runner.prepare_publication_emails(summary, client, request, {"wtnEmailSupported": True})
    body = request["wtnEmail"]
    assert "main draw) — Ana Dos: ITF profile has no valid singles WTN" in body
    assert "Bea: Blocked profile" in body
    assert "entry list) — Ana Dos" in body and "qualifying draw) — Ana Dos" in body
    assert len(state["issues"][0]["context"]["players"]) == 4
    summary["wtn_email_queued"] = True
    runner.write_private_report(summary, client, prepared)
    assert not summary["notification_needed"]


def test_deferred_wtn_players_alone_do_not_queue_an_email(tmp_path, monkeypatch):
    (tmp_path / "before").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    player = {"name": "Ana Dos", "draw": "MDS", "tournament": "w-itf-tun-2026-047",
              "reason": "Deferred by 40-profile run limit"}
    notice = {"component": "itf-wtn", "severity": "notice", "context": {"players": [player]}}
    state = {"status": "success", "finished_at": STAMP, "notices": [notice]}
    summary = {"status": "success", "published": True, "finished_at": STAMP, "work_dir": str(tmp_path),
               "notification_needed": False, "run_status": state}
    request = {}
    prepared = runner.prepare_publication_emails(summary, None, request, {"wtnEmailSupported": True})
    assert "wtnEmail" not in request
    runner.write_private_report(summary, prepared=prepared)
    assert not summary["notification_needed"]
    assert state["notices"] == [notice]


def test_worker_receipts_omit_only_the_matching_flag_and_draw_score(tmp_path):
    from generate_run_report import compute_report

    before, after = tmp_path / "before", tmp_path / "data"
    before.mkdir()
    after.mkdir()
    key = "w-itf-arg-2026-100"
    players = [{"name": "Ana", "country": "ZZZ"}, {"name": "Bea", "country": "ZZZ"}]
    (after / "entry_lists_cache.json").write_text(json.dumps({key: players}), encoding="utf-8")
    match = {"winner_name": "A. Dos", "round": 1, "match_num": 0, "score": "42"}
    draws = {"MDS": {"matches": [match, {**match, "match_num": 1}]}}
    (after / "draws_store_cache.json").write_text(json.dumps({key: {"meta": {}, "draws": draws}}), encoding="utf-8")
    events = [{"action": "missing-flag", "key": "ZZZ", "players": ["ANA"]},
              {"action": "invalid-draw-score", "key": key, "type": "MDS", **match}]
    report = compute_report(before, after, worker_events=events, sync_identities=False)
    assert report["flagless_player_countries"] == [{"country": "ZZZ", "players": ["Bea"]}]
    assert [row["match_num"] for row in report["bad_draw_scores"]] == [1]


def test_ranking_only_report_checks_worker_confirmation_and_keeps_fallback(tmp_path, monkeypatch):
    before, after = tmp_path / "before", tmp_path / "data"
    before.mkdir()
    after.mkdir()
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    status = {"requested_date": "2026-11-09", "status": "confirmed_frozen", "message": "Ranking unchanged."}
    (after / "wta_ranking_refresh_status.json").write_text(json.dumps(status), encoding="utf-8")
    client = Mock()
    client.call.return_value = {"events": [{"action": "ranking", "key": "2026-11-09", "status": "confirmed_frozen"}]}
    summary = {"status": "success", "published": True, "finished_at": STAMP, "work_dir": str(tmp_path),
               "notification_needed": False}
    runner.write_private_report(summary, client)
    assert not summary["notification_needed"]
    client.call.side_effect = CollectorError("unavailable")
    runner.write_private_report(summary, client)
    assert summary["notification_needed"]
    assert "Ranking unchanged." in runner.EMAIL.read_text(encoding="utf-8")


def test_itf_seed_alerts_match_tournament_and_player_across_positions(tmp_path):
    from generate_run_report import compute_report, render_email_markdown

    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    key = "w-itf-tun-2027-009"
    players = [
        {"player_id": "800", "name": "Ana Dos", "type": "MAIN", "pos_num": 2, "rank": "-"},
        {"player_id": "801", "name": "Bea Uno", "type": "MAIN", "pos_num": 5, "rank": "-"},
    ]
    (after / "entry_lists_cache.json").write_text(json.dumps({key: players}), encoding="utf-8")
    events = [{"action": "entry", "key": key}]
    fallback = compute_report(before, after, worker_events=events, sync_identities=False)
    assert len(fallback["itf_seed_missing_rankings"][0]["players"]) == 2

    events.append({"action": "itf-seed", "key": key, "players": [{"player_id": "800", "pos_num": 5}]})
    events.append({"action": "itf-seed", "key": "w-itf-tun-2027-010", "players": [{"player_id": "801", "pos_num": 5}]})
    report = compute_report(before, after, worker_events=events, sync_identities=False)
    body = render_email_markdown(report)
    assert "Ana Dos" not in body
    assert "Bea Uno (main pos 5" in body

    state = {key: {"seed_alerted": ["800", "801"]}}
    (after / "itf_acceptance_state.json").write_text(json.dumps(state), encoding="utf-8")
    report = compute_report(before, after, sync_identities=False)
    assert not report["itf_seed_missing_rankings"]


def test_itf_withdrawals_match_worker_ids_and_only_the_imported_roster_interval(tmp_path):
    from generate_run_report import compute_report

    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    key = "w-itf-fra-2027-002"
    players = [
        {"player_id": "800631187", "name": "Daphne Márquez", "country": "ARG", "type": "ALT"},
        {"player_id": "800123", "name": "Ana Dos", "country": "ARG", "type": "MAIN"},
        {"player_id": "800456", "name": "Bea Uno", "country": "ARG", "type": "QUAL"},
    ]
    remaining = [{"player_id": "800999", "name": "Other Player", "country": "ITA", "type": "MAIN"}]
    for folder, roster, fetched in ((before, players + remaining, "2026-12-25T05:30:00+00:00"),
                                    (after, remaining, "2026-12-26T05:30:00+00:00")):
        (folder / "entry_lists_cache.json").write_text(json.dumps({key: roster}), encoding="utf-8")
        (folder / "itf_acceptance_state.json").write_text(
            json.dumps({key: {"last_worker_fetch": fetched}}), encoding="utf-8")
    events = [
        {"action": "itf-removal", "key": key, "player_id": "800631187", "player": "Daphne Belen Marquez",
         "observed_at": "2026-12-26T05:30:00.000Z"},
        {"action": "itf-removal", "key": key, "player_id": "800123", "observed_at": "2026-12-25T05:30:00Z"},
        {"action": "itf-removal", "key": key, "player_id": "800456", "observed_at": "2026-12-26T07:30:00Z"},
    ]
    report = compute_report(before, after, worker_events=events, sync_identities=False)
    assert report["withdrawals"][0]["players"] == ["ANA DOS", "BEA UNO"]
    fallback = compute_report(before, after, sync_identities=False)
    assert fallback["withdrawals"][0]["players"] == ["ANA DOS", "BEA UNO", "DAPHNE MÁRQUEZ"]


def test_wta_alert_filter_keeps_other_withdrawals_and_unreported_calendar_changes(tmp_path):
    key = "https://www.wtatennis.com/tournaments/100/example/2027/player-list"
    calendar_key = "wta:100:2027"
    move = {"field": "startDate", "before": "2027-03-01", "after": "2027-03-08"}
    surface = {"field": "surface", "before": "Clay", "after": "Hard"}
    report = {
        "new_entry_lists": [{"tournament_key": key}],
        "withdrawals": [{"tournament_key": key, "players": ["ANA DOS", "BEA UNO"]}],
        "added_calendar_tournaments": [], "cancelled_calendar_tournaments": [],
        "changed_calendar_tournaments": [{"after": {"calendarKey": calendar_key}, "changes": [move, surface]}],
    }
    runner.omit_worker_alerts(report, [
        {"action": "entry", "key": key}, {"action": "wta-withdrawal", "key": key, "player": "Ana Dos"},
        {"action": "changed", "key": calendar_key, "changes": [move]},
    ], tmp_path)
    assert report["new_entry_lists"] == []
    assert report["withdrawals"][0]["players"] == ["BEA UNO"]
    assert report["changed_calendar_tournaments"][0]["changes"] == [surface]


def test_worker_results_and_draws_keep_only_unreported_changes_and_identity_diagnostics(tmp_path):
    from generate_run_report import compute_report, render_email_markdown

    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    key = "w-itf-tun-2027-009"
    (after / "player_aliases_wta_itf.json").write_text("[]", encoding="utf-8")
    header = "matchId,date,tournamentId,winnerId,winnerName,loserId,loserName,result\n"
    (before / "itf_matches_arg.csv").write_text(header, encoding="utf-8")
    (after / "itf_matches_arg.csv").write_text(
        header + "9,2027-03-01,100,800123,Ana Dos,2,Bea Uno,6-0\n"
        "10,2027-03-02,100,1,New Player,2,Bea Uno,6-1\n", encoding="utf-8",
    )
    (after / "draws_snapshot.json").write_text(json.dumps({key: ["W15 Monastir", ["MDS", "QS"]]}), encoding="utf-8")
    events = [{"action": "match", "key": "itf|100:2027:9"}, {"action": "draw", "key": key, "type": "MDS"}]
    report = compute_report(before, after, worker_events=events, sync_identities=False)
    assert report["new_draws"] == [{"name": "W15 Monastir", "types": ["Qualifying"]}]
    assert report["added_matches"]["itf_matches_arg.csv"]["count"] == 1
    body = render_email_markdown(report)
    assert "New Player def. Bea Uno" in body
    assert "Ana Dos def. Bea Uno" not in body
    assert "Ana Dos (itf_id 800123)" in body


def test_bjkc_only_update_checks_the_worker_receipt_by_tournament_season_and_match(tmp_path):
    before, after = tmp_path / "before", tmp_path / "data"
    before.mkdir()
    after.mkdir()
    (after / "player_aliases_wta_itf.json").write_text("[]", encoding="utf-8")
    header = "matchId,date,tournamentId,winnerName,loserName,result\n"
    filename = "bjkc_matches_arg.csv"
    (before / filename).write_text(header, encoding="utf-8")
    (after / filename).write_text(header + "a,2026-11-22,W-FC-ARG-JPN,Ana,Bea,6-4\n", encoding="utf-8")
    client = Mock()
    event = {"action": "bjkc-result", "key": "W-FC-ARG-JPN", "year": "2026", "match_id": "a"}
    client.call.return_value = {"events": [event]}
    report, changed = runner.collector_alerts(tmp_path, client, {})
    assert changed
    client.call.assert_called_once_with("GET", "/update-email")
    assert not report["added_matches"]

    for different in ({"key": "W-FC-ARG-FRA"}, {"year": "2025"}, {"match_id": "b"}):
        client.call.return_value = {"events": [{**event, **different}]}
        report, _ = runner.collector_alerts(tmp_path, client, {})
        assert report["added_matches"][filename]["count"] == 1
    client.call.side_effect = CollectorError("unavailable")
    report, _ = runner.collector_alerts(tmp_path, client, {})
    assert report["added_matches"][filename]["count"] == 1


def test_only_draw_players_with_possible_matches_trigger_an_email(tmp_path, monkeypatch):
    email = tmp_path / "email.md"
    before = tmp_path / "before"
    before.mkdir()
    (tmp_path / "data").mkdir()
    registry = before / "player_aliases_wta_itf.json"
    known = {"source": "wta", "id": "123457", "name": "Amy Hill", "country": "GBR", "draw": "WTA 125 Limoges QS"}
    new = {"source": "itf", "id": "800000002", "name": "Ana <Green>", "country": "ARG", "draw": "W35 Pune MDS",
           "candidate_ids": ["123458"]}
    old_row = {"player_key": "wta:123456", "display_name": "Amy Hill", "wta_id": "123456",
               "additional_wta_ids": [known["id"]]}
    registry.write_text(json.dumps([old_row]), encoding="utf-8")
    monkeypatch.setattr(runner, "EMAIL", email)
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    monkeypatch.setattr(runner, "fingerprints", lambda directory: [])
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "7654")
    summary = {"status": "success", "finished_at": STAMP, "published": True, "work_dir": str(tmp_path),
               "notification_needed": False, "run_status": {"status": "success", "finished_at": STAMP},
               "draw_aliases": {"checked": 2, "added": 1, "linked": 0, "missing_aliases": [],
                                "unlinked": [known, new], "unavailable": []}}

    runner.write_private_report(summary)
    body = email.read_text(encoding="utf-8")
    assert summary["notification_needed"] is True
    assert "## Possible player ID matches" in body
    assert "Ana <Green> · ARG · ITF 800000002 · W35 Pune MDS" in body
    assert "Amy Hill" not in body
    assert "https://github.com/owner/repo/actions/runs/7654#artifacts" in body
    assert "No action is required" not in body
    assert "None detected." not in body
    review = email.with_name("draw-player-review.html").read_text(encoding="utf-8")
    assert "Amy Hill" in review and r"Ana \u003cGreen>" in review and "Ana <Green>" not in review

    summary.update(notification_needed=False, identity_email_queued=True)
    request = {}
    prepared = runner.prepare_publication_emails(summary, None, request, {"identityEmailSupported": True})
    assert "Ana <Green>" in request["identityEmail"]
    assert "Possible WTA IDs 123458" in request["identityEmail"]
    assert "https://github.com/owner/repo/actions/runs/7654#artifacts" in request["identityEmail"]
    runner.write_private_report(summary, prepared=prepared)
    assert not summary["notification_needed"]
    assert "Ana <Green>" not in email.read_text(encoding="utf-8")
    assert email.with_name("draw-player-review.html").read_text(encoding="utf-8") == review
    summary.pop("identity_email_queued")

    new.pop("candidate_ids")
    new_row = {"player_key": "itf:800000002", "display_name": "Ana Green", "itf_id": new["id"]}
    (tmp_path / "data" / registry.name).write_text(json.dumps([old_row, new_row]), encoding="utf-8")
    monkeypatch.setattr(runner, "fingerprints", lambda directory: [{"name": registry.name, "sha256": directory.name}])
    request = {}
    prepared = runner.prepare_publication_emails(summary, None, request, {"identityEmailSupported": True})
    assert "identityEmail" not in request
    runner.write_private_report(summary, prepared=prepared)
    assert not summary["notification_needed"]
    assert email.read_text(encoding="utf-8").rstrip().endswith("None detected.")
    assert "800000002" in email.with_name("draw-player-review.html").read_text(encoding="utf-8")

    registry.write_text(json.dumps([old_row, new_row]), encoding="utf-8")
    summary["notification_needed"] = False
    runner.write_private_report(summary)
    assert summary["notification_needed"] is False
    assert "## Possible player ID matches" not in email.read_text(encoding="utf-8")
    assert "800000002" in email.with_name("draw-player-review.html").read_text(encoding="utf-8")

    new.update(candidate_ids=["123458"], new_candidate_ids=["123458"], wta_matches={"123458": "Ana Green"})
    request = {}
    prepared = runner.prepare_publication_emails(summary, None, request, {"identityEmailSupported": True})
    assert "Possible WTA IDs 123458 (Ana Green)" in request["identityEmail"]
    runner.write_private_report(summary, prepared=prepared)
    review = email.with_name("draw-player-review.html").read_text(encoding="utf-8")
    assert '"wta_matches": {"123458": "Ana Green"}' in review


def test_new_uppercase_names_are_emailed_once_and_respect_presentation_names(tmp_path, monkeypatch):
    before, after = tmp_path / "before", tmp_path / "data"
    before.mkdir()
    after.mkdir()
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    filename = "player_aliases_wta_itf.json"
    existing = {"player_key": "itf:800000001", "itf_id": "800000001", "display_name": "ELLA GREEN"}
    rows = [
        {**existing, "player_key": "wta:1", "wta_id": "1"},
        {"player_key": "itf:800000002", "itf_id": "800000002", "display_name": "Anna LÓPEZ--VILA", "country": "ESP"},
        {"player_key": "wta:2", "wta_id": "2", "display_name": "MIA LEE", "wta_name": "Mia Lee", "country": "USA"},
        {"player_key": "itf:800000003", "itf_id": "800000003", "display_name": "Eva BROWN",
         "presentation_name": "Eva Brown"},
        {"player_key": "itf:800000004", "itf_id": "800000004", "display_name": "A. White (ITF 800000004)"},
    ]
    (before / filename).write_text(json.dumps([existing]), encoding="utf-8")
    (after / filename).write_text(json.dumps(rows), encoding="utf-8")
    summary = {"status": "success", "published": True, "finished_at": STAMP, "work_dir": str(tmp_path),
               "notification_needed": False, "run_status": {"status": "success", "finished_at": STAMP}}
    request = {}
    prepared = runner.prepare_publication_emails(summary, None, request, {"identityEmailSupported": True})
    assert request["identityEmail"].splitlines() == [
        "## New player names to review", "",
        "- Anna LÓPEZ--VILA · ESP · ITF 800000002 → Anna López--Vila",
        "- MIA LEE · USA · WTA 2 → Mia Lee",
    ]
    summary["identity_email_queued"] = True
    runner.write_private_report(summary, prepared=prepared)
    assert not summary["notification_needed"]
    assert "New player names to review" not in runner.EMAIL.read_text(encoding="utf-8")

    (before / filename).write_bytes((after / filename).read_bytes())
    request = {}
    runner.prepare_publication_emails(summary, None, request, {"identityEmailSupported": True})
    assert "identityEmail" not in request


def test_identity_email_keeps_match_issues_and_leaves_other_results_in_collector_report(tmp_path, monkeypatch):
    before, after = tmp_path / "before", tmp_path / "data"
    before.mkdir()
    after.mkdir()
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    old = {"player_key": "wta:1", "display_name": "Ana Dos", "wta_id": "1", "country": "ARG"}
    linked = {**old, "itf_id": "800001", "itf_name": "Ana Dos", "wta_name": "Ana Dos"}
    candidate = {"player_key": "itf:800002", "display_name": "Ana Dos (ITF 800002)", "itf_id": "800002"}
    (before / "player_aliases_wta_itf.json").write_text(json.dumps([old]), encoding="utf-8")
    (after / "player_aliases_wta_itf.json").write_text(json.dumps([linked, candidate]), encoding="utf-8")
    header = "matchId,date,tournamentId,winnerId,winnerName,loserId,loserName,result\n"
    (before / "itf_matches_arg.csv").write_text(header, encoding="utf-8")
    (after / "itf_matches_arg.csv").write_text(
        header + "9,2026-11-09,100,800002,Ana Dos,2,Bea Uno,6-0\n"
        "10,2026-11-10,100,800003,New Player,2,Bea Uno,6-1\n", encoding="utf-8",
    )
    client = Mock()
    client.call.return_value = {"events": [{"action": "match", "key": "itf|100:2026:9"}]}
    summary = {"status": "success", "published": True, "finished_at": STAMP, "work_dir": str(tmp_path),
               "notification_needed": False, "run_status": {"status": "success", "finished_at": STAMP}}
    request = {}
    prepared = runner.prepare_publication_emails(summary, client, request, {"identityEmailSupported": True})
    body = request["identityEmail"]
    assert "Ana Dos [ITF 800001, WTA 1] and Ana Dos [ITF 800002]" in body
    assert "Player Identities Linked Automatically" not in body
    assert "Player Identity Candidates for Manual Review" in body
    assert "has no verified WTA crosswalk" in body
    assert "missing from the canonical player table" in body
    assert "def. Bea Uno" not in body
    summary["identity_email_queued"] = True
    runner.write_private_report(summary, client, prepared)
    report = runner.EMAIL.read_text(encoding="utf-8")
    assert "New Player def. Bea Uno" in report
    assert "itf_id" not in report and "Player Identit" not in report


def test_legacy_approved_identity_seed_only_initializes_matching_git_hash():
    registry = {"name": "player_aliases_wta_itf.json", "rawSha256": "a" * 64}
    source = {"files": [registry]}
    assert runner.identity_basis(source, "a" * 64, has_patch=False) == registry
    with pytest.raises(CollectorError, match="explicit per-record"):
        runner.identity_basis(source, "b" * 64, has_patch=False)
    assert runner.identity_basis(source, "b" * 64, has_patch=False, staged=True) == registry
    # Automatically discovered registry rows do not change the separately pinned reviewed Git identity.
    source["gitIdentityHash"] = "b" * 64
    assert runner.identity_basis(source, "b" * 64, has_patch=False) == registry


def test_unchanged_d1_resources_reuse_their_original_parts_across_generations():
    resources = {"bootstrap": {"applicationVersion": "b" * 64, "data": {"name": 'café "one"'}},
                 "identities": [], "history": [{"rank": 1}], "rankings-latest": {"p": [], "d": {}}}
    source = {"sourceVersion": "a" * 64, "capturedAt": STAMP}
    first, uploads = runner.make_read_release(resources, source, {"resources": {}})
    assert len(uploads) == 4
    for item in uploads:
        descriptor = first["resources"][item["resource"]]["parts"][item["index"]]
        assert descriptor["storedBytes"] == len(runner.encoded({"text": item["text"]}))
    second, uploads = runner.make_read_release(resources, source, first)
    assert uploads == []
    assert {item["d1ReleaseId"] for item in second["resources"].values()} == {first["releaseId"]}
    resources["history"] = [{"rank": 2}]
    third, uploads = runner.make_read_release(resources, source, second)
    assert [item["resource"] for item in uploads] == ["history"]
    assert "d1ReleaseId" not in third["resources"]["history"]
    assert third["resources"]["bootstrap"]["d1ReleaseId"] == first["releaseId"]


@pytest.mark.parametrize("response,expected_calls", [
    ({"continuation": True, "complete": False, "deleted": 1}, 200),
    ({"continuation": False, "deleted": 0}, 1),
    ({"continuation": False, "complete": False, "deleted": 0}, 1),
])
def test_unfinished_cleanup_stops_before_claim_or_provider_work(tmp_path, monkeypatch, response, expected_calls):
    monkeypatch.setenv("WTARG_COLLECTOR_ENABLED", "1")
    monkeypatch.setattr(runner, "PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "source_revision", lambda: REVISION)

    class Client:
        origin = "http://127.0.0.1:8766"
        calls = 0

        def call(self, method, path, body=None, **kwargs):
            assert path == "/gc"
            self.calls += 1
            return response

        def claim(self):
            raise AssertionError("An incomplete cleanup must not claim another collection")

    def forbidden_pipeline(*args):
        raise AssertionError("An incomplete cleanup must not fetch providers")

    client = Client()
    result = runner.collect(client=client, pipeline=forbidden_pipeline)
    assert not result["claimed"] and not result["published"] and result["status"] == "failed"
    assert client.calls == expected_calls


@pytest.mark.parametrize("response", [{}, {**STORAGE, "databaseBytes": None},
                                      {**STORAGE, "databaseBytes": 390000000, "availableBytes": 0}])
def test_unknown_or_full_shared_storage_cannot_start_collection(response):
    class Client:
        def call(self, method, path):
            assert (method, path) == ("GET", "/storage")
            return response

    with pytest.raises(CollectorError):
        runner.storage_capacity(Client())


def test_repair_cleans_abandoned_uploads_after_undo_without_collecting(tmp_path, monkeypatch):
    monkeypatch.setenv("WTARG_COLLECTOR_ENABLED", "1")
    monkeypatch.setattr(runner, "PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(runner, "SUMMARY", tmp_path / "summary.json")
    monkeypatch.setattr(runner, "EMAIL", tmp_path / "email.md")
    monkeypatch.setattr(runner, "source_revision", lambda: REVISION)

    class Client:
        origin = "http://127.0.0.1:8766"

        def __init__(self):
            self.calls = []

        def claim(self):
            return {"jobId": "repair", "repairing": True}

        def heartbeat(self, *args):
            return {}

        def call(self, method, path, body=None, **kwargs):
            self.calls.append(path)
            if path == "/gc":
                return {"continuation": False, "complete": True, "deleted": 0}
            assert path == "/rollback"
            return {"complete": True}

    def forbidden_pipeline(*args):
        raise AssertionError("Repair must restore the previous data before collecting again")

    client = Client()
    result = runner.collect(client=client, pipeline=forbidden_pipeline)
    assert result["repair_completed"] and result["status"] == "skipped" and not result["published"]
    assert client.calls == ["/gc", "/gc", "/rollback", "/gc"]
