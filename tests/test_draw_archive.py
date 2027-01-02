from datetime import date, datetime, timedelta

import pytest
import requests

from cloudflare.build_draw_archive import (
    build,
    build_itf,
    fill_itf_archive,
    fill_wta_entries,
    itf_draw,
    wta_api_draw,
    wta_page_draw,
)
from cloudflare.draw_archive import bracket, check_draw, read_archive, read_index, write_archive
from cloudflare.draw_archive_browser import aligned_draw, apply_sheets, compare, page_url, parse_response, targets
from cloudflare.draw_archive_itf import collect_itf, compare_slam_sheet, known_slam_ids, slam_checks
from cloudflare.draw_archive_sources import PublisherUnavailable, Source, load, save
from cloudflare.draw_archive_wta import parse_page
from cloudflare.itf_season_archive import apply_event, verify_sheet
from cloudflare.match_history import match_lookup, read_history, save_history
from cloudflare.weekly_draw_archive import import_retired
from time_utils import utc_now


def player(pid):
    return {"wta_id": str(pid), "name": f"Player {pid}", "country": "ARG"}


def test_archived_qualifying_sections_preserve_byes_and_scores(tmp_path):
    a, b, c, d, e, f = [player(i) for i in range(1, 7)]
    rounds = [
        [["RS008", [a, None], 0, "", True], ["RS009", [b, c], 1, "76(4) 60", False],
         ["RS010", [d, e], 0, "64 62", False], ["RS011", [None, f], 1, "", True]],
        [["RS004", [a, c], 0, "W/O", False], ["RS005", [d, f], 1, "46 61 10-8", False]],
    ]
    qualifying = bracket("wta", rounds, "QS")
    event = {"name": "Example", "start": "2016-01-03", "end": "2016-01-09", "country": "CHN",
             "surface": "Hard", "draws": {"QS": qualifying}}
    archive = {"wta-2016-100": event}
    write_archive(archive, tmp_path)
    assert read_archive(tmp_path) == archive
    _, _, matches, lookup = read_history(tmp_path, 2016)
    assert [row[5] for row in matches] == ["76(4) 60", "64 62", "W/O", "46 61 10-8"]
    assert lookup["wta:1"] == [2]
    assert lookup["wta:3"] == [0, 2]
    files = {path: path.read_bytes() for path in tmp_path.rglob("*.gz")}
    write_archive(archive, tmp_path)
    assert all(path.read_bytes() == data for path, data in files.items())
    path = tmp_path / "2016-01.json.gz"
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ValueError, match="hash mismatch"):
        read_archive(tmp_path)
    rounds[1][0][1] = [a, b]
    with pytest.raises(ValueError, match="advance"):
        bracket("wta", rounds, "QS")


def test_wta_parser_separates_singles_and_qualifying_and_rejects_wrong_edition():
    def row(pid, games):
        return (f'<tr class="match-table__row"><td><a data-player-id="{pid}">'
                f'<span class="match-table__player-fullname">A. Player{pid}</span></a></td>'
                f'<td class="match-table__score-cell js-score-set-1a">{games}</td></tr>')

    def section(code):
        return (f'<div data-event-type="{code}"><div class="js-draw-round">'
                f'<div class="js-match-status js-match-0100-2016-{code}001" data-winner-id="2">'
                f'<table>{row(1, 3)}{row(2, 6)}</table></div></div></div>')

    raw = "".join(section(code) for code in ("LS", "LD", "RS")).encode()
    data = parse_page(raw, 100, 2016)
    assert set(data) == {"LS", "RS"}
    assert data["LS"]["rounds"][0][0][2:4] == [1, "63"]
    with pytest.raises(ValueError, match="identifier"):
        parse_page(raw, 100, 2025)


def test_wta_match_feed_cannot_make_up_a_winner_or_missing_position():
    result = {"MatchID": "LS001", "PlayerIDA": "1", "PlayerNameLastA": "One", "PlayerIDB": "2",
              "PlayerNameLastB": "Two", "Winner": "3", "ScoreString": "6-4,7-6(2)"}
    assert wta_api_draw([result], "MDS")[1] == [[[1, "64 76(2)"]]]
    with pytest.raises(ValueError, match="Unresolved"):
        wta_api_draw([{**result, "Winner": "0"}], "MDS")
    with pytest.raises(ValueError, match="round shape"):
        wta_api_draw([result, {**result, "MatchID": "LS002"}], "MDS")
    tiebreak = {**result, "ScoreString": "6-4,2-6,1-0(6)"}
    assert wta_api_draw([tiebreak], "MDS")[1] == [[[1, "64 26 10-6"]]]


