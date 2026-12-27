"""What a brand-new student meets: a short sign-up, games on the first screen, people who play their sports."""
import re
from io import BytesIO

from conftest import make_image
from sportive.db import get_db
from test_app import _approved_club, _as, _outbox, _people, event_form, event_id_from


def _game_mails(app):
    return [m for m in _outbox(app) if "posted a game" in m["subject"]]


def test_signup_asks_for_the_password_once(client):
    page = client.get("/signup").data.decode()
    assert page.count('type="password"') == 1 and "password2" not in page
    short = client.post("/signup", follow_redirects=True, data={
        "full_name": "B Husky", "email": "b@uw.edu", "password": "short", "birth_date": "2005-01-01"})
    assert b"at least 8 characters" in short.data
    done = client.post("/signup", data={
        "full_name": "A Husky", "email": "a@uw.edu", "password": "longenough1", "birth_date": "2005-01-01"})
    assert done.headers["Location"] == "/signup/sports"


def test_signup_only_asks_what_you_play(accounts, client, app):
    accounts.signup(verify=False)
    page = client.get("/signup/sports").data.decode()
    assert 'name="theme"' not in page and 'name="club_show"' not in page  # Settings and Edit profile have them
    assert re.search(r'name="show_in_sports" value="1"\s*>', page)        # there, and not ticked
    client.post("/signup/sports", data={"sports": ["soccer"], "show_in_sports": "1"})
    with app.app_context():
        assert get_db().execute("SELECT show_in_sports FROM users").fetchone()[0] == 1
    client.post("/signup/sports", data={"sports": ["soccer"]})            # Back, unticked
    with app.app_context():
        assert get_db().execute("SELECT show_in_sports FROM users").fetchone()[0] == 0


def test_every_game_asks_for_a_photo_until_you_add_one(accounts, client, app):
    """FR-PROF-9 (Vince: "make the person set up a profile picture so ___ can see who is joining them"): sign-up
    ends at the code; every game you join asks for a photo, naming the host ("So Hana knows who's joining"), and a
    game you host asks "So players know who's hosting". "Not now" hides it for that game only, and leaves one
    reminder in the bell (never one per game)."""
    accounts.signup(email="host@uw.edu", name="Hana Host")
    first = event_id_from(client.post("/events/new", data=event_form(title="First hoops")))
    second = event_id_from(client.post("/events/new", data=event_form(title="Second hoops")))
    accounts.logout()
    accounts.signup(email="new@uw.edu", photo=False)
    home = client.get("/")
    assert home.status_code == 200 and b'class="appnav"' in home.data     # the whole app, tabs included
    assert "Add a profile photo" not in client.get(f"/events/{first}").data.decode()    # only once they're in
    client.post(f"/events/{first}/join")
    page = client.get(f"/events/{first}").data.decode()
    assert "Add a profile photo" in page and "So Hana knows who&#39;s joining." in page.replace("'", "&#39;")
    assert f"/profile/photo?next=/events/{first}" in page and "Want your games one tap away?" not in page
    done = client.post("/profile/photo/skip", data={"next": f"/events/{first}", "event_id": first})
    assert done.headers["Location"] == f"/events/{first}"
    page = client.get(f"/events/{first}").data.decode()
    assert "Add a profile photo" not in page and "Want your games one tap away?" in page
    client.post(f"/events/{second}/join")
    assert "Add a profile photo" in client.get(f"/events/{second}").data.decode()       # the next game asks again
    client.post("/profile/photo/skip", data={"next": f"/events/{second}", "event_id": second})
    mine = event_id_from(client.post("/events/new", data=event_form(title="My run")))
    assert "So players know who&#39;s hosting." in client.get(f"/events/{mine}").data.decode().replace("'", "&#39;")
    with app.app_context():
        me = get_db().execute("SELECT id FROM users WHERE email = 'new@uw.edu'").fetchone()[0]
        assert get_db().execute("SELECT COUNT(*) FROM notices WHERE user_id = ? AND key = 'tip:photo'", (me,)).fetchone()[0] == 1


def test_adding_the_photo_goes_back_to_the_game_that_asked(accounts, client):
    accounts.signup(photo=False)
    game = event_id_from(client.post("/events/new", data=event_form()))
    done = client.post("/profile/photo", content_type="multipart/form-data",
                       data={"photo": (BytesIO(make_image()), "me.png"), "next": f"/events/{game}"})
    assert done.headers["Location"] == f"/events/{game}"
    assert "Add a profile photo" not in client.get(f"/events/{game}").data.decode()
    assert "evil.example" not in client.get("/profile/photo?next=https://evil.example").data.decode()  # never off-site
    assert client.post("/profile/photo/skip", data={"next": "//evil.example"}).headers["Location"] == "/"


