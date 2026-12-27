"""FR-PRIV-10: people who aren't in a private game never see where it is."""
import pytest

from test_ski import person, post_trip

SECRET = {"is_private": "1", "password": "husky-river-123"}
TENNIS = {"sport": "tennis", "location": "IMA South Tennis Courts"}


def everywhere(client, game):
    pages = {}
    for url in ("/?scope=all", "/u/1", f"/events/{game}"):
        page = client.get(url).data.decode()
        if 'id="live-map"' in page:  # (the map's own pins list every place: leave the map out)
            start = page.index('id="live-map"')
            page = page[:start] + page[page.index("</section>", start):]
        pages[url] = page
    return pages


@pytest.mark.parametrize("form, place, name", [
    ({"location": "Stevens Pass"}, "Stevens Pass", "Ski &amp; snowboard trip"),
    ({"location": "Off campus (see note)", "place_address": "Leavenworth Ski Hill"}, "Leavenworth", "Ski &amp; snowboard trip"),
    ({**TENNIS, "title": ""}, "South Tennis Courts", "Private Tennis game"),
])
def test_outsiders_dont_see_where_a_private_game_is(accounts, client, form, place, name):
    person(accounts, "Maya")
    if form.get("sport"):
        from test_ski import at
        form = {**form, "ends_at": at(3, "09:00")}
    game = post_trip(client, **SECRET, **form)
    assert place in client.get(f"/events/{game}").data.decode()                          # the host does
    person(accounts, "Jo")
    pages = everywhere(client, game)
    for url, page in pages.items():
        page = page.split("<option", 1)[0] + page.rsplit("</option>", 1)[-1]
        assert place not in page, url
    assert name in pages["/?scope=all"] and "Place shown once you're in" in pages[f"/events/{game}"].replace("&#39;", "'")
    assert "Directions" not in pages[f"/events/{game}"]
    client.post(f"/events/{game}/join", data={"password": SECRET["password"]})
    assert place in client.get(f"/events/{game}").data.decode()                          # and so do its players


def test_filtering_by_place_doesnt_find_a_private_game(accounts, client):
    person(accounts, "Maya")
    game = post_trip(client, title="Hush", location="Stevens Pass", **SECRET)
    url = "/?scope=all&location=Stevens+Pass"
    assert f'id="game-{game}"' in client.get(url).data.decode()
    person(accounts, "Jo")
    assert f'id="game-{game}"' not in client.get(url).data.decode()
    assert f'id="game-{game}"' in client.get("/?scope=all").data.decode()


def test_public_games_still_show_their_place(accounts, client):
    person(accounts, "Maya")
    game = post_trip(client, location="Stevens Pass")
    person(accounts, "Jo")
    assert "Ski &amp; snowboard trip to Stevens Pass" in client.get("/?scope=all").data.decode()
    assert "travelmode=driving" in client.get(f"/events/{game}").data.decode()


@pytest.mark.parametrize("old_name", ["Ski trip to Stevens Pass", "Ski & snowboard trip to Stevens Pass"])
def test_older_names_we_filled_in_are_hidden_too(app, accounts, client, old_name):
    person(accounts, "Maya")
    game = post_trip(client, title=old_name, location="Stevens Pass", **SECRET)
    person(accounts, "Jo")
    for url in ("/?scope=all", "/u/1", f"/events/{game}"):
        page = client.get(url).data.decode()
        assert "trip to Stevens Pass" not in page, url
    assert "Ski &amp; snowboard trip" in client.get(f"/events/{game}").data.decode()


def test_a_shared_trip_that_turns_private_hides_its_place_in_the_chat():
    from sportive.social import shared_game
    from flask import Flask
    row = {"game_title": "Ski & snowboard trip to Leavenworth Ski Hill", "game_sport": "snow", "game_starts": "2027-01-09 07:00",
           "game_cancelled": 0, "game_place": "Off campus (see note)", "game_address": "Leavenworth Ski Hill", "event_id": 1}
    app = Flask(__name__)
    app.add_url_rule("/events/<int:event_id>", "events.detail", lambda event_id: "")
    with app.test_request_context():
        assert shared_game({**row, "game_location": row["game_place"]})["where"] == "Leavenworth Ski Hill"
        assert "Leavenworth" not in str(shared_game({**row, "game_location": None}))