@pytest.mark.parametrize(("winner", "score"), [("5", "41 Ret'd"), ("5", "4-1"), ("4", "4-1 Ret'd")])
def test_wta_draw_uses_confirmed_retirement_after_matching_the_winner(winner, score):
    a, b = player(1), player(2)
    side = 0 if winner == "4" else 1
    page = {"rounds": [[["RS001", [a, b], side, "41", False]]]}
    feed = [{"MatchID": "RS001", "PlayerIDA": "1", "PlayerIDB": "2", "Winner": winner, "ScoreString": score}]
    assert wta_page_draw(page, feed, "QS")[1] == [[[side, "41 RET"]]]


def test_wta_page_fills_missing_entry_codes_by_player_without_overwriting_the_draw():
    a, b, c = player(1), player(2), {**player(3), "entry": "LL"}
    a["seed"] = "1"
    page = {"rounds": [
        [["LS002", [a, None], 0, "", True], ["LS003", [b, c], 0, "60 60", False]],
        [["LS001", [a, b], 0, "63 64", False]],
    ]}
    feed = [
        {"MatchID": "LS001", "PlayerIDA": "1", "PlayerIDB": "2", "EntryTypeA": "Wc",
         "EntryTypeB": "", "Winner": "2", "ScoreString": "6-3,6-4"},
        {"MatchID": "LS003", "PlayerIDA": "2", "PlayerIDB": "3", "EntryTypeA": "Q",
         "EntryTypeB": "Wc", "Winner": "2", "ScoreString": "6-0,6-0"},
    ]
    roster, _ = wta_page_draw(page, feed, "MDS")
    assert roster == [
        [1, "Player 1", "ARG", "1", "Wc"], None,
        [2, "Player 2", "ARG", "", "Q"], [3, "Player 3", "ARG", "", "LL"],
    ]
    feed[0]["EntryTypeB"] = "Ll"
    roster, _ = wta_page_draw(page, feed, "MDS")
    assert roster[2] == [2, "Player 2", "ARG"]


def test_wta_entry_codes_are_local_to_each_draw_when_the_identity_is_shared():
    shared = [1, "Player 1", "ARG"]
    main = [[shared], []]
    qualifying = [[shared], []]
    rows = [
        {"MatchID": "RS001", "PlayerIDA": "1", "EntryTypeA": "Wc"},
        {"MatchID": "LS001", "PlayerIDB": "1", "EntryTypeB": "Q"},
    ]
    fill_wta_entries(main, rows, "MDS")
    assert qualifying[0][0] == [1, "Player 1", "ARG"]
    fill_wta_entries(qualifying, rows, "QS")
    assert main[0][0] == [1, "Player 1", "ARG", "", "Q"]
    assert qualifying[0][0] == [1, "Player 1", "ARG", "", "Wc"]


def test_wta_rebuild_keeps_verified_codes_when_a_later_feed_omits_them(tmp_path, monkeypatch):
    monkeypatch.setattr("cloudflare.build_draw_archive.CACHE", tmp_path)
    monkeypatch.setattr("cloudflare.build_draw_archive.SOURCE", tmp_path / "source")
    event = {"year": 2026, "tournamentGroup": {"id": 100, "name": "Example"}, "level": "WTA 250",
             "startDate": "2026-01-05", "endDate": "2026-01-11", "countryCode": "ARG", "country": "Argentina"}
    row = {"MatchID": "LS001", "PlayerIDA": "1", "PlayerNameLastA": "One", "PlayerIDB": "2",
           "PlayerNameLastB": "Two", "Winner": "2", "ScoreString": "6-4,6-2", "EntryTypeA": "Q"}
    save(tmp_path / "wta-events.json", [event])
    path = tmp_path / "matches-2026-100.json"
    save(path, {"matches": [row]})
    root = tmp_path / "archive"
    build(root)
    save(path, {"matches": [{**row, "EntryTypeA": "", "EntryTypeB": "Wc"}]})
    build(root)
    roster = read_archive(root)["wta-2026-100"]["draws"]["MDS"][0]
    assert [p[4] for p in roster] == ["Q", "Wc"]


def test_withdrawal_after_a_bye_does_not_send_the_withdrawn_player_to_the_next_round():
    a, b = player(1), player(2)
    page = {"rounds": [
        [["RS008", [a, None], 1, "", True], ["RS009", [None, b], 1, "", True]],
        [["RS004", [None, b], 1, "", True]],
    ]}
    assert wta_page_draw(page, [], "QS")[1] == [[[], None], [None]]
    page["rounds"][1][0] = ["RS004", [a, b], 1, "60 63", False]
    assert wta_page_draw(page, [], "QS")[1] == [[None, None], [[1, "60 63"]]]


