"""'Maya posted a game': tell a host's friends (and a club's followers and members) when a new game goes up.

Everyone who'd see the game gets a notice in their bell, and an email with a button to the game (where they can
join), unless they turned that email off in Settings. Never for private games; members-only club events only go
to members; nobody blocked (either way), suspended, already in it, or outside who the game is open to. At most
EMAILS_PER_DAY of these emails per person a day, so a busy friend list can't flood an inbox.

Students who picked the sport hear about pickup games too, even with no friends here yet: at most one a day.
"""
import logging
import threading
from datetime import timedelta

from flask import current_app, url_for

from .constants import OPEN_TO_GENDERS, SPORTS, STATED_GENDERS
from .db import get_db
from .links import public_url
from .mail import compose, send_email
from .unsubscribe import unsubscribe_url
from .timeutil import fmt_when, now_local, to_db

log = logging.getLogger(__name__)

EMAILS_PER_DAY = 3
NOTICES_PER_HOST_PER_DAY = 5  # "Maya posted a game" notices from one host to one person a day


def audience(event):
    """Who hears about this new game: the host's friends, plus the club's followers and members for a club
    event (members only, for members-only events). Returns rows of (id, full_name, email, gender, wants_email)."""
    if event["is_private"]:
        return []
    db = get_db()
    params = {"host": event["host_id"], "event": event["id"], "club": event["club_id"] or 0}
    friends = """SELECT CASE WHEN f.requester_id = :host THEN f.addressee_id ELSE f.requester_id END
                 FROM friendships f WHERE f.status = 'accepted' AND (f.requester_id = :host OR f.addressee_id = :host)"""
    club_people = ("SELECT m.user_id FROM club_members m WHERE m.club_id = :club AND m.role IN "
                   + ("('member', 'officer')" if event["members_only"]
                      # people waiting on a join request still follow the club: they hear about its games too
                      else "('follower', 'requested', 'tryout', 'member', 'officer')"))
    people = club_people if event["members_only"] else f"{friends} UNION {club_people}"
    rows = db.execute(
        f"""SELECT u.id, u.full_name, u.email, u.gender, u.email_friend_games AS wants_email FROM users u
            WHERE u.id IN ({people}) AND u.id != :host AND u.verified = 1 AND u.suspended = 0
              AND u.id NOT IN (SELECT user_id FROM rsvps WHERE event_id = :event)
              AND u.id NOT IN (SELECT guest_id FROM invites WHERE event_id = :event AND status IN ('pending', 'requested'))
              AND u.id NOT IN (SELECT blocked_id FROM blocks WHERE blocker_id = :host)
              AND u.id NOT IN (SELECT blocker_id FROM blocks WHERE blocked_id = :host)""", params).fetchall()
    groups = OPEN_TO_GENDERS.get(event["open_to"])
    return [r for r in rows if not (groups and r["gender"] in STATED_GENDERS and r["gender"] not in groups)]


def sport_audience(event, told):
    """Students who picked this game's sport and don't hear about it already (`told`: friends and club people).
    Pickup games anyone can join only, and at most one of these a day per person, whoever hosts."""
    if event["is_private"] or event["club_id"] or event["team_size"]:
        return []
    rows = get_db().execute(
        """SELECT u.id, u.full_name, u.email, u.gender, u.email_sport_games AS wants_email FROM users u
           WHERE u.id IN (SELECT user_id FROM user_sports WHERE sport = :sport)
             AND u.id != :host AND u.verified = 1 AND u.suspended = 0
             AND u.id NOT IN (SELECT user_id FROM rsvps WHERE event_id = :event)
             AND u.id NOT IN (SELECT guest_id FROM invites WHERE event_id = :event AND status IN ('pending', 'requested'))
             AND u.id NOT IN (SELECT blocked_id FROM blocks WHERE blocker_id = :host)
             AND u.id NOT IN (SELECT blocker_id FROM blocks WHERE blocked_id = :host)
             AND u.id NOT IN (SELECT user_id FROM notices WHERE kind = 'sport_games' AND created_at >= :since)
             -- (joining a game clears its notice, so the emails sent today count too)
             AND u.id NOT IN (SELECT user_id FROM game_alerts WHERE sent_at >= :since)""",
        {"sport": event["sport"], "host": event["host_id"], "event": event["id"],
         "since": to_db(now_local() - timedelta(days=1))}).fetchall()
    groups = OPEN_TO_GENDERS.get(event["open_to"])
    return [r for r in rows if r["id"] not in told
            and not (groups and r["gender"] in STATED_GENDERS and r["gender"] not in groups)]


