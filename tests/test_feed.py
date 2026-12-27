"""The feed: posts with a sport tag, photos, plans with "I'm in", and what clubs and games add to it."""
import re
from datetime import timedelta
from io import BytesIO

from conftest import make_image
from sportive.db import get_db
from sportive.timeutil import now_local, to_db

def approved_club(app, officer_email, name="UW Run Club", sport="running"):
    """A verified club with one officer (made directly: the sign-up form is tested in test_app.py)."""
    with app.app_context():
        db = get_db()
        officer = db.execute("SELECT id FROM users WHERE email = ?", (officer_email,)).fetchone()[0]
        club = db.execute(
            """INSERT INTO clubs (name, sport, description, created_by, status, created_at)
               VALUES (?, ?, 'Weekly runs, all paces.', ?, 'approved', ?)""",
            (name, sport, officer, to_db(now_local()))).lastrowid
        db.execute("INSERT INTO club_members (club_id, user_id, role, joined_at) VALUES (?, ?, 'officer', ?)",
                   (club, officer, to_db(now_local())))
        db.commit()
    return club


def user_id(app, email):
    with app.app_context():
        return get_db().execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()[0]


def as_user(accounts, email):
    accounts.logout()
    accounts.login(email=email)


def post(client, **fields):
    data = {"sport": "running", "body": "", **fields}
    return client.post("/posts/new", data=data, content_type="multipart/form-data", follow_redirects=True)


def form_time(delta):
    return (now_local() + delta).strftime("%Y-%m-%dT%H:%M")


def test_posts_reach_people_who_play_that_sport(accounts, client, app):
    accounts.signup(email="maya@uw.edu", name="Maya Chen", sports=("running",))
    page = post(client, body="First 10K under 50 minutes! 🏃").data.decode()
    assert "Posted!" in page and "First 10K under 50 minutes!" in page and "#running" in page
    accounts.logout()
    accounts.signup(email="runner@uw.edu", sports=("running", "hiking"))
    assert "First 10K under 50 minutes!" in client.get("/feed").data.decode()          # same sport: in the feed
    accounts.logout()
    accounts.signup(email="hooper@uw.edu", sports=("basketball",))
    assert "First 10K under 50 minutes!" not in client.get("/feed").data.decode()      # not their sport
    channel = client.get("/feed?sport=running").data.decode()                          # but the #running channel
    assert "First 10K under 50 minutes!" in channel and 'aria-current="page"' in channel


def test_a_post_needs_a_sport_and_something_to_say(accounts, client):
    accounts.signup()
    assert "Tag your post with a sport." in post(client, sport="", body="hi").data.decode()
    assert "Write something, or add a photo or a video." in post(client, body="   ").data.decode()
    assert "up to 1000 characters" in post(client, body="x" * 1001).data.decode()


def test_up_to_ten_photos_cleaned_and_only_for_people_who_can_see_the_post(accounts, client, app):
    accounts.signup(email="maya@uw.edu", sports=("weightlifting",))
    photos = [(BytesIO(make_image()), f"pump{n}.png") for n in range(3)]
    page = post(client, sport="weightlifting", body="Leg day PR", photos=photos).data.decode()
    assert "Posted!" in page and "Photo 1 of 3 from" in page and "Photo 3 of 3 from" in page   # small squares, tap for big
    with app.app_context():
        post_id = get_db().execute("SELECT id FROM posts").fetchone()[0]
    image = client.get(f"/posts/{post_id}/photos/2")
    assert image.status_code == 200 and image.mimetype == "image/jpeg" and image.data[:2] == b"\xff\xd8"
    too_many = [(BytesIO(make_image()), f"p{n}.png") for n in range(11)]
    assert "up to 10 photos" in post(client, sport="weightlifting", photos=too_many).data.decode()
    assert "Write something" not in post(client, sport="weightlifting", photos=[(BytesIO(make_image()), "a.png")]).data.decode()
    accounts.logout()
    assert client.get(f"/posts/{post_id}/photos/2").status_code == 302                  # logged out: log in first