def test_slam_recheck_keeps_a_conflicting_sheet_for_review(tmp_path, monkeypatch):
    monkeypatch.setattr("cloudflare.build_draw_archive.SOURCE", tmp_path / "source")
    monkeypatch.setattr("cloudflare.draw_archive_itf.CACHE", tmp_path)
    key = "w-sl-gbr-2026-001"
    info = {"key": key, "type": "MDS", "name": "Wimbledon", "start_date": "2026-06-29",
            "end_date": "2026-07-12", "country": "GBR"}
    teams = [{"players": [{"playerId": 800001, "familyName": "One"}], "isWinner": True,
              "scores": [{"score": 6}, {"score": 6}]},
             {"players": [{"playerId": 800002, "familyName": "Two"}], "isWinner": False,
              "scores": [{"score": 4}, {"score": 3}]}]
    data = {"koGroups": [{"rounds": [{"matches": [{"teams": teams, "playStatusCode": "PC"}]}]}]}
    path = tmp_path / "source" / "itf-123_M_0.json"
    save(path, {"info": info, "data": data})
    draw = itf_draw(data, "MDS")
    previous = {key: {"draws": {"MDS": draw}}}
    events, problems = {}, {}
    build_itf(events, problems, previous)
    assert events[key]["draws"]["MDS"] == draw
    assert not problems
    compare_slam_sheet(path, previous, key, "MDS")
    assert load(tmp_path / "itf-slam-review.json")[f"{key}:MDS"]["status"] == "matched"
    draw[1][0][0][1] = "64 62"
    events.clear()
    build_itf(events, problems, previous)
    assert key not in events
    assert "itf-123_M_0.json" in problems[f"{key}:MDS"]
    compare_slam_sheet(path, previous, key, "MDS")
    assert load(tmp_path / "itf-slam-review.json")[f"{key}:MDS"] == {
        "status": "different", "sheet": path.name, "roster_differs": False, "rounds_differ": True,
    }


def test_itf_fill_saves_the_original_tiebreak_and_preserves_a_conflicting_result(tmp_path):
    key = "w-sl-gbr-2026-001"
    info = {"key": key, "type": "MDS", "name": "Wimbledon", "start_date": "2026-06-29",
            "end_date": "2026-07-12", "country": "GBR"}
    teams = [{"players": [{"playerId": 800001, "familyName": "One"}, None], "isWinner": True,
              "scores": [{"score": 7}, {"score": 6}]},
             {"players": [{"playerId": 800002, "familyName": "Two"}, None], "isWinner": False,
              "scores": [{"score": 6, "losingScore": 4}, {"score": 3}]}]
    data = {"koGroups": [{"rounds": [{"matches": [{"teams": teams, "playStatusCode": "PC",
                                                   "matchId": 123, "playedOn": "2026-07-12"}]}]}]}
    path = tmp_path / "itf-123_M_0.json"
    save(path, {"info": info, "data": data})
    root = tmp_path / "archive"
    archive = {}
    assert fill_itf_archive(archive, [path], root) == ([(key, "MDS")], {})
    assert read_archive(root) == archive
    score = archive[key]["draws"]["MDS"][1][0][0]
    assert score == [0, "76(4) 63"]
    score[1] = "76 63"
    assert fill_itf_archive(archive, [path], root) == ([(key, "MDS")], {})
    assert read_archive(root)[key]["draws"]["MDS"][1] == [[[0, "76(4) 63"]]]
    assert fill_itf_archive(archive, [path], root) == ([], {})
    winner, = match_lookup(root, "itf:800001", 2026)
    loser, = match_lookup(root, "itf:800002", 2026)
    assert winner == loser
    assert winner[-1][5:8] == ["76(4) 63", "2026-07-12", "123"]
    teams[1]["scores"][1]["score"] = 4
    save(path, {"info": info, "data": data})
    changed, problems = fill_itf_archive(archive, [path], root)
    assert not changed and f"{key}:MDS" in problems
    assert read_archive(root) == archive


def test_history_replaces_only_the_draw_now_available_from_itf(tmp_path):
    root = tmp_path / "archive"
    key = "w-itf-arg-2016-001"
    event = {"name": "Example", "start": "2016-01-04", "end": "2016-01-10", "country": "ARG",
             "surface": "Clay", "draws": {"QS": [[[1, "One", "ARG"], [2, "Two", "ARG"]], [[[0, "64 62"]]]]}}
    archive = {key: event}
    write_archive(archive, root)
    (tmp_path / "itf_matches_2016.csv").write_text(
        "tournamentId;tournamentName;date;surface;tournamentCountry;draw;roundId;roundDesc;"
        "winnerId;winnerName;winnerCountry;loserId;loserName;loserCountry;result;matchId\n"
        "123;Example;2016-01-04;Clay;Argentina;M;5;Final;1;One;ARG;3;Three;ARG;6-0 6-0;101\n"
        "123;Example;2016-01-04;Clay;Argentina;Q;1;First;1;One;ARG;2;Two;ARG;6-4 6-2;102\n",
        encoding="utf-8",
    )
    refs = {key: ("123", {})}
    save_history(archive, root, read_index(root), refs=refs, legacy_dir=tmp_path)
    write_archive(archive, root, history_refs=refs)
    assert [(e[0], row[1]) for e, _, _, row in match_lookup(root, "itf:1", 2016)] == [
        (key, "QS"), ("legacy-itf-2016-123-2016-01-04", "MDS")
    ]
    event["draws"]["MDS"] = [[[1, "One", "ARG"], [3, "Three", "ARG"]], [[[0, "60 60"]]]]
    write_archive(archive, root)
    assert [e[0] for e, _, _, _ in match_lookup(root, "itf:1", 2016)] == [key, key]


