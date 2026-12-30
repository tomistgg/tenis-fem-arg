import pytest
from bs4 import BeautifulSoup

from canonical_data import PlayerIdentityIndex
from united_cup_roster import TEAMS_URL, collect_roster, schedule_players


def page(body: str, year: int = 2028) -> BeautifulSoup:
    return BeautifulSoup(f'<a href="/en/scores/{year}-schedule">Schedule</a>{body}', "html.parser")


def team(country: str) -> str:
    return f"""
        <a class="country-link" href="/en/scores/teams/{country.lower()}">
            <p class="country-name">{country}</p><p class="country-group">Group A</p>
        </a>
    """


def player(name: str, code: str, *, photo: bool = True) -> str:
    image = f'<object data="https://wtafiles.blob.core.windows.net/images/headshots/{code}.jpg"></object>'
    return f'<a class="player-link" href="/en/players/test/{code}">{name}{image if photo else ""}</a>'


def test_roster_discovers_new_edition_and_uses_player_identifiers_not_order_or_team_size():
    pages = {
        TEAMS_URL: page(team("Canada") + team("Spain")),
        TEAMS_URL + "/canada": page(
            player("<span>Anna</span><span>Smith</span>", "123456")
            + player("Bob Smith", "b123", photo=False)
            + player("Marie Martin", "123457", photo=False)
        ),
        TEAMS_URL + "/spain": page(player("Ana Pérez", "123458")),
        "https://www.unitedcup.com/en/players/test/123457": page("WTA Singles Ranking"),
    }
    year, rows = collect_roster(pages.__getitem__, expected_teams=2)
    assert year == 2028
    assert [(row["country"], row["player"], row["wta_id"]) for row in rows] == [
        ("Canada", "Anna Smith", "123456"),
        ("Canada", "Marie Martin", "123457"),
        ("Spain", "Ana Pérez", "123458"),
    ]


def test_incomplete_or_mixed_editions_do_not_return_a_partial_roster():
    pages = {
        TEAMS_URL: page(team("Canada") + team("Spain")),
        TEAMS_URL + "/canada": page(player("Anna Smith", "123456")),
        TEAMS_URL + "/spain": page(player("Ana Pérez", "123458"), year=2027),
    }
    with pytest.raises(ValueError, match="Expected 18 distinct teams"):
        collect_roster(pages.__getitem__)
    with pytest.raises(ValueError, match="Wrong edition"):
        collect_roster(pages.__getitem__, expected_teams=2)
    pages[TEAMS_URL + "/spain"] = page(player("Ana Pérez", "123456"))
    with pytest.raises(ValueError, match="Duplicate WTA"):
        collect_roster(pages.__getitem__, expected_teams=2)


def test_schedule_uses_the_linked_identity_and_presentation_name():
    directory = PlayerIdentityIndex([{
        "player_key": "wta:322638", "country": "ARG", "wta_id": "322638", "itf_id": "800446892",
        "display_name": "Maria Lourdes Carle", "presentation_name": "Lourdes Carlé",
    }])
    roster = [{"wta_id": "322638", "player": "Maria Lourdes Carle", "country": "Argentina", "group": "Group F"}]
    assert schedule_players(roster, directory) == [{
        "wta_id": "322638", "name": "Lourdes Carlé", "country": "ARG", "team": "Argentina", "group": "Group F",
    }]
    with pytest.raises(ValueError, match="Incomplete player mapping"):
        schedule_players(roster, PlayerIdentityIndex([]))