def test_a_plan_post_is_a_real_game_people_can_join(accounts, client, app):
    accounts.signup(email="maya@uw.edu", name="Maya Chen", sports=("hiking",))
    page = post(client, sport="hiking", body="Hiking Mt Si tomorrow, have a car, need 2 more",
                plan="1", starts_at=form_time(timedelta(days=1)), duration="480",
                location="Off campus (see note)", spots="2").data.decode()
    assert "People can tap I&#39;m in" in page and "Hosting" in page and "1</strong>/3 going" in page
    with app.app_context():
        db = get_db()
        event = db.execute("SELECT * FROM events").fetchone()
        assert db.execute("SELECT event_id FROM posts").fetchone()[0] == event["id"]
    assert event["title"] == "Hiking off campus" and event["max_players"] == 3       # named, not the post repeated
    assert "Hiking Mt Si" in event["note"]
    accounts.logout()
    accounts.signup(email="sam@uw.edu", sports=("hiking",))
    feed = client.get("/feed").data.decode()
    assert "I'm in</button>" in feed and "posted a game" not in feed                # shown once, as the post
    client.post(f"/events/{event['id']}/join")
    assert "You're in</span>" in client.get("/feed").data.decode()


def test_plans_are_checked_like_games(accounts, client):
    accounts.signup(sports=("basketball",))
    plan = dict(plan="1", sport="basketball", body="Run it back", duration="120", spots="3")
    assert "can&#39;t be played at" in post(client, **plan, starts_at=form_time(timedelta(days=1)),
                                             location="Burke-Gilman Trail").data.decode()
    assert "hasn&#39;t passed" in post(client, **plan, starts_at=form_time(timedelta(hours=-2)),
                                       location="IMA (Intramural Activities Building)").data.decode()
    assert "How many more people" in post(client, **{**plan, "spots": "0"}, starts_at=form_time(timedelta(days=1)),
                                          location="IMA (Intramural Activities Building)").data.decode()


def test_blocked_and_suspended_people_disappear_from_the_feed(accounts, client, app):
    app.config["ADMIN_EMAILS"] = "admin@uw.edu"
    accounts.signup(email="troll@uw.edu", sports=("running",))
    post(client, body="Troll post")
    troll = user_id(app, "troll@uw.edu")
    accounts.logout()
    accounts.signup(email="me@uw.edu", sports=("running",))
    assert "Troll post" in client.get("/feed").data.decode()
    client.post(f"/block/{troll}")
    assert "Troll post" not in client.get("/feed").data.decode()
    accounts.logout()
    accounts.signup(email="other@uw.edu", sports=("running",))
    assert "Troll post" in client.get("/feed").data.decode()
    accounts.logout()
    accounts.signup(email="admin@uw.edu", sports=("running",))
    client.post(f"/admin/users/{troll}/suspend")
    as_user(accounts, "other@uw.edu")
    assert "Troll post" not in client.get("/feed").data.decode()


def test_report_and_delete_posts(accounts, client, app):
    app.config["ADMIN_EMAILS"] = "admin@uw.edu"
    accounts.signup(email="maya@uw.edu", sports=("running",))
    post(client, body="Something not OK", photos=[(BytesIO(make_image()), "a.png")])
    with app.app_context():
        post_id = get_db().execute("SELECT id FROM posts").fetchone()[0]
    accounts.logout()
    accounts.signup(email="sam@uw.edu", sports=("running",))
    feed = client.get("/feed").data.decode()
    assert f"/report/post/{post_id}" in feed and f"/posts/{post_id}/delete" not in feed   # not theirs to delete
    assert client.post(f"/posts/{post_id}/delete").status_code == 403
    client.post(f"/report/post/{post_id}", data={"reason": "sexual"})
    accounts.logout()
    accounts.signup(email="admin@uw.edu", sports=("running",))
    queue = client.get("/admin/reports").data.decode()
    assert "Feed post" in queue and "Something not OK" in queue and "[1 photo]" in queue
    assert f"/posts/{post_id}" in queue
    assert f"/posts/{post_id}/delete" in client.get(f"/posts/{post_id}").data.decode()    # admins can delete it
    client.post(f"/posts/{post_id}/delete")
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM post_photos").fetchone()[0] == 0     # photos go too