def test_itf_keeps_the_official_score_and_rejects_doubles():
    teams = [{"players": [{"playerId": 800001, "familyName": "One"}], "isWinner": True,
              "scores": [{"score": 6, "losingScore": 5}, {"score": 7}, {"score": 10}]},
             {"players": [{"playerId": 800002, "familyName": "Two"}], "isWinner": False,
              "scores": [{"score": 7}, {"score": 6, "losingScore": 4}, {"score": 8}]}]
    sheet = {"koGroups": [{"rounds": [{"matches": [{"teams": teams, "playStatusCode": "PC"}]}]}]}
    assert itf_draw(sheet, "MDS")[1] == [[[0, "67(5) 76(4) 10-8"]]]
    teams[0]["scores"][0]["losingScore"] = 0
    assert itf_draw(sheet, "MDS")[1] == [[[0, "67(0) 76(4) 10-8"]]]
    teams[0]["players"].append({"playerId": 800003})
    with pytest.raises(ValueError, match="doubles"):
        itf_draw(sheet, "MDS")


def test_itf_qualifying_keeps_unplayed_matches_and_empty_sections():
    players = [{"players": [{"playerId": i, "familyName": str(i)}], "isWinner": False} for i in (1, 2)]
    empty = {"players": [], "isWinner": False}
    matches = [
        {"teams": players, "playStatusCode": "NP"},
        {"teams": [empty, empty], "playStatusCode": "TP"},
    ]
    sheet = {"koGroups": [{"rounds": [{"matches": matches}]}]}
    draw = itf_draw(sheet, "QS")
    check_draw(draw, "QS")
    assert draw[1] == [[[], None]]
    matches[0]["playStatusCode"] = "TP"
    with pytest.raises(ValueError, match="Unresolved match"):
        itf_draw(sheet, "QS")
    matches[0] = matches[1]
    with pytest.raises(ValueError, match="Empty ITF singles draw"):
        itf_draw(sheet, "QS")


def test_reconstructed_qualifying_results_preserve_unknown_slot_order(tmp_path):
    roster = [[1, "First", "ARG"], [2, "Second", "BRA"]]
    matches = [["Qualifying round 2", 1, 2, "63 46 10-7"]]
    draw = [roster, [], matches, "reconstructed"]
    event = {"name": "W15 Example", "start": "2025-05-26", "end": "2025-06-01", "country": "TUR",
             "surface": "Hard", "draws": {"QS": draw}}
    archive = {"w-itf-tur-2025-019": event}
    write_archive(archive, tmp_path)
    assert read_archive(tmp_path) == archive
    with pytest.raises(ValueError, match="draw size"):
        check_draw(draw[:3], "QS")
    with pytest.raises(ValueError, match="additional singles match"):
        check_draw([roster, [], [["Qualifying round 2", 1, 3, "63 46 10-7"]], "reconstructed"], "QS")


@pytest.mark.parametrize("failure", ["blocked", "timeout", "unavailable"])
def test_itf_block_is_saved_and_prevents_another_request(tmp_path, monkeypatch, failure):
    monkeypatch.setattr("cloudflare.draw_archive_sources.CACHE", tmp_path)
    calls = []

    def request(*args, **kwargs):
        calls.append(args)
        if failure == "timeout":
            raise requests.Timeout()
        if failure == "unavailable":
            return type("Response", (), {"content": b"", "headers": {"Retry-After": "7200"}, "status_code": 503})()
        return type("Response", (), {"content": b"<html>blocked</html>", "headers": {}, "status_code": 200})()

    for _ in range(2):
        source = Source("itf", 0)
        source.session.get = request
        with pytest.raises(PublisherUnavailable):
            source.get("https://example.invalid/")
    assert len(calls) == 1


def test_itf_wait_retries_same_draw_after_30_seconds(tmp_path, monkeypatch):
    monkeypatch.setattr("cloudflare.draw_archive_sources.CACHE", tmp_path)
    source = Source("itf", 30, retry=True)
    calls = []

    def request(url, params, timeout):
        calls.append((url, params))
        if len(calls) == 1:
            return type("Response", (), {"content": b"<html>blocked</html>", "headers": {}, "status_code": 200})()
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"koGroups":[]}'
        return response

    def wait(path):
        pause = load(path)
        remaining = datetime.fromisoformat(pause["until"]) - utc_now()
        assert timedelta(seconds=29) < remaining <= timedelta(seconds=30)
        save(path, {**pause, "until": utc_now().isoformat()})
        source.next_request = 0

    monkeypatch.setattr(source.session, "get", request)
    monkeypatch.setattr("cloudflare.draw_archive_sources.wait_for_retry", wait)
    assert source.get("https://example.invalid/", {"tournamentId": 123}) == {"koGroups": []}
    assert len(calls) == 2 and calls[0] == calls[1]
    assert not source.pause_file.exists()


