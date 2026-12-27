"""Ski trips: the mountains, how everyone is getting there, a full day, and a reminder the evening before."""
import re
from datetime import datetime, timedelta

import pytest

from sportive.db import get_db
from sportive.timeutil import now_local

SUMMIT = "The Summit at Snoqualmie"


def at(days, clock):
    return f"{(now_local() + timedelta(days=days)).strftime('%Y-%m-%d')}T{clock}"


def trip_form(**changes):
    return {"title": "", "sport": "snow", "location": SUMMIT, "starts_at": at(3, "07:00"), "ends_at": at(3, "17:00"),
            "players": "6", "note": "", **changes}


def post_trip(client, **changes):
    response = client.post("/events/new", data=trip_form(**changes))
    return int(re.search(r"/events/(\d+)", response.headers["Location"]).group(1))


def person(accounts, name):
    accounts.logout()
    accounts.signup(email=f"{name.lower()}@uw.edu", name=f"{name} Husky", sports=("snow",))


def rsvps(app, trip):
    with app.app_context():
        return [tuple(row) for row in get_db().execute(
            "SELECT ride, ride_seats, remind_minutes FROM rsvps WHERE event_id = ? ORDER BY rowid", (trip,))]


def test_the_form_starts_as_a_full_day_and_offers_the_mountains(accounts, client):
    person(accounts, "Maya")
    page = client.get("/events/new?sport=snow").data.decode()
    assert f'value="{at(1, "07:00")}"' in page and f'value="{at(1, "17:00")}"' in page
    assert all(f"<option >{place}</option>" in page for place in (
        "Crystal Mountain", "Mission Ridge", "Mt. Baker", "Stevens Pass", SUMMIT, "Whistler", "White Pass"))
    assert "How are you getting there?" in page and re.search(r"data-ride-field >", page)
    assert re.search(r"data-ride-field hidden", client.get("/events/new").data.decode())  # other sports don't ask


def test_seats_count_down_as_people_need_rides(app, accounts, client):
    person(accounts, "Maya")
    trip = post_trip(client, ride="driving", ride_seats="2")
    page = client.get(f"/events/{trip}").data.decode()
    assert "Ski trip to the Summit at Snoqualmie" in page and "Driving, 2 seats" in page and "2 car seats open" in page
    assert "carpool" not in page and "4 or more people may park free" in page
    for name, note in (("Jo", "1 car seat open"), ("Sam", ""), ("Lee", "1 needs a ride")):
        person(accounts, name)
        joined = client.post(f"/events/{trip}/join", data={"next": "/"})
        assert joined.headers["Location"].endswith(f"/events/{trip}#ride")  # straight to "how are you getting there?"
        client.post(f"/events/{trip}/ride", data={"ride": "need", "ride_seats": "5"})
        page = client.get(f"/events/{trip}").data.decode()
        assert f'id="ride-note">{note}</small>' in page and "Needs a ride" in page
        assert not note or note in client.get("/?scope=all").data.decode()
    assert [row[:2] for row in rsvps(app, trip)] == [("driving", 2), ("need", 0), ("need", 0), ("need", 0)]
    client.post(f"/events/{trip}/leave")
    assert "needs a ride" not in client.get(f"/events/{trip}").data.decode()


def test_ride_answers_are_checked(app, accounts, client):
    person(accounts, "Maya")
    trip = post_trip(client, ride="driving", ride_seats="99")
    assert rsvps(app, trip)[0][:2] == ("driving", 7)
    assert client.post(f"/events/{trip}/ride", data={"ride": "teleport"}).status_code == 400
    assert client.post(f"/events/{trip}/ride", data={"ride": "driving", "ride_seats": "-4"}).status_code == 302
    assert rsvps(app, trip)[0][:2] == ("driving", 0)
    person(accounts, "Jo")  # not going: nothing to save
    client.post(f"/events/{trip}/ride", data={"ride": "need"})
    assert len(rsvps(app, trip)) == 1
    game = post_trip(client, sport="basketball", location="IMA (Intramural Activities Building)",
                     ends_at=at(3, "09:00"), ride="driving", ride_seats="3")
    assert rsvps(app, game) == [("", 0, 60)]
    assert client.post(f"/events/{game}/ride", data={"ride": "need"}).status_code == 400


