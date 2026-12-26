"""Claiming a listed club from start to finish, and what people outside the club can't see afterwards."""
import re
from datetime import timedelta

import pytest

from sportive import clubs
from sportive.db import get_db
from sportive.timeutil import now_local, to_db

from test_app import _as, _friends, _people, _user_id, event_form, event_id_from, form_time

EDIT = {"name": "Quiet Club", "sport": "volleyball", "club_kind": "rso", "focus": "recreational",
        "description": "A quiet club for testing.", "joining": "application", "experience": "none",
        "who_can_join": "everyone", "meets": "Tue 6:47 AM", "location": "Hidden dock",
        "schedule_visibility": "private", "how_to_join": "Ask to join first", "club_email": "quiet@example.com",
        "instagram": "quiet", "officer_role": "President", "member_estimate": "20", "contact_phone": "2065550142",
        "contact_phone_country": "US", "attest": "1"}
PLACE = "Denny Field"


def listed_club(app, email="quiet@example.com"):
    with app.app_context():
        club = get_db().execute(
            "INSERT INTO clubs (name, sport, description, status, claimed, club_kind, club_email, joining, created_at)"
            " VALUES ('Quiet Club', 'volleyball', 'A quiet club for testing.', 'approved', 0, 'rso', ?, '',"
            " '2026-10-01 10:00')", (email,)).lastrowid
        get_db().commit()
    return club


def ask(client, club, how="email", **data):
    return client.post(f"/clubs/{club}/claim", data={"role": "President", "how": how, **data},
                       follow_redirects=True).data.decode()


def type_code(client, club, code):
    return client.post(f"/clubs/{club}/claim/code", data={"code": code}, follow_redirects=True).data.decode()


def sent_codes(app):
    return [re.search(r"\d{6}", mail["subject"]).group() for mail in app.extensions["outbox"]
            if mail["to"] == "quiet@example.com"]


def query(app, sql, *args):
    with app.app_context():
        rows = get_db().execute(sql, args).fetchall()
        get_db().commit()
        return rows


def an_hour_later(app):
    query(app, "UPDATE club_claims SET email_sent_at = ?", to_db(now_local() - timedelta(hours=1)))


@pytest.fixture
def quiet_club(accounts, client, app):
    """Quiet Club, claimed and filled in by Maya: Fan follows it, Pending asked to join, Mem is a member.
    Ends logged in as Maya. Returns (club id, {name: user id})."""
    ids = _people(accounts, app, "Maya", "Fan", "Pending", "Mem")
    club = listed_club(app)
    _as(accounts, "Maya")
    ask(client, club)
    assert "You run Quiet Club" in type_code(client, club, sent_codes(app)[-1])
    assert client.post(f"/clubs/{club}/edit", data=EDIT).status_code == 302
    for name in ("Fan", "Pending", "Mem"):
        _as(accounts, name)
        client.post(f"/clubs/{club}/follow")
        if name != "Fan":
            client.post(f"/clubs/{club}/join", data={"message": "Hi"})
    _as(accounts, "Maya")
    client.post(f"/clubs/{club}/members/{ids['Mem']}/approve")
    return club, ids


def new_event(client, club, **data):
    form = dict(title="", sport="volleyball", location=PLACE, is_private="members", club=str(club))
    return event_id_from(client.post(f"/events/new?club={club}", data=event_form(**{**form, **data})))


# ---------------------------------------------------------------- claiming

def test_a_missing_code_is_not_a_dead_end(accounts, client, app):
    """FR-CLUB-39: after "we sent a code" the page only had the code box: nobody whose code never came could ask for
    another, or use Instagram instead."""
    club = listed_club(app)
    accounts.signup(email="prez@uw.edu", name="Pres Ident")
    page = ask(client, club)
    assert "Check the club's email" in page
    assert "Send a new code or prove it another way" in page and 'value="President"' in page
    page = ask(client, club, how="post", proof="Instagram bio")
    assert "Claim sent" in page and "Change how you prove it" in page
    an_hour_later(app)
    ask(client, club)                                                     # and back to the email
    assert "You run Quiet Club" in type_code(client, club, sent_codes(app)[-1])
    role = query(app, "SELECT officer_role FROM clubs WHERE id = ?", club)[0][0]
    assert role == "President"                                            # not asked again on Edit club
    form = client.get(f"/clubs/{club}/edit").data.decode()
    assert re.search(r'name="member_estimate"[^>]*value=""', form)         # blank, not "0" (which can't be saved)


def test_an_email_that_didnt_go_out_doesnt_ask_for_its_code(accounts, client, app, monkeypatch):
    club = listed_club(app)
    accounts.signup(email="prez@uw.edu", name="Pres Ident")

    def broken(*args, **kwargs):
        raise OSError("mail server down")
    monkeypatch.setattr(clubs, "send_email", broken)
    page = ask(client, club)
    assert "send the email" in page and "Check the club" not in page and "Is this your club? Claim it" in page
    ask(client, club, how="post", proof="Instagram bio")
    assert "Claim sent" in ask(client, club)                               # the claim they had is still there
    assert query(app, "SELECT proof FROM club_claims")[0][0] == "Instagram bio"