def test_itf_draw_request_uses_saved_tournament_id_only_if_unambiguous(tmp_path):
    key = "w-sl-usa-2026-001"
    archive = {key: {"name": "US Open", "start": "2026-08-30", "end": "2026-09-13"}}
    path = tmp_path / "matches.csv"
    rows = "tournamentName,date,tournamentId\nUS Open,2026-08-24,123\nUS Open,2025-08-30,999\n"
    path.write_text(rows, encoding="utf-8")
    assert known_slam_ids(archive, path) == {key: "123"}
    path.write_text(rows + "US Open,2026-08-30,456\n", encoding="utf-8")
    assert known_slam_ids(archive, path) == {}


def test_browser_draw_rejects_wrong_edition_and_preserves_match_results():
    url = ("https://www.world.tennis/tennis/api/TournamentApi/GetDrawsheet?"
           "eventClassificationCode=M&matchTypeCode=S&tourType=N&tournamentId=123&weekNumber=0")
    assert parse_response(url, {"koGroups": [{}]}, "123")[:2] == ("MDS", "123")
    with pytest.raises(ValueError, match="tournament ID"):
        parse_response(url, {"koGroups": [{}]}, "999")
    a = [1, "One", "ARG"]
    b = ["crt-01234", "Jane Doe", "USA"]
    previous = [[a, b], [[[0, "64 62"]]]]
    official = [[[2, "DOE, Jane", "USA"], a], [[[1, "64 62"]]]]
    assert compare(previous, official, "MDS") == 0
    official[1][0][0][1] = "64 63"
    with pytest.raises(ValueError, match="results differ"):
        compare(previous, official, "MDS")


def test_itf_season_uses_historical_calendar_link_and_compares_legacy_results(tmp_path):
    key = "w-itf-usa-04a-2024"
    link = f"/en/tournament/w75plush-vero-beach-fl/usa/2024/{key}/"
    event = {"name": "W75+H Vero Beach, FL", "country": "USA", "tournamentLink": link}
    assert page_url(key, event) == f"https://www.world.tennis{link}draws-and-results/"
    teams = [
        {"players": [{"playerId": 1, "familyName": "One"}], "isWinner": True,
         "scores": [{"score": 6}, {"score": 3}]},
        {"players": [{"playerId": 2, "familyName": "Two"}], "isWinner": False,
         "scores": [{"score": 0}, {"score": 0}]},
    ]
    match = {"matchId": 45, "teams": teams, "playStatusCode": "PC", "resultStatusCode": "RET"}
    sheet = {"info": {"event_id": "123", "type": "MDS", "key": key, "name": event["name"],
                      "country": "USA", "start_date": "2024-01-22", "end_date": "2024-01-28"},
             "data": {"koGroups": [{"rounds": [{"matches": [match]}]}]}}
    previous = {("123", "MDS"): {"45": ("1", "2", "6-0 3-0 ret.")}}
    draw, _, count = verify_sheet(sheet, previous)
    assert count == 1 and draw[1] == [[[0, "60 30 RET"]]]
    archive = {}
    apply_event(tmp_path, archive, key, [sheet], previous, {})
    assert read_archive(tmp_path)[key]["draws"]["MDS"] == draw
    with pytest.raises(ValueError, match="round-trip failure"):
        write_archive({key: {**archive[key], "tournamentLink": link}}, tmp_path)
    assert read_archive(tmp_path) == archive
    previous["123", "MDS"]["45"] = ("1", "2", "6-0 4-0 ret.")
    with pytest.raises(ValueError, match="Score differs"):
        verify_sheet(sheet, previous)
    match["resultStatusCode"] = None
    teams[0]["scores"][1]["score"] = 7
    teams[1]["scores"][1].update(score=6, losingScore=0)
    previous["123", "MDS"]["45"] = ("1", "2", "6-0 7-6")
    assert verify_sheet(sheet, previous)[0][1] == [[[0, "60 76(0)"]]]
    previous["123", "MDS"]["45"] = ("1", "2", "6-0 7-6(3)")
    with pytest.raises(ValueError, match="Score differs"):
        verify_sheet(sheet, previous)