def test_authors_delete_their_posts_and_a_plan_keeps_its_game(accounts, client, app):
    accounts.signup(sports=("hiking",))
    post(client, sport="hiking", body="Hike Saturday", plan="1", starts_at=form_time(timedelta(days=2)),
         duration="240", location="Off campus (see note)", spots="3")
    with app.app_context():
        post_id = get_db().execute("SELECT id FROM posts").fetchone()[0]
    page = client.post(f"/posts/{post_id}/delete", follow_redirects=True).data.decode()
    assert "Post deleted. The plan&#39;s game is still on" in page
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM events WHERE cancelled = 0").fetchone()[0] == 1


def test_posting_is_limited_per_hour(accounts, client):
    accounts.signup(sports=("running",))
    for n in range(10):
        post(client, body=f"Post {n}")
    assert "up to 10 times an hour" in post(client, body="One more").data.decode()


def test_club_posts_and_new_games_fill_the_feed(accounts, client, app):
    accounts.signup(email="officer@uw.edu", sports=("running",))
    club = approved_club(app, "officer@uw.edu")
    client.post(f"/clubs/{club}/posts", data={"body": "Tuesday run moved to Green Lake 🏃"})
    accounts.logout()
    accounts.signup(email="hooper@uw.edu", sports=("basketball",))
    client.post("/events/new", data={"title": "Pickup 5v5", "sport": "basketball",
                                     "location": "IMA (Intramural Activities Building)", "skill_level": "Casual",
                                     "starts_at": form_time(timedelta(days=1)),
                                     "ends_at": form_time(timedelta(days=1, hours=2)), "players": "10", "note": ""})
    accounts.logout()
    accounts.signup(email="fresh@uw.edu", sports=("running", "basketball"))
    feed = client.get("/feed").data.decode()
    assert "Tuesday run moved to Green Lake" in feed and "UW Run Club" in feed and "Club ·" in feed
    # Games aren't posts in the feed; they're in "This week" at the top (FR-FEED-36), with a link to Play
    week = feed[feed.index('id="this-week-title"'):feed.index("Every game on Play")]
    assert "Pickup 5v5" in week and feed.count(">Pickup 5v5</a>") == 1
    followed = client.post(f"/clubs/{club}/follow", data={"next": "/feed"})
    assert followed.headers["Location"] == "/feed"                                       # + Follow stays on the feed
    assert 'class="head-follow"' not in client.get("/feed").data.decode()


def test_feed_is_home_and_has_rules(accounts, client):
    accounts.signup()
    home = client.get("/feed").data.decode()
    assert 'class="tab is-active" href="/feed"' in home and ">Play<" in home
    assert "<span>Poll</span>" in home and "Make it a plan" not in home and 'href="/rules"' in home and 'data-max-files="10"' in home
    rules = client.get("/rules").data.decode()
    assert "physique and progress photos are welcome" in rules and "Nudity or sexual content" in rules and "18 and older" in rules


def test_older_posts_page_by_page(accounts, client, app):
    accounts.signup(sports=("running",))
    me = user_id(app, "dubs@uw.edu")
    with app.app_context():
        db = get_db()
        for n in range(30):
            db.execute("INSERT INTO posts (author_id, sport, body, created_at) VALUES (?, 'running', ?, ?)",
                       (me, f"Run number {n}", to_db(now_local() - timedelta(minutes=30 - n))))
        db.commit()
    first = client.get("/feed").data.decode()
    assert "Run number 29" in first and "Run number 2<" not in first
    older = re.search(r'href="(/feed\?before=[^"]+)"', first).group(1).replace("&amp;", "&")
    second = client.get(older).data.decode()
    assert "Run number 2<" in second and "Run number 29" not in second


def test_home_shows_how_many_new_posts_until_you_open_the_feed(accounts, client):
    accounts.signup(email="me@uw.edu", sports=("running",))
    accounts.logout()
    accounts.signup(email="maya@uw.edu", sports=("running",))
    post(client, body="Sunrise run anyone?")
    post(client, body="Track at 7")
    post(client, sport="basketball", body="Not my sport")                 # not counted for a runner
    as_user(accounts, "me@uw.edu")
    games = client.get("/").data.decode()
    assert re.search(r'href="/feed"[^>]*>.*?<span class="count-dot">2</span>', games, re.S)  # on the Home tab
    client.get("/feed")                                                    # seen
    assert '<span class="count-dot">2</span>' not in client.get("/").data.decode()