def announcement_text(event):
    """What a "posted a game" notice says (also rewritten when the game's time, place or title changes)."""
    from .events import event_title  # events.py imports this module
    via = f" for {event['club_name']}" if event["club_id"] else ""
    return f"{event['host_name'].split()[0]} posted {event_title(event)}{via} ({fmt_when(event['starts_at'])}). Want in?"


def update_announcements(event):
    """A game was edited: "Maya posted Hoops (Sat 3 PM). Want in?" in friends' bells says the new time and title,
    or goes away if the game is now private (it's no longer a call to everyone). The caller commits."""
    key = f"friend_game:{event['id']}"
    if event["is_private"]:
        get_db().execute("DELETE FROM notices WHERE key = ?", (key,))
    else:
        get_db().execute("UPDATE notices SET text = ? WHERE key = ?", (announcement_text(event), key))


def announce_new_game(event):
    """Call right after a game is posted (and committed). Bell notices now; emails just after the page answers."""
    from .events import event_title, place_name  # events.py imports this module
    from .notifications import notify
    db = get_db()
    db.commit()
    db.execute("BEGIN IMMEDIATE")  # who to tell and the notices in one go: a block at the same moment is seen
    friends = audience(event)
    people = [(person, "friend_games") for person in friends]
    people += [(person, "sport_games") for person in sport_audience(event, {person["id"] for person in friends})]
    if not people:
        db.commit()
        return 0
    host = event["host_name"].split()[0]
    title, when = event_title(event), fmt_when(event["starts_at"])
    via = f" for {event['club_name']}" if event["club_id"] else ""
    link = url_for("events.detail", event_id=event["id"])
    since = to_db(now_local() - timedelta(days=1))
    to_email = []
    for person, kind in people:
        if db.execute("""SELECT COUNT(*) FROM notices WHERE user_id = ? AND created_at >= ? AND key IN
                         (SELECT 'friend_game:' || id FROM events WHERE host_id = ?)""",
                      (person["id"], since, event["host_id"])).fetchone()[0] >= NOTICES_PER_HOST_PER_DAY:
            continue  # enough from this host today: one person can't fill a friend's bell
        notify(person["id"], kind, f"{host} posted {title}{via} ({when}). Want in?", link,
               key=f"friend_game:{event['id']}")
        if person["wants_email"] and db.execute(
                "SELECT COUNT(*) FROM game_alerts WHERE user_id = ? AND sent_at >= ?",
                (person["id"], since)).fetchone()[0] < EMAILS_PER_DAY:
            db.execute("INSERT OR IGNORE INTO game_alerts (user_id, event_id, sent_at) VALUES (?, ?, ?)",
                       (person["id"], event["id"], to_db(now_local())))
            to_email.append((person["email"], person["full_name"].split()[0], kind))
    db.commit()
    if to_email:
        details = {"host": host, "title": title, "when": when, "via": via, "location": place_name(event),
                   "sport": SPORTS[event["sport"]], "emoji": "",
                   "url": public_url("events.detail", event_id=event["id"])}
        app = current_app._get_current_object()
        if app.testing:
            _send(app, to_email, details)
        else:  # a host with 200 friends shouldn't wait for 200 emails
            threading.Thread(target=_send, args=(app, to_email, details), name="game-alerts", daemon=True).start()
    return len(people)


def _send(app, recipients, d):
    with app.test_request_context():
        subject = f"{d['host']} posted a game: {d['title']}"
        for email, first, kind in recipients:
            why = (f"you play {d['sport']}" if kind == "sport_games" else
                   "you're friends with the host or follow or belong to the club")
            try:
                body, html = compose(
                    subject, f"{d['emoji']} {d['host']} posted a game",
                    [f"Hey {first}, {d['host']} just posted {d['title']}{d['via']}. Want in?",
                     f"When: {d['when']}", f"Where: {d['location']}"],
                    button=("See the game and join", d["url"]),
                    reason=f"You're getting this because {why}. "
                           "Turn these emails off in Settings.",
                    preheader=f"{d['sport']} · {d['when']}", unsubscribe=unsubscribe_url(email, kind))
                send_email(email, subject, body, html=html, unsubscribe=unsubscribe_url(email, kind))
            except Exception:  # one bad address shouldn't stop the others
                log.exception("Couldn't email %s about a new game", email)