def test_itf_review_accepts_only_the_recorded_status_and_verified_replacement(monkeypatch):
    teams = [
        {"players": [{"playerId": 1, "familyName": "One"}], "isWinner": True, "scores": []},
        {"players": [{"playerId": 2, "familyName": "Two"}], "isWinner": False, "scores": []},
    ]
    match = {"matchId": 1174660764, "teams": teams, "playStatusCode": "PC", "resultStatusCode": "RET"}
    sheet = {"info": {"event_id": "123", "type": "QS", "key": "w-itf-tun-2024-004"},
             "data": {"koGroups": [{"rounds": [{"matches": [match]}]}]}}
    previous = {("123", "QS"): {"1174660764": ("1", "2", "W/O")}}
    assert verify_sheet(sheet, previous)[0][1] == [[[0, "RET"]]]
    match["resultStatusCode"] = "DEF"
    with pytest.raises(ValueError, match="Score differs"):
        verify_sheet(sheet, previous)
    match["resultStatusCode"] = "RET"
    monkeypatch.setattr("cloudflare.itf_season_archive.load_player_rows", lambda path: [
        {"itf_id": "800000002", "additional_itf_ids": ["800000003"], "display_name": "Two"}
    ])
    teams[1]["players"][0]["playerId"] = 800000002
    previous["123", "QS"]["1174660764"] = ("1", "800000003", "W/O")
    assert verify_sheet(sheet, previous)[0][0][1][0] == 800000002
    previous["123", "QS"]["1174660764"] = ("1", "800000004", "W/O")
    with pytest.raises(ValueError, match="conflicting players"):
        verify_sheet(sheet, previous)


def test_huamantla_qualifying_reconstructs_only_the_empty_bye():
    def team(player_id, winner):
        return {"players": [{"playerId": player_id, "familyName": str(player_id)}] if player_id else [None],
                "scores": [], "isWinner": winner}

    def bye(match_id, player_id=None):
        return {"matchId": match_id, "teams": [team(player_id, True), team(None, False)],
                "playStatusCode": "NP", "resultStatusCode": "BYE"}

    first = [bye(i) for i in range(16)]
    first[12] = bye(1182978655)
    first[13] = bye(1182978656, 800694423)
    second = [bye(i + 16) for i in range(8)]
    second[6] = {"matchId": 1182978641, "teams": [team(800660458, False), team(800694423, True)],
                 "playStatusCode": "NP", "resultStatusCode": "WO"}
    sheet = {"info": {"event_id": "1100196901", "type": "QS", "key": "w-itf-mex-2024-005"},
             "data": {"koGroups": [{"rounds": [{"matches": first}, {"matches": second}]}]}}
    draw, _, count = verify_sheet(sheet, {})
    assert count == 1 and draw[3] == "reconstructed"
    assert draw[0][24][0] == 800660458 and draw[1][1][6] == [1, "W/O"]
    assert first[12]["teams"][0]["players"] == [None]
    first[12] = bye(1182978655, 800000001)
    with pytest.raises(ValueError, match="Unexpected Huamantla walkover"):
        verify_sheet(sheet, {})


def test_browser_matches_a_registered_alias_only_to_its_itf_id(monkeypatch):
    from canonical_data import PlayerIdentityIndex

    identities = PlayerIdentityIndex([{
        "display_name": "Jane Doe", "aliases": ["J. Smith"], "country": "USA",
        "wta_id": "123", "itf_id": "800123456",
    }])
    monkeypatch.setattr("cloudflare.draw_archive_browser.player_identities", lambda: identities)
    original = [[["crt-01234", "J. Smith", "USA"], [2, "Opponent", "GBR"]], [[[0, "64 62"]]]]
    official = [[[800123456, "DOE, Jane", "USA"], [2, "Opponent", "GBR"]], [[[0, "64 62"]]]]
    assert compare(original, official, "MDS") == 0
    official[0][0][0] = 800654321
    with pytest.raises(ValueError, match="Unmatched entrant"):
        compare(original, official, "MDS")


def test_slam_only_collection_uses_the_two_distinct_1977_australian_open_pages(tmp_path, monkeypatch):
    monkeypatch.setattr("cloudflare.draw_archive_itf.CACHE", tmp_path)
    january, december = "w-sl-aus-01a-1977-january", "w-sl-aus-01a-1977"
    edition = {"name": "Australian Open", "country": "AUS", "start": "1977-01-03", "end": "1977-01-09",
               "surface": "Grass", "draws": {"MDS": []}}
    archive = {
        january: edition,
        december: {**edition, "start": "1977-12-19", "end": "1977-12-31"},
        "w-itf-arg-2025-001": {"draws": {"MDS": [[], [], [], "reconstructed"]}},
    }
    assert {key for _, key in targets(archive, slams_only=True)} == {january, december}
    assert page_url(january, edition).endswith("/1977/w-sl-aus-01a-1977/draws-and-results/")
    assert page_url(december, archive[december]).endswith("/1977/w-sl-aus-02a-1977/draws-and-results/")
    assert "/australian-championships/" in page_url("w-sl-aus-01a-1968", edition)
    assert "/2023/w-sl-aus-01a-2023/" in page_url("w-sl-aus-2023-001", edition)
    assert "/2024/w-sl-aus-2024-001/" in page_url("w-sl-aus-2024-001", edition)