def test_paging_never_skips_posts_from_the_same_minute(accounts, client, app):
    accounts.signup(sports=("running",))
    me = user_id(app, "dubs@uw.edu")
    same_minute = to_db(now_local() - timedelta(minutes=5))
    with app.app_context():
        db = get_db()
        for n in range(40):                                    # 40 posts in one minute: across two pages
            db.execute("INSERT INTO posts (author_id, sport, body, created_at) VALUES (?, 'running', ?, ?)",
                       (me, f"Lap {n}.", same_minute))
        db.commit()
    seen = []
    page = client.get("/feed").data.decode()
    while True:
        seen += re.findall(r"Lap (\d+)\.", page)
        more = re.search(r'href="(/feed\?before=[^"]+)"', page)
        if not more:
            break
        page = client.get(more.group(1).replace("&amp;", "&")).data.decode()
    assert sorted(map(int, seen)) == list(range(40))          # every one, once


def test_home_starts_with_coming_up_and_has_no_news(accounts, client, app, monkeypatch):
    """FR-FEED-36: Home starts with "Coming up": up to 4 games, trips and club practices in the next two weeks for
    your sports (open to you, not full, not private). FR-FEED-41: no GoHuskies news on Home (Vince: "it looks like a
    news feed"), unless HOME_NEWS is turned on."""
    from datetime import timedelta
    import sportive.news as news
    from sportive.timeutil import now_local, to_db
    from sportive.db import get_db
    accounts.signup(email="maya@uw.edu", sports=("soccer",))
    me = user_id(app, "maya@uw.edu")
    now = now_local()
    with app.app_context():
        db = get_db()
        for title, days in (("Soccer at Denny", 2), ("Soccer in ten days", 10), ("Next month soccer", 20)):
            game = db.execute("""INSERT INTO events (host_id, title, sport, location, starts_at, ends_at, skill_level,
                                 max_players) VALUES (?, ?, 'soccer', 'Denny Field', ?, ?, 'All levels', 10)""",
                              (me, title, to_db(now + timedelta(days=days)),
                               to_db(now + timedelta(days=days, hours=1)))).lastrowid
            db.execute("INSERT INTO rsvps (event_id, user_id, created_at) VALUES (?, ?, ?)", (game, me, to_db(now)))
        db.commit()
    story = {"kind": "news", "at": to_db(now), "story": {"link": "https://gohuskies.com/x", "title": "Huskies win",
             "sport": "soccer", "team": "Husky Men's Soccer", "summary": ""}, "emoji": ""}
    monkeypatch.setattr(news, "feed_news", lambda *a, **k: [dict(story)])
    client.post("/posts/new", data={"body": "Anyone up for a kickabout", "sport": "soccer"})
    page = client.get("/feed").data.decode()
    assert "Coming up" in page and "Soccer at Denny" in page and "Soccer in ten days" in page
    assert "Next month soccer" not in page and page.index("Coming up") < page.index("Anyone up for a kickabout")
    assert "Huskies win" not in page and "Huskies win" not in client.get("/feed?sport=soccer").data.decode()
    app.config["HOME_NEWS"] = True                                  # the switch brings it back, after posts
    page = client.get("/feed").data.decode()
    assert page.index("Anyone up for a kickabout") < page.index("Huskies win")