def test_private_trips_keep_their_cars_to_themselves(accounts, client):
    person(accounts, "Maya")
    trip = post_trip(client, ride="driving", ride_seats="3", is_private="1", password="husky-river-123")
    assert "3 car seats open" in client.get(f"/events/{trip}").data.decode()
    person(accounts, "Jo")
    page = client.get(f"/events/{trip}").data.decode()
    assert "car seat" not in page and "Driving," not in page


def test_directions_are_for_driving(accounts, client):
    person(accounts, "Maya")
    page = client.get(f"/events/{post_trip(client, location='Stevens Pass')}").data.decode()
    assert "destination=Stevens%20Pass%2C%20Washington&amp;travelmode=driving" in page and "dirflg=d" in page
    page = client.get(f"/events/{post_trip(client, location='Off campus (see note)', pin='47.74,-121.08')}").data.decode()
    assert "destination=47.74,-121.08" in page and "walking" not in page and "dirflg=w" not in page


@pytest.mark.parametrize("joined, now, subject", [
    ("2027-01-14 12:00", "2027-01-15 18:55", None),                          # Friday, not evening yet
    ("2027-01-14 12:00", "2027-01-15 19:00", "is tomorrow at 6:00 AM"),
    ("2027-01-15 21:00", "2027-01-15 21:05", None),                          # joined that night: an hour before
    ("2027-01-15 21:00", "2027-01-16 05:00", "starts in 60 min"),
])
def test_the_reminder_comes_the_evening_before(app, accounts, client, monkeypatch, joined, now, subject):
    from sportive import reminders
    person(accounts, "Maya")
    trip = post_trip(client)
    assert rsvps(app, trip)[0][2] == reminders.EVENING_BEFORE
    assert "The evening before" in client.get(f"/events/{trip}").data.decode()
    sent = []
    monkeypatch.setattr(reminders, "send_email", lambda to, title, *a, **k: sent.append(title))
    monkeypatch.setattr(reminders, "now_local", lambda: datetime.fromisoformat(now))
    with app.app_context():
        get_db().execute("UPDATE events SET starts_at = '2027-01-16 06:00', ends_at = '2027-01-16 17:00'")
        get_db().execute("UPDATE rsvps SET created_at = ?", (joined,))
        get_db().commit()
        reminders.send_due_reminders()
        reminders.send_due_reminders()  # never twice
    assert sent == ([f"Ski trip to the Summit at Snoqualmie {subject}"] if subject else [])


def test_only_trips_offer_the_evening_before_and_it_follows_the_sport(app, accounts, client):
    person(accounts, "Maya")
    game = {"sport": "basketball", "location": "IMA (Intramural Activities Building)", "ends_at": at(3, "09:00")}
    trip = post_trip(client)
    client.post(f"/events/{trip}/edit", data=trip_form(**game))
    assert rsvps(app, trip)[0][2] == 60
    assert client.post(f"/events/{trip}/reminder", data={"remind": "720"}).status_code == 400
    client.post(f"/events/{trip}/edit", data=trip_form())
    assert rsvps(app, trip)[0][2] == 720


def test_home_announces_a_trip_not_a_game(app, accounts, client):
    from sportive.events import default_title
    assert default_title("snow", "Off campus (see note)") == "Ski trip"
    person(accounts, "Maya")
    post_trip(client, starts_at=at(1, "07:00"), ends_at=at(1, "17:00"))
    person(accounts, "Jo")
    assert "New ski trip to the Summit at Snoqualmie tomorrow" in client.get("/feed").data.decode()


# ------------------------------------------------- FR-PLAY-40: more mountains, and any other one by name

OFF = "Off campus (see note)"