def test_historical_draws_use_french_open_url_and_validate_match_order():
    key = "w-sl-fra-01a-2000"
    event = {"name": "Roland Garros", "country": "FRA", "start": "2000-05-29", "end": "2000-06-11"}
    assert page_url(key, event).endswith(f"/french-open/fra/2000/{key}/draws-and-results/")

    def match(winner, loser):
        return {"playStatusCode": "PC", "teams": [
            {"players": [{"playerId": winner, "familyName": str(winner)}], "isWinner": True,
             "scores": [{"score": 6}, {"score": 6}]},
            {"players": [{"playerId": loser, "familyName": str(loser)}], "isWinner": False,
             "scores": [{"score": 4}, {"score": 2}]},
        ]}

    rounds = [{"matches": [match(1, 2), match(4, 3)]}, {"matches": [match(1, 4)]}]
    sheet = {"koGroups": [{"rounds": rounds}]}
    original = itf_draw(sheet, "MDS")
    rounds[0]["matches"].reverse()
    assert aligned_draw(sheet, "MDS", original) == original
    rounds[1]["matches"] = [match(1, 3)]
    with pytest.raises(ValueError, match="Unconfirmed match order"):
        aligned_draw(sheet, "MDS", original)


@pytest.mark.parametrize("key, score", [
    ("w-sl-gbr-01a-2000", "64 62"),
    ("w-sl-aus-2026-001", "64 42 RET"),
    ("w-sl-gbr-2026-001", "64 63"),
])
def test_reviewed_draw_survives_itf_reimports_without_locking_the_other_draw(tmp_path, monkeypatch, key, score):
    monkeypatch.setattr("cloudflare.draw_archive_browser.SOURCE", tmp_path / "source")
    monkeypatch.setattr("cloudflare.draw_archive_browser.REPORT", tmp_path / "report.json")
    monkeypatch.setattr("cloudflare.draw_archive_itf.CACHE", tmp_path)
    year = key.split("-")[4 if "01a" in key else 3]
    info = {"key": key, "type": "QS", "name": "Wimbledon", "start_date": f"{year}-06-26",
            "end_date": f"{year}-07-09", "country": "GBR", "event_id": "123"}
    original = [[[1, "One", "GBR"], [2, "Two", "USA"]], [[[0, score]]]]
    archive = {key: {"start": info["start_date"], "end": info["end_date"], "name": info["name"],
                     "country": "GBR", "surface": "Grass", "draws": {"QS": original, "MDS": original}}}
    teams = [
        {"players": [{"playerId": 2, "familyName": "Two"}], "isWinner": False,
         "scores": [{"score": 4}, {"score": 2}]},
        {"players": [{"playerId": 1, "familyName": "One"}], "isWinner": True,
         "scores": [{"score": 6}, {"score": 6}]},
    ]
    sheet = {"info": info, "data": {"koGroups": [{"rounds": [{"matches": [
        {"teams": teams, "playStatusCode": "PC"},
    ]}]}]}}
    report = {}
    apply_sheets(archive, key, [sheet], report)
    assert report[f"{key}:QS"]["status"] == "archive_retained"
    assert archive[key]["draws"]["QS"][0][0][0] == 1
    assert archive[key]["draws"]["QS"][1][0][0][1] == score
    path = tmp_path / "source" / report[f"{key}:QS"]["sheet"]
    assert fill_itf_archive(archive, [path], tmp_path / "archive") == ([], {})
    assert slam_checks(archive, {}) == {(key, "MDS")}


