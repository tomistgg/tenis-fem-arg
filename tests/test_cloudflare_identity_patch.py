"""Reviewed identity corrections cannot erase discoveries or bypass canonical source constraints."""

import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from canonical_data import MATCH_SOURCES, PLAYER_FIELDS, RANKING_FILENAMES
from cloudflare import identity_patch as identities

SOURCE = "a" * 64
REVISION = "b" * 40


def player(identifier, name):
    row = {field: [] if field == "aliases" or field.startswith("additional_") else "" for field in PLAYER_FIELDS}
    row.update(player_key=f"wta:{identifier}", display_name=name, country="ARG", wta_id=str(identifier), wta_name=name)
    return row


def patch_for(rows, registry_hash="c" * 64):
    replacement = {**rows[0], "dob": "2000-02-29", "aliases": ["Reviewed alias"]}
    return {"schemaVersion": 1, "expectedSourceVersion": SOURCE, "registrySha256": registry_hash,
            "sourceRevision": REVISION, "updates": [{"canonicalName": rows[0]["display_name"],
                "beforeSha256": identities.record_sha256(rows[0]), "record": replacement}]}


def corrected(rows, patch):
    return identities.patched_registry(rows, patch, accepted_source_version=SOURCE,
                                       registry_sha256="c" * 64, source_revision=REVISION)


def test_reviewed_replacement_preserves_unmentioned_discoveries_and_input_records():
    rows = [player(1, "Reviewed Player"), player(2, "Automatically Discovered Player")]
    original = copy.deepcopy(rows)
    result = corrected(rows, patch_for(rows))
    assert result[0]["dob"] == "2000-02-29"
    assert result[1] == rows[1]
    assert rows == original
    assert result[0]["player_key"] == rows[0]["player_key"]
    assert identities.record_sha256(rows[0]) == identities.record_sha256(dict(reversed(list(rows[0].items()))))


def test_reviewed_patch_adds_a_new_identity_and_updates_an_existing_one():
    rows = [player(1, "Reviewed Player"), player(2, "Automatically Discovered Player")]
    patch = patch_for(rows)
    new_player = {**player(3, "New Player"), "itf_id": "800001234", "itf_name": "New ITF Player"}
    patch["additions"] = [new_player]
    result = corrected(rows, patch)
    assert result == [patch["updates"][0]["record"], rows[1], new_player]
    assert len(rows) == 2
    assert corrected(rows, {**patch, "updates": []}) == [*rows, new_player]


def test_addition_only_batch_can_import_up_to_256_verified_records():
    rows = [player(1, "Existing Player")]
    additions = [player(number, f"New Player {number}") for number in range(2, 258)]
    patch = {**patch_for(rows), "updates": [], "additions": additions}
    assert corrected(rows, patch) == [*rows, *additions]
    patch["additions"] = [*additions, player(258, "New Player 258")]
    with pytest.raises(ValueError, match="between 1 and 256 records"):
        corrected(rows, patch)


def test_bulk_additions_can_include_verified_updates_within_the_existing_record_limit():
    rows = [player(1, "Reviewed Player")]
    patch = patch_for(rows)
    patch["additions"] = [player(number, f"New Player {number}") for number in range(2, 257)]
    assert corrected(rows, patch) == [patch["updates"][0]["record"], *patch["additions"]]
    patch["updates"] *= 101
    patch["additions"] = []
    with pytest.raises(ValueError, match="at most 100 existing"):
        corrected(rows, patch)


def test_grouped_patch_limits_each_batch_and_validates_ids_across_the_whole_release():
    rows = [player(number, f"Reviewed Player {number}") for number in range(1, 102)]
    updates = [patch_for([row])["updates"][0] for row in rows]
    patch = {"schemaVersion": 3, "gitRegistrySha256": "d" * 64, "registrySha256": "c" * 64,
             "sourceRevision": REVISION, "batches": [{"updates": updates[:100]}, {"updates": updates[100:]}]}

    def apply():
        return identities.patched_registry(rows, patch, accepted_source_version=SOURCE, registry_sha256="c" * 64,
                                           source_revision=REVISION, git_registry_sha256="d" * 64)

    assert apply() == [update["record"] for update in updates]
    patch["batches"][1]["updates"].append(updates[0])
    with pytest.raises(ValueError, match="identity update is duplicated"):
        apply()
    patch["batches"][0]["updates"].append(updates[100])
    with pytest.raises(ValueError, match="at most 100 existing"):
        apply()


