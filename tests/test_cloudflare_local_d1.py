"""The local rehearsal must reproduce atomic failures and the production transport boundaries."""

import sqlite3

import pytest

from cloudflare import rehearse_import
from cloudflare.local_d1 import LocalD1


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(rehearse_import, "LOCAL", tmp_path)
    with LocalD1(tmp_path / "rehearsal.sqlite", day="2026-11-15", initialize=True) as instance:
        yield instance


def test_local_clock_changes_without_changing_the_real_clock_or_existing_database(client):
    assert not client.is_remote
    assert client.query("SELECT date('now') AS day")["results"] == [{"day": "2026-11-15"}]
    client.day = "2026-11-16"
    assert client.query("SELECT date('now') AS day")["results"] == [{"day": "2026-11-16"}]
    assert client.mutation_writes == 0
    with pytest.raises(ValueError, match="replace"):
        LocalD1(client.path, day=client.day, initialize=True)


def test_constraint_failure_rolls_back_every_statement_in_a_batch(client):
    statements = [
        {"sql": "INSERT INTO wta_snapshots VALUES('wtarg:probe','global','{}','now',NULL)", "params": []},
        {"sql": "INSERT INTO wta_snapshots VALUES('wtarg:probe','invalid','[','now',NULL)", "params": []},
    ]
    with pytest.raises(sqlite3.IntegrityError):
        client.batch(statements)
    assert client.query("SELECT COUNT(*) AS n FROM wta_snapshots WHERE kind='wtarg:probe'")["results"] == [{"n": 0}]
    assert client.mutation_writes == 0


def test_oversized_requests_are_rejected_before_sql_runs(client):
    with pytest.raises(ValueError, match="transport"):
        client.query("SELECT ? AS payload", ["x" * 1_100_000])
    with pytest.raises(ValueError, match="parameter"):
        client.query("SELECT 1", [1] * 101)
    with pytest.raises(ValueError, match="35"):
        client.batch([{"sql": "SELECT 1", "params": []}] * 36)
    assert client.requests == client.mutation_writes == 0


def test_existing_database_can_be_resumed_and_siblings_remain_unchanged(client):
    result = client.query("INSERT INTO wta_snapshots VALUES('wtarg:probe','global','{}','now',NULL)")
    assert result["meta"]["rows_written"] == 1
    assert result["meta"]["size_after"] > 0
    with LocalD1(client.path, day=client.day) as resumed:
        assert resumed.query("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:probe'")["results"] == [
            {"payload_json": "{}"},
        ]
        assert resumed.query("SELECT payload_json FROM wta_snapshots WHERE kind='calendar'")["results"] == [
            {"payload_json": '{"sentinel":"haute_cadence"}'},
        ]