def test_an_empty_home_offers_something_to_do(accounts, client, app, monkeypatch):
    """FR-FEED-41: with nothing coming up, Home says so in one line with Post a game (and, in ski season, Post a
    ski & snowboard trip), and "Suggested for you" (clubs and people who play your sports) fills the space."""
    import sportive.posts as posts
    from datetime import datetime
    accounts.signup(email="officer@uw.edu", sports=("snow",))
    approved_club(app, "officer@uw.edu", name="Husky Ski & Board", sport="snow")
    accounts.logout()
    accounts.signup(email="sam@uw.edu", name="Sam Okafor", sports=("snow",))
    with app.app_context():
        get_db().execute("UPDATE users SET show_in_sports = 1")
        get_db().commit()
    accounts.logout()
    accounts.signup(email="new@uw.edu", sports=("snow",))
    monkeypatch.setattr(posts, "now_local", lambda: datetime(2027, 1, 10, 12, 0))
    page = client.get("/feed").data.decode()
    assert "Nothing in your sports in the next two weeks yet." in page and "Post a game" in page
    assert "Post a ski &amp; snowboard trip" in page and 'href="/events/new?sport=snow"' in page
    assert "Suggested for you" in page and "Husky Ski &amp; Board" in page and "Sam Okafor" in page
    monkeypatch.setattr(posts, "now_local", lambda: datetime(2027, 7, 10, 12, 0))
    assert "Post a ski &amp; snowboard trip" not in client.get("/feed").data.decode()   # not in summer


def test_nothing_in_your_sports_shows_whats_happening_in_others(accounts, client, app):
    """FR-FEED-42 (Vince: "if nothing is happening for what u like, just have like a what's happening"): with no
    games in your sports, Home shows the games coming up in any sport under "What's happening", with one line
    saying they're not your sports. A sport's own channel still says there's nothing in that sport."""
    accounts.signup(email="host@uw.edu", sports=("soccer",))
    me = user_id(app, "host@uw.edu")
    now = now_local()
    with app.app_context():
        db = get_db()
        db.execute("""INSERT INTO events (host_id, title, sport, location, starts_at, ends_at, skill_level, max_players)
                      VALUES (?, 'Kickabout at Denny', 'soccer', 'Denny Field', ?, ?, 'All levels', 10)""",
                   (me, to_db(now + timedelta(days=2)), to_db(now + timedelta(days=2, hours=1))))
        db.commit()
    accounts.logout()
    accounts.signup(email="hooper@uw.edu", sports=("basketball",))
    page = client.get("/feed").data.decode()
    assert ">What's happening</h2>" in page and "Nothing in your sports yet, so here's what else is going on." in page
    assert "Kickabout at Denny" in page and 'href="/?scope=all">Every game on Play' in page
    assert "Nothing in your sports in the next two weeks yet" not in page
    channel = client.get("/feed?sport=basketball").data.decode()
    assert "Kickabout at Denny" not in channel and "Nothing in Basketball in the next two weeks yet." in channel
    with app.app_context():
        get_db().execute("UPDATE events SET sport = 'basketball', location = 'IMA (Intramural Activities Building)'")
        get_db().commit()
    mine = client.get("/feed").data.decode()                     # once your sport has a game: Coming up, as usual
    assert ">Coming up</h2>" in mine and ">What's happening</h2>" not in mine


def test_game_cards_show_who_is_going_but_never_for_private_games(accounts, client, app):
    """FR-FEED-43: a game's card shows up to 3 faces of who's going and "You, Maya going" (you first). A private
    game shows nobody to outsiders, like its player list; someone you blocked never shows."""
    from test_app import event_form, event_id_from
    accounts.signup(email="maya@uw.edu", name="Maya Chen", sports=("basketball",))
    open_game = event_id_from(client.post("/events/new", data=event_form(title="Open hoops")))
    secret = event_id_from(client.post("/events/new", data=event_form(title="Secret hoops", is_private="1",
                                                                       password="hoops-river-12")))
    accounts.logout()
    accounts.signup(email="jo@uw.edu", name="Jo Park", sports=("basketball",))
    client.post(f"/events/{open_game}/join")
    page = client.get("/?scope=all").data.decode()
    def card(game):
        start = page.index(f'id="game-{game}"')
        return page[start:page.index('class="event-side"', start)]
    assert 'class="faces"' in card(open_game) and "You, Maya going" in card(open_game)
    assert 'class="faces"' not in card(secret) and "Maya" not in card(secret)
    with app.app_context():
        get_db().execute("INSERT INTO blocks (blocker_id, blocked_id, created_at) VALUES (?, ?, ?)",
                         (user_id(app, "jo@uw.edu"), user_id(app, "maya@uw.edu"), to_db(now_local())))
        get_db().commit()
    page = client.get("/me/events").data.decode()
    assert "You, Maya" not in page and "Maya going" not in page