def test_itf_fills_known_gaps_before_blocked_calendar_and_skips_archived_draws(tmp_path, monkeypatch):
    complete, partial, olympic = "w-itf-arg-2026-001", "w-itf-arg-2026-002", "w-ol-fra-01a-2024"
    events = {key: {"tournamentKey": key, "startDate": "2026-01-05"} for key in (complete, partial)}
    events[olympic] = {"tournamentKey": olympic, "startDate": "2024-07-29"}
    archived = {complete: {"draws": {"MDS": [], "QS": []}}, partial: {"draws": {"MDS": []}}}
    archived[partial]["draws"]["QS"] = [[[1, "First", "ARG"], [2, "Second", "BRA"]], [], [
        ["Qualifying round 2", 1, 2, "64 62"]
    ], "reconstructed"]
    us_open = "w-sl-usa-2020-001"
    events[us_open] = {"tournamentKey": us_open, "startDate": "2020-08-31"}
    archived[us_open] = {"draws": {"MDS": []}}
    wimbledon = "w-sl-gbr-2025-001"
    archived[wimbledon] = {"name": "Wimbledon", "start": "2025-06-30", "end": "2025-07-13",
                           "country": "GBR", "surface": "Grass", "draws": {"MDS": [], "QS": []}}
    save(tmp_path / "majors-itf-export.json", {
        us_open: archived[us_open], wimbledon: {"draws": {"MDS": []}},
    })
    calls = []

    def blocked_calendar(source, year):
        raise PublisherUnavailable("calendar unavailable")

    monkeypatch.setattr("cloudflare.draw_archive_itf.CACHE", tmp_path)
    monkeypatch.setattr("cloudflare.draw_archive_itf.SOURCE", tmp_path / "source")
    monkeypatch.setattr("cloudflare.draw_archive_itf.saved_events", lambda today: events)
    monkeypatch.setattr("cloudflare.draw_archive_itf.known_slam_ids", lambda archived, path: {})
    monkeypatch.setattr("cloudflare.draw_archive_itf.read_archive", lambda: archived)
    monkeypatch.setattr("cloudflare.draw_archive_itf.calendar", blocked_calendar)
    monkeypatch.setattr("cloudflare.draw_archive_itf.filters", lambda source, key: ("123", ["M", "Q"]))
    def get_sheet(source, row, tid, code, week):
        calls.append((row["tournamentKey"], code))
        path = tmp_path / "sheet.json"
        save(path, {"data": {}})
        return path

    monkeypatch.setattr("cloudflare.draw_archive_itf.get_sheet", get_sheet)
    with pytest.raises(PublisherUnavailable):
        collect_itf(date(2026, 12, 31))
    assert calls == [(wimbledon, "Q"), (partial, "Q"), (olympic, "M")]
    calls.clear()
    with pytest.raises(PublisherUnavailable):
        collect_itf(date(2026, 12, 31), verify_sources=True)
    assert calls[:3] == [(wimbledon, "Q"), (partial, "Q"), (olympic, "M")]
    assert (wimbledon, "M") in calls[3:]
    assert (us_open, "M") in calls[3:]
    assert (us_open, "Q") not in calls


def test_united_cup_archive_keeps_both_dates_for_opponents_who_meet_again(tmp_path):
    roster = [{**player(i), "pos": str(i), "country": f"AA{chr(64 + i)}"} for i in range(1, 19)]
    games = []
    for group, letter in enumerate("ABCDEF"):
        a, b, c = (str(group * 3 + n) for n in (1, 2, 3))
        games.extend([f"Group {letter}", x, y, "6-4 6-2", False, "2027-01-02"]
                     for x, y in ((a, b), (a, c), (b, c)))
    for label, day, pairs in (("Quarterfinals", "07", [(1, 4), (7, 10), (13, 16), (2, 5)]),
                              ("Semifinals", "09", [(1, 7), (2, 13)]), ("Final", "10", [(1, 2)])):
        games.extend([label, str(a), str(b), "7-5 6-1", False, f"2027-01-{day}"] for a, b in pairs)
    event = {"name": "United Cup", "country": "AUS", "surface": "Hard", "grouped": True, "complete": True,
             "start_date": "2027-01-01", "end_date": "2027-01-10",
             "draws": {"MDS": {"players": roster, "extra": games}}}

    class Client:
        def call(self, method, path, *, fenced):
            return {"from": "2027-01-04", "through": "2027-01-10", "itf": [],
                    "wta": [{"scope": "2084:2027", "event": event}]}

    client = Client()
    assert not import_retired(client, tmp_path, tmp_path)["issues"]
    assert not import_retired(client, tmp_path, tmp_path)["added"]
    _, _, matches, _ = read_history(tmp_path, 2027)
    assert len(matches) == 25
    assert [(row[2], row[6]) for row in matches if row[3:5] == [0, 1]] == [
        ("Group A", "2027-01-02"), ("Final", "2027-01-10"),
    ]


def test_weekly_archive_verifies_results_and_only_reads_retired_draws(tmp_path):
    draw = {"players": [{**player(1), "pos": 1}, {**player(2), "pos": 2}], "draw_size": 2, "num_rounds": 1,
            "matches": [{"round": 1, "match_num": 0, "winner_pos": 2, "score": "64 63"}], "complete": True}
    event = {"start_date": "2026-12-14", "end_date": "2026-12-20", "name": "Example", "country": "ARG",
             "draws": {"MDS": draw, "QS": {**draw, "matches": []}, "MDD": draw}}
    data = {"from": "2026-12-14", "through": "2026-12-20", "wta": [{"scope": "100:2026", "event": event}], "itf": []}
    class Client:
        def call(self, method, path, payload=None, *, fenced):
            assert not fenced
            assert (method, path, payload) == ("GET", "/archive-draws", None)
            return data

    client = Client()
    report = import_retired(client, tmp_path, tmp_path)
    assert len(report["added"]) == len(report["issues"]) == 1
    assert list(read_archive(tmp_path)["wta-2026-100"]["draws"]) == ["MDS"]
    assert [row[5] for *_, row in match_lookup(tmp_path, "wta:2", 2026)] == ["64 63"]
    assert not import_retired(client, tmp_path, tmp_path)["added"]
    event["end_date"] = date(2026, 12, 21).isoformat()
    with pytest.raises(ValueError, match="live"):
        import_retired(client, tmp_path, tmp_path)