def test_reviewed_merge_keeps_both_source_ids_and_requires_the_duplicate_hash():
    primary = player(1, "WTA Player")
    duplicate = {**player(2, "ITF Full Name"), "player_key": "itf:800000002", "wta_id": "", "wta_name": "",
                 "itf_id": "800000002", "itf_name": "ITF Full Name"}
    patch = patch_for([primary, duplicate])
    del patch["expectedSourceVersion"]
    patch.update(schemaVersion=2, gitRegistrySha256="d" * 64)
    patch["updates"][0]["mergeFrom"] = {"canonicalName": duplicate["display_name"],
                                       "beforeSha256": identities.record_sha256(duplicate)}
    replacement = patch["updates"][0]["record"]
    replacement.update(itf_id=duplicate["itf_id"], itf_name=duplicate["itf_name"])

    def apply():
        return identities.patched_registry([primary, duplicate], patch, accepted_source_version=SOURCE,
                                           registry_sha256="c" * 64, source_revision=REVISION,
                                           git_registry_sha256="d" * 64)

    assert apply() == [replacement]
    duplicate["country"] = "URY"
    reference = patch["updates"][0]["mergeFrom"]
    reference["beforeSha256"] = identities.record_sha256(duplicate)
    with pytest.raises(ValueError, match="preserve the exact duplicate"):
        apply()
    reference["previousCountry"] = "URY"
    assert apply() == [replacement]
    replacement["country"] = "BRA"
    with pytest.raises(ValueError, match="preserve the exact duplicate"):
        apply()
    replacement["country"] = primary["country"]
    duplicate["aliases"] = ["Earlier ITF Name"]
    with pytest.raises(ValueError, match="exact duplicate"):
        apply()
    patch["updates"][0]["mergeFrom"]["beforeSha256"] = identities.record_sha256(duplicate)
    with pytest.raises(ValueError, match="preserve the exact duplicate"):
        apply()


def test_reviewed_duplicate_wta_profile_retains_secondary_id_and_primary_identity():
    primary = {**player(1, "Full WTA Name"), "dob": "2000-02-29"}
    duplicate = {**player(2, "Short WTA Name"), "dob": primary["dob"]}
    patch = patch_for([primary, duplicate])
    del patch["expectedSourceVersion"]
    patch.update(schemaVersion=2, gitRegistrySha256="d" * 64)
    update = patch["updates"][0]
    update["mergeFrom"] = {"canonicalName": duplicate["display_name"],
                           "beforeSha256": identities.record_sha256(duplicate)}
    record = update["record"]
    record.update(additional_wta_ids=["2"], aliases=["Short WTA Name"], itf_id="800000002")

    def apply():
        return identities.patched_registry([primary, duplicate], patch, accepted_source_version=SOURCE,
                                           registry_sha256="c" * 64, source_revision=REVISION,
                                           git_registry_sha256="d" * 64)

    assert apply() == [record]
    for field, invalid in (("dob", "2000-03-01"), ("country", "BRA"), ("aliases", []),
                           ("additional_wta_ids", [])):
        value = record[field]
        record[field] = invalid
        with pytest.raises(ValueError, match="preserve the exact duplicate"):
            apply()
        record[field] = value
    record.update(wta_id="2", additional_wta_ids=["1"])
    with pytest.raises(ValueError, match="preserve the exact duplicate"):
        apply()


@pytest.mark.parametrize("field,value", [("player_key", "wta:1"), ("wta_id", "1"),
                                         ("display_name", "Reviewed Player"), ("dob", "2001-02-29")])
def test_reviewed_addition_cannot_duplicate_an_identity_or_add_invalid_data(field, value):
    rows = [player(1, "Reviewed Player")]
    patch = patch_for(rows)
    patch["additions"] = [{**player(2, "New Player"), field: value}]
    with pytest.raises(ValueError):
        corrected(rows, patch)


@pytest.mark.parametrize("field,value", [("expectedSourceVersion", "d" * 64), ("registrySha256", "d" * 64),
                                         ("sourceRevision", "d" * 40), ("schemaVersion", True)])
def test_patch_requires_the_exact_reviewed_source_registry_and_revision(field, value):
    rows = [player(1, "Reviewed Player")]
    patch = patch_for(rows)
    patch[field] = value
    with pytest.raises(ValueError, match="accepted source or Git revision"):
        corrected(rows, patch)