def test_home_has_story_circles_and_the_ski_button_stays(accounts, client, app, monkeypatch):
    """FR-FEED-43: Home starts with circles like Instagram's stories: Today, This week, Mountain (ski season only)
    and the clubs you follow, each one tap away. Not in a sport's channel. FR-SKI-1: in ski season Post a ski &
    snowboard trip stays under Coming up even when there are games."""
    import sportive.posts as posts
    from datetime import datetime
    accounts.signup(email="officer@uw.edu", sports=("snow",))
    club = approved_club(app, "officer@uw.edu", name="Husky Ski & Board", sport="snow")
    me = user_id(app, "officer@uw.edu")
    with app.app_context():
        get_db().execute("""INSERT INTO events (host_id, title, sport, location, starts_at, ends_at, skill_level,
                            max_players) VALUES (?, 'Stevens day', 'snow', 'Stevens Pass', ?, ?, 'All levels', 4)""",
                         (me, to_db(now_local() + timedelta(days=3)), to_db(now_local() + timedelta(days=3, hours=8))))
        get_db().commit()
    accounts.logout()
    accounts.signup(email="fan@uw.edu", sports=("snow",))
    client.post(f"/clubs/{club}/follow", data={"next": "/feed"})
    monkeypatch.setattr(posts, "now_local", lambda: datetime(2027, 1, 10, 12, 0))
    page = client.get("/feed").data.decode()
    row = page[page.index('class="story-row"'):page.index("</nav>", page.index('class="story-row"'))]
    assert 'href="/?scope=all&amp;when=today"' in row and ">Today<" in row and "Tonight" not in row and ">This week<" in row
    assert 'href="/?scope=all&amp;sport=snow"' in row and ">Mountain<" in row and "Husky Ski &amp; Board" in row
    assert "Post a ski &amp; snowboard trip" in page
    monkeypatch.setattr(posts, "now_local", lambda: datetime(2027, 7, 10, 12, 0))
    summer = client.get("/feed").data.decode()
    assert ">Mountain<" not in summer.split('class="story-row"')[1].split("</nav>")[0]
    assert 'class="story-row"' not in client.get("/feed?sport=snow").data.decode()

def test_ski_trips_come_first_in_coming_up_in_ski_season(accounts, client, app):
    """FR-FEED-41: in ski season a trip to the mountain is listed before a game that starts sooner."""
    from datetime import timedelta
    from sportive.timeutil import now_local, to_db
    import sportive.posts as posts
    accounts.signup(email="maya@uw.edu", sports=("snow", "soccer"))
    me = user_id(app, "maya@uw.edu")
    now = now_local()
    with app.app_context():
        db = get_db()
        for title, sport, place, days in (("Soccer soon", "soccer", "Denny Field", 1),
                                          ("Stevens Saturday", "snow", "Stevens Pass", 5)):
            db.execute("""INSERT INTO events (host_id, title, sport, location, starts_at, ends_at, skill_level,
                          max_players) VALUES (?, ?, ?, ?, ?, ?, 'All levels', 10)""",
                       (me, title, sport, place, to_db(now + timedelta(days=days)),
                        to_db(now + timedelta(days=days, hours=2))))
        db.commit()
    winter = now.month in posts.SKI_SEASON_MONTHS
    page = client.get("/feed").data.decode()
    assert (page.index("Stevens Saturday") < page.index("Soccer soon")) == winter


