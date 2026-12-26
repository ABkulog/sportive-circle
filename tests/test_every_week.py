"""FR-EVT-27, "Join every week" on a weekly game: one tap for all the weeks, and every week is still its own game."""
from sportive.db import get_db, link_weekly_games
from test_app import _as, _move_to_past, _people, event_form


def _weekly(client, app, title="Tuesday hoops", weeks="4", **form):
    client.post("/events/new", data=event_form(title=title, repeat=weeks, **form))
    with app.app_context():
        return [row[0] for row in get_db().execute("SELECT id FROM events WHERE title = ? ORDER BY starts_at", (title,))]


def _weeks_of(app, user_id):
    with app.app_context():
        return [row[0] for row in get_db().execute(
            "SELECT r.event_id FROM rsvps r JOIN events e ON e.id = r.event_id WHERE r.user_id = ? ORDER BY e.starts_at",
            (user_id,))]


def _change(app, sql, *params):
    with app.app_context():
        get_db().execute(sql, params)
        get_db().commit()


def test_one_tap_joins_every_week_and_any_week_can_be_left(accounts, client, app):
    ids = _people(accounts, app, "Maya", "Sam")
    _as(accounts, "Maya")
    weeks = _weekly(client, app)
    assert "weeks/join" not in client.get(f"/events/{weeks[0]}").data.decode()    # the host is in all of them
    _as(accounts, "Sam")
    assert "Join every week (4 games)" in client.get(f"/events/{weeks[1]}").data.decode()
    done = client.post(f"/events/{weeks[1]}/weeks/join", follow_redirects=True).data.decode()
    assert "You&#39;re in for 4 weeks!" in done and "weeks/join" not in done
    assert _weeks_of(app, ids["Sam"]) == weeks
    assert "no more weeks" in client.post(f"/events/{weeks[1]}/weeks/join", follow_redirects=True).data.decode()
    client.post(f"/events/{weeks[2]}/leave")
    assert _weeks_of(app, ids["Sam"]) == [weeks[0], weeks[1], weeks[3]]
    page = client.get(f"/events/{weeks[0]}").data.decode()
    assert "Leave every week" in page and " too</button>" in page                 # the one week left is offered by date
    _move_to_past(app, weeks[0])
    assert "You left 2 weeks" in client.post(f"/events/{weeks[1]}/weeks/leave", follow_redirects=True).data.decode()
    assert _weeks_of(app, ids["Sam"]) == [weeks[0]]                               # a week already played stays


def test_a_game_that_does_not_repeat_has_no_every_week_button(accounts, client, app):
    ids = _people(accounts, app, "Maya", "Sam")
    _as(accounts, "Maya")
    one, = _weekly(client, app, "One time", weeks="1")
    other = _weekly(client, app, "Other game", weeks="2")
    _as(accounts, "Sam")
    assert "weeks/join" not in client.get(f"/events/{one}").data.decode()
    client.post(f"/events/{one}/weeks/join")
    assert _weeks_of(app, ids["Sam"]) == []
    client.post(f"/events/{one}/join")
    client.post(f"/events/{other[0]}/weeks/leave")
    assert _weeks_of(app, ids["Sam"]) == [one]


def test_full_and_canceled_weeks_are_left_out(accounts, client, app):
    ids = _people(accounts, app, "Maya", "Sam", "Riley")
    _as(accounts, "Maya")
    weeks = _weekly(client, app, players="2")
    client.post(f"/events/{weeks[3]}/cancel")
    _as(accounts, "Riley")
    client.post(f"/events/{weeks[0]}/join")                                       # the last spot of week 1
    _as(accounts, "Sam")
    page = client.get(f"/events/{weeks[0]}").data.decode()
    assert ">Full</button>" in page and "Join the other 2 weeks" in page
    client.post(f"/events/{weeks[0]}/weeks/join")
    assert _weeks_of(app, ids["Sam"]) == weeks[1:3]
    with app.app_context():
        assert max(row[0] for row in get_db().execute("SELECT COUNT(*) FROM rsvps GROUP BY event_id")) == 2


def test_the_rules_of_each_week_still_hold(accounts, client, app):
    """Taken off one week: every other week, not that one. Blocked: none of them."""
    ids = _people(accounts, app, "Maya", "Sam", "Riley")
    _as(accounts, "Maya")
    weeks = _weekly(client, app)
    _as(accounts, "Sam")
    client.post(f"/events/{weeks[0]}/join")
    _as(accounts, "Maya")
    client.post(f"/events/{weeks[0]}/players/{ids['Sam']}/remove")
    _as(accounts, "Sam")
    client.post(f"/events/{weeks[0]}/weeks/join")
    assert _weeks_of(app, ids["Sam"]) == weeks[1:]
    _change(app, "INSERT INTO blocks (blocker_id, blocked_id, created_at) VALUES (?, ?, '2026-01-01 10:00')",
            ids["Maya"], ids["Riley"])
    _as(accounts, "Riley")
    assert "weeks/join" not in client.get(f"/events/{weeks[0]}").data.decode()
    client.post(f"/events/{weeks[0]}/weeks/join")
    assert _weeks_of(app, ids["Riley"]) == []


def test_a_private_weekly_game_asks_for_the_password_first(accounts, client, app):
    ids = _people(accounts, app, "Maya", "Sam")
    _as(accounts, "Maya")
    weeks = _weekly(client, app, is_private="1", password="huskies1")
    _change(app, "UPDATE events SET password = 'different' WHERE id = ?", weeks[3])
    _as(accounts, "Sam")
    assert "weeks/join" not in client.get(f"/events/{weeks[0]}").data.decode()
    client.post(f"/events/{weeks[0]}/weeks/join")
    assert _weeks_of(app, ids["Sam"]) == []
    client.post(f"/events/{weeks[0]}/join", data={"password": "huskies1"})
    assert "Join the other 2 weeks" in client.get(f"/events/{weeks[0]}").data.decode()
    client.post(f"/events/{weeks[0]}/weeks/join")
    assert _weeks_of(app, ids["Sam"]) == weeks[:3]                                # not the one with a new password


def test_joining_one_week_from_a_card_says_there_are_more(accounts, client, app):
    _people(accounts, app, "Maya", "Sam")
    _as(accounts, "Maya")
    weeks = _weekly(client, app)
    _as(accounts, "Sam")
    page = client.post(f"/events/{weeks[0]}/join", data={"next": "/"}, follow_redirects=True).data.decode()
    assert "It&#39;s a weekly game: open it to join every week." in page


def test_weekly_games_from_before_get_the_button_too(accounts, client, app):
    """An older database: weeks posted together are linked; the same game posted another day is its own."""
    _people(accounts, app, "Maya")
    _as(accounts, "Maya")
    weeks = _weekly(client, app)
    one, = _weekly(client, app, "One time", weeks="1")
    _change(app, "UPDATE events SET series_id = NULL")
    _change(app, "UPDATE events SET created_at = '2026-01-01 10:00:00' WHERE id = ?", weeks[3])
    with app.app_context():
        link_weekly_games(get_db())
        linked = dict(get_db().execute("SELECT id, series_id FROM events").fetchall())
    assert linked == {**{week: weeks[0] for week in weeks[:3]}, weeks[3]: None, one: None}