def test_exact_before_hash_and_exact_existing_name_prevent_stale_or_fuzzy_overwrites():
    rows = [player(1, "Reviewed Player")]
    patch = patch_for(rows)
    rows[0]["itf_id"] = "800001234"
    with pytest.raises(ValueError, match="changed after review"):
        corrected(rows, patch)
    patch = patch_for(rows)
    patch["updates"][0]["canonicalName"] = "reviewed player"
    with pytest.raises(ValueError, match="exact existing canonical"):
        corrected(rows, patch)


@pytest.mark.parametrize("change", ["delete", "key", "conflicting-id", "duplicate-name", "bad-schema", "bad-date"])
def test_deletion_key_changes_conflicting_source_ids_and_invalid_schema_are_rejected(change):
    rows = [player(1, "Reviewed Player"), player(2, "Another Player")]
    patch = patch_for(rows)
    record = patch["updates"][0]["record"]
    if change == "delete":
        patch["updates"][0]["record"] = None
    elif change == "key":
        record["player_key"] = "wta:changed"
    elif change == "conflicting-id":
        record["wta_id"] = "2"
    elif change == "duplicate-name":
        record["display_name"] = "Another Player"
    elif change == "bad-schema":
        record["unexpected"] = "not allowed"
    else:
        record["dob"] = "2001-02-29"
    with pytest.raises(ValueError):
        corrected(rows, patch)


def test_patch_is_bounded_and_never_adds_or_updates_one_identity_twice():
    rows = [player(1, "Reviewed Player")]
    patch = patch_for(rows)
    patch["additions"] = [player(2, "New Player")] * 100
    with pytest.raises(ValueError):
        corrected(rows, patch)
    patch = patch_for(rows)
    patch["updates"] *= 2
    with pytest.raises(ValueError, match="duplicated"):
        corrected(rows, patch)
    patch = patch_for(rows)
    patch["updates"][0]["canonicalName"] = "New Player"
    with pytest.raises(ValueError, match="existing canonical"):
        corrected(rows, patch)


def test_reviewed_correction_cannot_remove_a_normalized_alias():
    rows = [player(1, "Reviewed Player")]
    rows[0]["aliases"] = ["Historical Alias"]
    patch = patch_for(rows)
    patch["updates"][0]["record"]["aliases"] = []
    with pytest.raises(ValueError, match="normalized alias.*separately reviewed identity migration"):
        corrected(rows, patch)


def test_reviewed_correction_cannot_remove_an_unused_provider_id():
    rows = [player(1, "Reviewed Player")]
    rows[0]["additional_wta_ids"] = ["123456"]
    patch = patch_for(rows)
    patch["updates"][0]["record"]["additional_wta_ids"] = []
    with pytest.raises(ValueError, match="provider ID.*separately reviewed identity migration"):
        corrected(rows, patch)


def test_reviewed_wta_transfer_detaches_only_the_misassigned_id_and_name():
    donor = {**player(1, "First Player"), "itf_id": "800000001", "itf_name": "First Player",
             "wta_name": "Second Player", "aliases": ["Second Player", "Historical Alias"]}
    recipient = {**player(2, "Second Player"), "player_key": "itf:800000002", "wta_id": "", "wta_name": "",
                 "itf_id": "800000002", "itf_name": "Second Player"}
    rows = [donor, recipient]
    original = copy.deepcopy(rows)
    replacement = {**recipient, "wta_id": "1", "wta_name": "Second Player"}
    patch = {"schemaVersion": 2, "gitRegistrySha256": "d" * 64, "registrySha256": "c" * 64,
             "sourceRevision": REVISION, "updates": [{
                 "canonicalName": recipient["display_name"], "beforeSha256": identities.record_sha256(recipient),
                 "record": replacement, "transferWtaFrom": {
                     "canonicalName": donor["display_name"], "beforeSha256": identities.record_sha256(donor),
                 },
             }]}

    def apply():
        return identities.patched_registry(rows, patch, accepted_source_version=SOURCE,
                                           registry_sha256="c" * 64, source_revision=REVISION,
                                           git_registry_sha256="d" * 64)

    assert apply() == [{**donor, "wta_id": "", "wta_name": "", "aliases": ["Historical Alias"]}, replacement]
    assert rows == original
    donor.update(display_name="Second Player (WTA 1)", presentation_name="Second Player", dob="1970-02-19")
    replacement["dob"] = donor["dob"]
    reference = patch["updates"][0]["transferWtaFrom"]
    reference["canonicalName"] = donor["display_name"]
    reference["beforeSha256"] = identities.record_sha256(donor)
    with pytest.raises(ValueError, match="exact existing donor and recipient"):
        apply()
    reference["restoreItfName"] = "First Player"
    assert apply() == [{**donor, "display_name": "First Player", "presentation_name": "First Player",
                        "dob": "", "wta_id": "", "wta_name": "", "aliases": ["Historical Alias"]}, replacement]
    reference["restoreItfName"] = "Different Player"
    with pytest.raises(ValueError, match="exact ITF identity"):
        apply()
    reference["restoreItfName"] = "First Player"
    patch["updates"][0]["transferWtaFrom"]["beforeSha256"] = "e" * 64
    with pytest.raises(ValueError, match="exact existing donor and recipient"):
        apply()