def test_a_clubs_inbox_cant_be_flooded_or_its_code_guessed(accounts, client, app):
    club = listed_club(app)
    accounts.signup(email="prez@uw.edu", name="Pres Ident")
    ask(client, club)
    assert "We just emailed a code" in ask(client, club) and len(sent_codes(app)) == 1    # a double tap
    for _ in range(5):
        an_hour_later(app)
        page = ask(client, club)
    assert "enough codes for today" in page and len(sent_codes(app)) == clubs.CLAIM_EMAILS_PER_PERSON
    for name in ("Two", "Three"):
        accounts.logout()
        accounts.signup(email=f"{name.lower()}@uw.edu", name=f"{name} Husky")
        for _ in range(4):
            ask(client, club)
            an_hour_later(app)
    assert len(sent_codes(app)) == clubs.CLAIM_EMAILS_PER_CLUB             # everyone together
    query(app, "UPDATE club_claims SET email_sent_at = ?", to_db(now_local() - timedelta(days=2)))
    ask(client, club)
    assert len(sent_codes(app)) == clubs.CLAIM_EMAILS_PER_CLUB + 1         # tomorrow it works again


def test_odd_digits_in_the_code_box_dont_crash(accounts, client, app):
    club = listed_club(app)
    accounts.signup(email="prez@uw.edu", name="Pres Ident")
    ask(client, club)
    assert "Type the 6-digit code" in type_code(client, club, "٣٤٥٦٧٨")
    assert query(app, "SELECT email_tries FROM club_claims")[0][0] == 0


def test_two_claims_at_the_same_moment_make_one_owner(accounts, client, app):
    club = listed_club(app)
    ids = _people(accounts, app, "Maya", "Sam")
    for name in ids:
        _as(accounts, name)
        ask(client, club)
    with app.test_request_context():
        db = get_db()
        maya, sam = db.execute("SELECT * FROM club_claims ORDER BY user_id").fetchall()
        before = clubs.get_club(club)                                      # both saw it unclaimed
        assert clubs.approve_claim(maya, before) is True
        assert clubs.approve_claim(sam, before) is False
    assert [r[0] for r in query(app, "SELECT user_id FROM club_members WHERE role = 'officer'")] == [ids["Maya"]]
    assert query(app, "SELECT created_by FROM clubs WHERE id = ?", club)[0][0] == ids["Maya"]


def test_admins_only_count_claims_they_can_decide(accounts, client, app):
    """The number on Club requests counted claims waiting for the club's email code, which the page doesn't list."""
    app.config["ADMIN_EMAILS"] = "admin@uw.edu"
    club = listed_club(app)
    accounts.signup(email="prez@uw.edu", name="Pres Ident")
    ask(client, club)
    accounts.logout()
    accounts.signup(email="admin@uw.edu", name="Ad Min")

    def waiting():
        with app.test_request_context():
            from flask import g
            g.user = get_db().execute("SELECT * FROM users WHERE email = 'admin@uw.edu'").fetchone()
            return clubs.pending_club_count()
    assert waiting() == 0
    query(app, "UPDATE club_claims SET email_code = '', proof = 'Discord' WHERE user_id = ?",
          _user_id(app, "prez@uw.edu"))
    assert waiting() == 1


# ---------------------------------------------------------------- what outsiders can't see

OUTSIDERS = (None, "Fan", "Pending")


def look(accounts, name):
    accounts.logout()
    if name:
        _as(accounts, name)


def test_hidden_practice_times_dont_leak(accounts, client, app, quiet_club):
    """FR-CLUB-53, "Only members": not on the club page, in lists or in search, for anyone the officers didn't approve."""
    club, ids = quiet_club
    for name in OUTSIDERS:
        look(accounts, name)
        for url in (f"/clubs/{club}", "/clubs", "/clubs?q=quiet", "/search?q=quiet", f"/clubs/{club}/share", "/feed",
                    f"/u/{ids['Maya']}"):
            page = client.get(url, follow_redirects=True).data.decode()
            assert "6:47" not in page and "Hidden dock" not in page, (name, url)
        for q in ("6:47", "dock"):                                         # searching for it doesn't find the club
            assert f'href="/clubs/{club}"' not in client.get(f"/clubs?q={q}").data.decode(), (name, q)
    look(accounts, "Mem")
    page = client.get(f"/clubs/{club}").data.decode()
    assert "Tue 6:47 AM" in page and "Hidden dock" in page