@pytest.mark.parametrize("place, search, tip", [
    ("Mt. Baker", "Mt.%20Baker%20Ski%20Area%2C%20Washington", "get there around 8 AM"),  # not the volcano's peak
    ("Mission Ridge", "Mission%20Ridge%20Ski%20%26%20Board%20Resort%2C%20Washington", "carry chains"),
    ("White Pass", "White%20Pass%20Ski%20Area%2C%20Washington", "Day parking is free"),
    ("Whistler", "Whistler%20Blackcomb%2C%20British%20Columbia", "bring a passport"),
])
def test_the_new_mountains_have_directions_and_a_tip(accounts, client, place, search, tip):
    person(accounts, "Maya")
    page = client.get(f"/events/{post_trip(client, location=place)}").data.decode()
    assert f"Ski trip to {place}" in page and f"destination={search}&amp;travelmode=driving" in page and tip in page


def test_every_mountain_has_a_tip_and_a_maps_search():
    from sportive.constants import LOCATIONS, MOUNTAIN_SEARCH, MOUNTAINS, PLACE_TIPS
    assert set(MOUNTAINS) == set(MOUNTAIN_SEARCH) and set(MOUNTAINS) <= set(LOCATIONS)
    assert all(("snow", mountain) in PLACE_TIPS for mountain in MOUNTAINS)


@pytest.mark.parametrize("typed, shown", [
    ("Leavenworth Ski Hill", "Leavenworth Ski Hill"),
    ("hurricane Ridge, Port Angeles, WA", "Hurricane Ridge"),
    ("49 Degrees North", "49 Degrees North"),
    ("4545 15th Ave NE, Seattle", OFF),                  # a street address isn't a name
    ("https://maps.app.goo.gl/abc", OFF),
    ("maps.app.goo.gl/abc", OFF),
    ("47.7448, -121.0890", OFF),
    ("x" * 51, OFF),
    ("", OFF),
])
def test_a_typed_place_is_the_trips_name(typed, shown):
    from sportive.events import default_title, place_name
    trip = {"sport": "snow", "location": OFF, "place_address": typed}
    assert place_name(trip) == shown
    assert default_title("snow", place_name(trip)) == ("Ski trip" if shown == OFF else f"Ski trip to {shown}")
    assert place_name({**trip, "sport": "tennis"}) == OFF                                       # only trips
    assert place_name({**trip, "location": "Stevens Pass"}) == "Stevens Pass"


def test_a_typed_place_shows_before_opening_the_trip(accounts, client):
    person(accounts, "Maya")
    trip = post_trip(client, location=OFF, place_address="Leavenworth Ski Hill, Leavenworth, WA")
    person(accounts, "Jo")
    play = client.get("/?scope=all").data.decode()
    card = play[play.index(f'id="game-{trip}"'):]
    assert "Ski trip to Leavenworth Ski Hill" in card and '<div class="event-meta">Leavenworth Ski Hill</div>' in card
    assert "<dd>Leavenworth Ski Hill" in client.get(f"/events/{trip}").data.decode()
    assert "ski trip to Leavenworth Ski Hill" in client.get("/feed").data.decode()
    client.post(f"/events/{trip}/join")
    assert "LOCATION:Leavenworth Ski Hill" in client.get(f"/events/{trip}/calendar.ics").data.decode()


def test_moving_a_trip_renames_it_and_tells_people(app, accounts, client):
    person(accounts, "Maya")
    trip = post_trip(client, location=OFF, place_address="Hurricane Ridge")
    person(accounts, "Jo")
    client.post(f"/events/{trip}/join")
    accounts.logout()
    accounts.login("maya@uw.edu")
    client.post(f"/events/{trip}/edit", data=trip_form(title="Ski trip to Hurricane Ridge", location=OFF,
                                                       place_address="Leavenworth Ski Hill"))
    with app.app_context():
        assert get_db().execute("SELECT title FROM events").fetchone()[0] == "Ski trip to Leavenworth Ski Hill"
        assert get_db().execute("SELECT COUNT(*) FROM notices WHERE text LIKE '%new place: Leavenworth Ski Hill%'").fetchone()[0]
    client.post(f"/events/{trip}/edit", data=trip_form(title="Powder day", location="White Pass"))
    with app.app_context():
        assert get_db().execute("SELECT title FROM events").fetchone()[0] == "Powder day"       # the host's own name stays
