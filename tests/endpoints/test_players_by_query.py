import pytest

PLAYERS_ENDPOINT = "/players"

# map query params => (db column, ascending)
PLAYER_SORT_OPTIONS = {
    "id": ("id", True),
    "name": ("name", True),
    "active": ("latest_activity", False),
}

STATS_SORT_OPTIONS = ("pp", "plays", "tscore", "rscore", "acc", "max_combo")

PLAYER_FILTER_OPTIONS = ("online", "country")


def test_get_players_response_structure(client, expected_data):
    response = client.get(PLAYERS_ENDPOINT)
    expected_player = expected_data("player")

    assert response.status_code == 200
    assert len(response.json) > 0

    first_player = response.json[0]

    assert first_player.keys() > expected_player.keys()

    assert "online" in first_player
    assert "stats" in first_player

    # since we're not comparing the dictionary directly, we should at
    # least make sure the whole database row isn't being returned:
    assert "email" not in first_player
    assert "pw_bcrypt" not in first_player


@pytest.mark.parametrize("sort_by", (None, *PLAYER_SORT_OPTIONS))
def test_get_players_sorted_basic(client, sort_by):
    params = None if sort_by is None else {"sort": sort_by}

    response = client.get(PLAYERS_ENDPOINT, query_string=params)

    assert response.status_code == 200
    assert len(response.json) > 0

    previous_value = None
    db_column, ascending = PLAYER_SORT_OPTIONS[sort_by or "id"]

    for player in response.json:
        if previous_value is not None:
            assert (previous_value < player[db_column]) == ascending

        previous_value = player[db_column]


@pytest.mark.parametrize("sort_by", STATS_SORT_OPTIONS)
def test_get_players_sorted_stats(client, sort_by):
    response = client.get(
        PLAYERS_ENDPOINT,
        query_string={
            "sort": sort_by,
            "mode": 0
        },
    )

    assert response.status_code == 200
    assert len(response.json) > 0

    previous_value = None
    for player in response.json:
        if previous_value is not None:
            assert previous_value > player['stats'][0][sort_by]

        previous_value = player['stats'][0][sort_by]


@pytest.mark.parametrize("filter_by", PLAYER_FILTER_OPTIONS)
def test_get_players_filtered_basic(client, expected_data, filter_by):
    expected_player = {
        **expected_data("player"),
        "online": True,
    }

    response = client.get(
        PLAYERS_ENDPOINT,
        query_string={
            filter_by: expected_player[filter_by]
        }
    )

    assert response.status_code == 200
    assert len(response.json) > 0

    expected_player_visited = False
    for player in response.json:
        if player["id"] == expected_player["id"]:
            expected_player_visited = True

        assert player[filter_by] == expected_player[filter_by]

    assert expected_player_visited


@pytest.mark.parametrize("mode", [0, 3])
def test_get_players_filtered_by_valid_mode(client, mode):
    response = client.get(PLAYERS_ENDPOINT, query_string={"mode": mode})

    assert response.status_code == 200
    assert len(response.json) > 0

    for player in response.json:
        includes_mode_stats = False

        for stats in player["stats"]:
            if stats["mode"] == mode:
                includes_mode_stats = True
                assert stats["plays"] > 0

        assert includes_mode_stats


def test_get_players_filtered_by_invalid_mode(client):
    response = client.get(PLAYERS_ENDPOINT, query_string={"mode": 7})

    assert response.status_code == 422


def test_get_players_sorted_stats_without_mode(client):
    response = client.get(PLAYERS_ENDPOINT, query_string={"sort": "pp"})

    assert response.status_code == 422


def test_get_players_invalid_sort(client):
    response = client.get(
        PLAYERS_ENDPOINT,
        query_string={
            "sort": "aaa",
            "mode": 0
        })

    assert response.status_code == 422


def test_get_players_invalid_filter(client):
    response = client.get(PLAYERS_ENDPOINT, query_string={"id": 3})

    assert response.status_code == 422