def test_a_busy_ski_week_leaves_room_for_other_games_on_home(accounts, client, app, monkeypatch):
    """FR-FEED-36: in ski season the next two trips come first in Coming up; more trips only fill the spots that other
    games leave. Four trips used to push every other game off Home."""
    from datetime import datetime
    import sportive.posts as posts
    accounts.signup(email="maya@uw.edu", sports=("snow", "soccer"))
    me = user_id(app, "maya@uw.edu")
    monkeypatch.setattr(posts, "now_local", lambda: datetime(2027, 1, 10, 12, 0))

    def add(title, sport, place, day):
        with app.app_context():
            get_db().execute("""INSERT INTO events (host_id, title, sport, location, starts_at, ends_at, skill_level,
                                max_players) VALUES (?, ?, ?, ?, ?, ?, 'All levels', 10)""",
                             (me, title, sport, place, f"2027-01-{day} 09:00", f"2027-01-{day} 11:00"))
            get_db().commit()

    def shown():
        page = client.get("/feed").data.decode()
        titles = ["Trip A", "Trip B", "Trip C", "Trip D", "Trip E", "Soccer one", "Soccer two", "Soccer three"]
        return sorted((title for title in titles if title in page), key=page.index)

    for day, letter in enumerate("ABCDE", start=11):
        add(f"Trip {letter}", "snow", "Stevens Pass", day)
    assert shown() == ["Trip A", "Trip B", "Trip C", "Trip D"]            # only trips: they fill it
    add("Soccer one", "soccer", "Denny Field", 18)
    assert shown() == ["Trip A", "Trip B", "Soccer one", "Trip C"]        # one game: seen, one more trip after it
    add("Soccer two", "soccer", "Denny Field", 19)
    add("Soccer three", "soccer", "Denny Field", 20)
    assert shown() == ["Trip A", "Trip B", "Soccer one", "Soccer two"]


def test_snow_falls_when_you_open_the_site_december_to_march(accounts, client, app, monkeypatch):
    """FR-INFO-9: signed in, December to March, the page carries the snow (data-snow and snow.js, which shows it
    once per visit and never with reduce motion). Not from April, and not for visitors."""
    from datetime import datetime
    import sportive
    accounts.signup(sports=("snow",))
    monkeypatch.setattr(sportive, "now_local", lambda: datetime(2027, 1, 10, 12, 0))
    page = client.get("/feed").data.decode()
    assert " data-snow>" in page and "/static/snow.js" in page
    for month in (4, 7, 11):
        monkeypatch.setattr(sportive, "now_local", lambda: datetime(2027, month, 10, 12, 0))
        page = client.get("/feed").data.decode()
        assert "data-snow" not in page and "snow.js" not in page
    monkeypatch.setattr(sportive, "now_local", lambda: datetime(2027, 1, 10, 12, 0))
    accounts.logout()
    assert "snow.js" not in client.get("/").data.decode()
    script = app.open_resource("static/snow.js").read().decode()
    assert "prefers-reduced-motion" in script and "sessionStorage" in script and "pointer-events" not in script
    assert "snow-started" in script and "DURATION = 12000" in script   # 10 s across pages, then a 2 s fade
    css = app.open_resource("static/style.css").read().decode()
    assert ".snowfall { position: fixed; inset: 0;" in css and "pointer-events: none" in css.split(".snowfall {")[1].split("}")[0]


def test_suggested_letters_are_centered_and_the_ski_button_has_icons(accounts, client, app, monkeypatch):
    """FR-INFO-10: the name under a suggestion has its own class, so the letter circle keeps its centering, and the
    circles line up. FR-INFO-9: Post a ski & snowboard trip shows skis and a snowboard."""
    import sportive.posts as posts
    from datetime import datetime
    accounts.signup(email="officer@uw.edu", sports=("snow",))
    approved_club(app, "officer@uw.edu", name="Husky Ski & Board", sport="snow")
    accounts.logout()
    accounts.signup(email="new@uw.edu", sports=("snow",), photo=False)
    monkeypatch.setattr(posts, "now_local", lambda: datetime(2027, 1, 10, 12, 0))
    page = client.get("/feed").data.decode()
    assert re.search(r'<span class="club-emoji"[^>]*>H</span><span class="pick-name">Husky Ski &amp; Board</span>', page)
    assert '<use href="#i-skis"/>' in page and '<use href="#i-snowboard"/>' in page
    css = app.open_resource("static/style.css").read().decode()
    assert ".pick a span {" not in css and ".pick a .pick-name {" in css
    assert ".clubs-for-you .pick-row { align-items: flex-start; }" in css