def test_a_members_only_events_page_hides_its_name_and_time(accounts, client, app, quiet_club):
    """NFR-PRIV-8: anyone logged in could open a members-only event's page (their numbers count up) and read when it
    is, and where too when the name was left blank ("Volleyball at Denny Field")."""
    club, ids = quiet_club
    start = (now_local() + timedelta(days=2)).replace(hour=18, minute=47)
    when = {"starts_at": start.strftime("%Y-%m-%dT%H:%M"),
            "ends_at": (start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")}
    event = new_event(client, club, repeat="3", note="Back door", **when)
    weekday = start.strftime("%A")
    for name in OUTSIDERS:
        look(accounts, name)
        for url in (f"/events/{event}", f"/clubs/{club}", "/feed", "/?scope=all", "/clubs/updates",
                    "/notifications", f"/u/{ids['Maya']}", f"/events/{event}/chat", f"/events/{event}/send",
                    f"/events/{event}/party"):
            page = client.get(url, follow_redirects=True).data.decode()
            for secret in ("6:47", f"at {PLACE}", "Back door", f"every {weekday}"):
                assert secret not in page, (name, url, secret)
        assert client.get(f"/events/{event}/calendar.ics").status_code in (302, 404)
    page = client.get(f"/events/{event}").data.decode()
    assert "Quiet Club members&#39; event" in page and "Members see the time" in page and "Join the club" in page
    look(accounts, "Mem")
    page = client.get(f"/events/{event}").data.decode()
    assert "6:47 PM" in page and PLACE in page and "Members see the time" not in page
    assert b"BEGIN:VEVENT" in client.get(f"/events/{event}/calendar.ics").data


def test_members_only_posts_and_replies_cant_be_read_from_the_report_page(accounts, client, app, quiet_club):
    """The Report page quotes what's being reported, for any post number: members-only posts were readable there."""
    club, ids = quiet_club
    client.post("/posts/new", data={"as_club": str(club), "body": "Secret dinner", "members_only": "1"})
    client.post("/posts/new", data={"as_club": str(club), "body": "Hello all"})
    post, public = [r[0] for r in query(app, "SELECT id FROM posts ORDER BY id")]
    look(accounts, "Mem")
    client.post(f"/posts/{post}/replies", data={"body": "Secret reply"})
    reply = query(app, "SELECT id FROM post_replies")[0][0]
    assert "Secret dinner" in client.get(f"/report/post/{post}").data.decode()     # members can still report it
    for name in OUTSIDERS:
        look(accounts, name)
        for url in (f"/report/post/{post}", f"/report/reply/{reply}", f"/posts/{post}"):
            response = client.get(url)
            assert response.status_code in (302, 404) and b"Secret" not in response.data, (name, url)
        for url in ("/feed", f"/clubs/{club}", "/feed?show=myclubs"):
            assert "Secret" not in client.get(url, follow_redirects=True).data.decode(), (name, url)
    assert "Hello all" in client.get(f"/report/post/{public}").data.decode()


def test_making_one_week_members_only_says_the_others_are_still_open(accounts, client, app, quiet_club):
    """Each week is its own event: hiding one used to look like it hid the whole practice."""
    club, ids = quiet_club
    _friends(app, ids["Fan"], ids["Pending"])
    times = {"starts_at": form_time(timedelta(days=2)), "ends_at": form_time(timedelta(days=2, hours=1))}
    event = new_event(client, club, title="Morning drills", is_private="0", repeat="3", **times)
    look(accounts, "Fan")
    client.post(f"/events/{event}/join")
    client.post(f"/events/{event}/send", data={"friend": [ids["Pending"]]})
    _as(accounts, "Maya")
    change = event_form(title="Morning drills", sport="volleyball", location=PLACE, is_private="members", **times)
    page = client.post(f"/events/{event}/edit", data=change, follow_redirects=True).data.decode()
    assert "2 other weeks of Morning drills are still open to everyone" in page
    page = client.post(f"/events/{event}/edit", data=change, follow_redirects=True).data.decode()
    assert "still open to everyone" not in page                            # only when it changes
    look(accounts, "Pending")                                              # the card Fan sent before
    chat = client.get(f"/messages/{ids['Fan']}").data.decode()
    card = chat.split('class="chat-game"')[1].split("</a>")[0]
    assert "A club members&#39; event" in card and "Morning drills" not in card


def test_old_posts_stop_naming_a_members_only_practices_day(app):
    club = listed_club(app)
    with app.app_context():
        from sportive.db import init_db
        db = get_db()
        host = db.execute("INSERT INTO users (email, full_name, password_hash) VALUES ('a@uw.edu', 'A B', 'x')").lastrowid
        event = db.execute("INSERT INTO events (host_id, title, sport, location, starts_at, ends_at, skill_level)"
                           " VALUES (?, 'P', 'volleyball', ?, '2026-10-06 18:00', '2026-10-06 19:00', 'All levels')",
                           (host, PLACE)).lastrowid
        db.execute("INSERT INTO club_posts (club_id, body, created_at, event_id, weeks) VALUES (?, 'New members-only"
                   " events: every Tuesday for 8 weeks. Members: see the Events tab.', '2026-10-01 10:00', ?, 8)",
                   (club, event))
        db.execute("PRAGMA user_version = 4")
        db.commit()
        init_db()
        assert db.execute("SELECT body FROM club_posts").fetchone()[0] == \
            "New members-only events. Members: see the Events tab."


def test_posting_from_the_clubs_page_fills_in_its_sport(accounts, client, app, quiet_club):
    club, ids = quiet_club
    assert f"/feed?as={club}" in client.get(f"/clubs/{club}").data.decode()
    assert '<option value="volleyball" selected>' in client.get(f"/feed?as={club}").data.decode()