def test_play_shows_every_game_when_my_sports_have_none(accounts, client):
    """A new student picked three sports and saw "No games for your sports yet" while a ski trip was up."""
    accounts.signup(email="host@uw.edu", name="Hana Host", sports=("basketball",))
    client.post("/events/new", data=event_form(title="Late hoops"))
    accounts.logout()
    accounts.signup(email="mia@uw.edu", name="Mia Husky", sports=("tennis",))
    page = client.get("/").data.decode()
    assert "Late hoops" in page and "No games in your sports yet, so here's everything" in page
    mine = client.get("/?scope=interests").data.decode()                  # tapping My sports still means my sports
    assert "Late hoops" not in mine and "No games for your sports yet" in mine and "scope=all" in mine
    client.post("/events/new", data=event_form(title="Tennis doubles", sport="tennis",
                                                location="IMA South Tennis Courts"))
    page = client.get("/").data.decode()
    assert "Tennis doubles" in page and "Late hoops" not in page          # my sports have a game: just those


def test_people_who_picked_the_sport_hear_about_one_new_game_a_day(accounts, client, app):
    """A new student with no friends here posted a game and nobody was told."""
    ids = _people(accounts, app, "Maya", "Sam", "Vic", "Tess", "Quiet")   # everyone plays basketball...
    with app.app_context():
        get_db().execute("UPDATE user_sports SET sport = 'tennis' WHERE user_id = ?", (ids["Tess"],))  # ...but Tess
        get_db().commit()
    _as(accounts, "Vic")
    client.post(f"/block/{ids['Maya']}")
    _as(accounts, "Quiet")
    client.post("/settings/sport-games", data={})                         # no emails, still in the bell
    _outbox(app).clear()
    _as(accounts, "Maya")
    client.post("/events/new", data=event_form(title="Secret run", is_private="1", password="dawgs26"))
    assert not _game_mails(app)
    client.post("/events/new", data=event_form(title="Open run"))
    mails = _game_mails(app)
    assert [m["to"] for m in mails] == ["sam@uw.edu"] and "because you play Basketball" in mails[0]["body"]
    _as(accounts, "Quiet")
    client.post("/events/new", data=event_form(title="Another run"))      # someone else's game, the same day
    assert len([m for m in _game_mails(app) if m["to"] == "sam@uw.edu"]) == 1
    assert "Maya posted Open run" in client.get("/notifications").data.decode()
    _as(accounts, "Sam")
    bell = client.get("/notifications").data.decode()
    assert "Maya posted Open run" in bell and "Another run" not in bell and "Secret run" not in bell
    for name in ("Vic", "Tess"):
        _as(accounts, name)
        assert "Maya posted" not in client.get("/notifications").data.decode()


def test_players_are_found_by_sport_only_if_they_said_yes(accounts, client, app):
    ids = _people(accounts, app, "Maya", "Sam", "Vic", "Hidden")          # all basketball, nobody listed yet
    _as(accounts, "Hidden")
    page = client.get("/search?q=basketball").data.decode()
    assert "Maya Husky" not in page and "Sam Husky" not in page
    for name in ("Maya", "Sam", "Vic"):
        _as(accounts, name)
        client.post("/profile/edit/sports", data={"sports": "basketball", "show_in_sports": "1"})
    client.post(f"/block/{ids['Hidden']}")                                # Vic (logged in last) blocks Hidden
    with app.app_context():
        get_db().execute("UPDATE users SET suspended = 1 WHERE id = ?", (ids["Sam"],))
        get_db().commit()
    _as(accounts, "Hidden")
    page = client.get("/search?q=basket").data.decode()
    assert "People who play Basketball" in page and "Maya Husky" in page
    assert "Sam Husky" not in page and "Vic Husky" not in page and "Let players find you too" in page
    assert "Maya Husky" in client.get("/search").data.decode()            # before typing: my own sports
    assert "Maya Husky" not in client.get("/search?q=tennis").data.decode()
    _as(accounts, "Maya")
    assert "Hidden Husky" not in client.get("/search?q=basketball").data.decode()    # never said yes
    client.post("/profile/edit/sports", data={"sports": "basketball"})    # Maya changes her mind
    _as(accounts, "Hidden")
    assert "Maya Husky" not in client.get("/search?q=basketball").data.decode()


def test_a_weekly_game_starts_from_play(accounts, client):
    accounts.signup()
    page = client.get("/").data.decode()
    assert "Start a weekly game" in page and "/events/new?weekly=1" in page
    form = client.get("/events/new?weekly=1").data.decode()
    assert "New weekly game" in form and '<option value="10" selected>' in form
    assert form.index("How often?") < form.index("Where and when")        # on the first step, not hidden in the third
    assert '<option value="10" selected>' not in client.get("/events/new").data.decode()


def test_the_front_page_only_says_verified_for_clubs_run_here(accounts, client, app):
    club = _approved_club(accounts, client, app)
    accounts.logout()
    with app.app_context():
        get_db().execute("INSERT INTO clubs (name, sport, status, claimed, description, created_at) VALUES"
                         " ('Barbell Club', 'weightlifting', 'approved', 0, 'Lifting', '2026-01-01 10:00')")
        get_db().commit()
    page = client.get("/").data.decode()
    assert page.count("badge-verified") == 1                              # only the one its officers run, listed first
    assert page.index(f'href="/clubs/{club}"') < page.index("Barbell Club")
    assert re.search(r'class="club-emoji"[^>]*>B</span>\s*<strong class="club-name">Barbell Club', page)  # not W