def test_alias_normalization_and_provider_primary_order_do_not_invent_removals():
    rows = [player(1, "Reviewed Player")]
    rows[0]["aliases"] = ["Históricál Alias"]
    rows[0]["additional_wta_ids"] = ["123456"]
    patch = patch_for(rows)
    replacement = patch["updates"][0]["record"]
    replacement.update(aliases=["HISTORICAL ALIAS"], wta_id="123456", additional_wta_ids=["1"])
    assert corrected(rows, patch)[0] == replacement


def isolated_data(tmp_path, monkeypatch):
    monkeypatch.setattr(identities, "ROOT", tmp_path)
    target = tmp_path / "cloudflare/.local/collector-runs/fixture/data"
    target.mkdir(parents=True)
    rows = [player(1, "Reviewed Player"), player(2, "Automatically Discovered Player")]
    path = target / "player_aliases_wta_itf.json"
    path.write_text(json.dumps(rows) + "\n", encoding="utf-8")
    for name in RANKING_FILENAMES:
        (target / name).write_text("week_date,id,rank,points,player,country,dob\n", encoding="utf-8")
    with (target / RANKING_FILENAMES[-1]).open("a", encoding="utf-8") as output:
        output.write("2026-11-09,1,1,1000,Reviewed Player,ARG,\n")
    for name in MATCH_SOURCES:
        header = "matchId,date,tournamentId,winnerId,winnerName,loserId,loserName\n"
        (target / name).write_text(header, encoding="utf-8")
    return target, path, rows, hashlib.sha256(path.read_bytes()).hexdigest()


def apply(target, patch, registry_hash):
    return identities.apply_identity_patch(target, patch, accepted_source_version=SOURCE,
                                           registry_sha256=registry_hash, source_revision=REVISION)


def test_only_isolated_collector_data_can_be_patched(tmp_path, monkeypatch):
    target, path, rows, registry_hash = isolated_data(tmp_path, monkeypatch)
    patch = patch_for(rows, registry_hash)
    result = apply(target, patch, registry_hash)
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert result["updated"] == 1
    assert result["registrySha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert updated[1] == rows[1]
    with pytest.raises(ValueError, match="isolated collector"):
        apply(tmp_path / "data", patch, registry_hash)


def test_rank_source_ids_remain_valid_and_failures_do_not_change_registry_bytes(tmp_path, monkeypatch):
    target, path, rows, registry_hash = isolated_data(tmp_path, monkeypatch)
    original = path.read_bytes()
    patch = patch_for(rows, registry_hash)
    patch["updates"][0]["record"]["wta_id"] = ""
    with pytest.raises(ValueError):
        apply(target, patch, registry_hash)
    assert path.read_bytes() == original
    patch = patch_for(rows, registry_hash)
    path.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="accepted raw registry"):
        apply(target, patch, registry_hash)
    assert path.read_bytes() == original + b" "


def test_concurrent_local_change_is_preserved_instead_of_overwritten(tmp_path, monkeypatch):
    target, path, rows, registry_hash = isolated_data(tmp_path, monkeypatch)
    concurrent = path.read_bytes() + b" "
    monkeypatch.setattr(identities, "validate_matches", lambda *args: path.write_bytes(concurrent))
    with pytest.raises(ValueError, match="changed during validation"):
        apply(target, patch_for(rows, registry_hash), registry_hash)
    assert path.read_bytes() == concurrent
    assert all(file.suffix in {".csv", ".json"} for file in target.iterdir())


def test_git_identity_hash_reads_the_exact_reviewed_blob_without_a_shell(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=b"reviewed registry bytes\n")

    monkeypatch.setattr(identities.subprocess, "run", run)
    assert identities.git_identity_hash(REVISION) == hashlib.sha256(b"reviewed registry bytes\n").hexdigest()
    assert calls[0][0] == ["git", "show", REVISION + ":data/player_aliases_wta_itf.json"]
    assert not calls[0][1].get("shell")
    with pytest.raises(ValueError):
        identities.git_identity_hash("HEAD; injected")
