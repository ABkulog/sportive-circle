"""Feed, event create/edit/cancel, RSVPs, 'Need players' quick posts, and My events."""
import logging
import re
import secrets
from datetime import datetime, time, timedelta, timezone
from urllib.parse import quote, urlparse

from flask import Blueprint, Response, abort, flash, g, jsonify, redirect, render_template, request, url_for
from werkzeug.datastructures import MultiDict

from .auth import login_required, safe_next
from .badges import sync_badges
from .clubs import featured_clubs
from .constants import (DEFAULT_MAX_HOURS, DEFAULT_PLAYERS, LOCATION_COORDS, OFF_CAMPUS, OPEN_TO_GENDERS, OPEN_TO_LABELS, OPEN_TO_PHRASE,
                        STATED_GENDERS, LOCATIONS, QUICK_DURATIONS, QUICK_START_OPTIONS,
                        SKILL_LEVELS, CLUB_LEVELS, SPORT_EMOJI, SPORT_LOCATIONS, SPORT_MAX_HOURS, MAX_PLAYERS, SPORT_TEAM_SIZES, SPORTS, sport_mark,
                        MAX_RIDE_SEATS, MOUNTAIN_SEARCH, MOUNTAINS, PLACE_TIPS, RIDES, SKI_SEASON_MONTHS, SKI_SPORT,
                        TRIP_HOURS, TRIP_SPORTS, TRIP_START)
from .db import get_db, user_sports
from .invites import (HELD, MAX_PARTY, count_wrong_password, held_spots, hold_minutes_left, hold_spots,
                      holds_for_others, invited_too_often, my_invite, now_param, pending_invites, requested_invites, team_counts, too_many_password_tries)
from .friendgames import announce_new_game, update_announcements
from .placehours import closed_message
from .links import public_url
from .sms import text_user
from .reminders import default_reminder, remind_choices
from .notifications import mark_seen, notify
from .mail import compose, send_email
from .social import friends_of, is_blocked_between
from .spirit import TOP_DAWGS_SHOW_FROM, top_dawgs
from .textutil import is_number, multi_line, one_line, same_secret
from .timeutil import (add_real, exists_in_seattle, fmt_clock, fmt_when, from_db, now_local, parse_form, real_gap,
                       to_db, to_form)

bp = Blueprint("events", __name__)
log = logging.getLogger(__name__)

MIN_PASSWORD, MAX_PASSWORD = 4, 30     # private games
MAX_DAYS_AHEAD = 365
CHANGE_ALERTS_PER_DAY = 6  # "Changed" emails/texts per player per game per day (the bell keeps the latest)
OPEN_SPOT_CHOICES = ("1", "2", "3", "4", "5", "10")  # the "Open spots" filter on Home
QUICK_WINDOW = timedelta(hours=3)      # quick posts starting this soon go to the top of the feed
FEED_PAGE_SIZE = 50                    # games per "Show more games" step on the feed
MAX_FEED_PAGES = 20
LATE_JOIN_WINDOW = timedelta(minutes=15)  # a started "Need players" game stays up top this long
UP_NEXT_WINDOW = timedelta(hours=2)    # your own events starting this soon get a banner on the feed


# ---------------------------------------------------------------- queries

# A club event is on hold while its club isn't approved (an admin took it off the list, or it's back in review):
# hidden from every list and calendar, no joining, no reminders. Nothing is deleted: it comes back with the club.
ON_HOLD_SQL = "(e.club_id IS NOT NULL AND COALESCE(cl.status, 'approved') != 'approved')"


def query_events(where, params=None, order="e.starts_at", limit=100, on_hold=False):
    """Events + host name + how many are going + whether *I* am going.

    `where` is a list of SQL conditions written in this file (never user input);
    user values always go through `params`. On-hold club events are left out unless on_hold=True.
    """
    if not on_hold:
        where = [*where, f"NOT {ON_HOLD_SQL}"]
    me = g.user["id"] if g.get("user") is not None else 0  # 0 = a visitor (e.g. opening an invite link)
    params = {"me": me, "hold_now": now_param(), **(params or {})}
    sql = f"""
        SELECT e.*, u.full_name AS host_name, u.avatar_updated AS host_avatar, cl.name AS club_name,
               u.verified AS host_verified, {ON_HOLD_SQL} AS on_hold,
               (SELECT COUNT(*) FROM rsvps r WHERE r.event_id = e.id) AS going_count,
               EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me) AS i_am_going,
               {HELD} AS held_count,
               (SELECT COALESCE(SUM(r.ride_seats), 0) FROM rsvps r WHERE r.event_id = e.id AND r.ride = 'driving') AS car_seats,
               (SELECT COUNT(*) FROM rsvps r WHERE r.event_id = e.id AND r.ride = 'need') AS need_ride,
               EXISTS (SELECT 1 FROM invites i WHERE i.event_id = e.id AND i.guest_id = :me
                       AND i.status = 'pending') AS i_am_invited,
               EXISTS (SELECT 1 FROM club_members cm WHERE cm.club_id = e.club_id AND cm.user_id = :me
                       AND cm.role IN ('member', 'officer')) AS i_am_member
        FROM events e JOIN users u ON u.id = e.host_id LEFT JOIN clubs cl ON cl.id = e.club_id
        WHERE {" AND ".join(where)}
        ORDER BY {order}
        LIMIT {int(limit)}"""
    return get_db().execute(sql, params).fetchall()


def get_event(event_id, host_only=False):
    rows = query_events(["e.id = :id"], {"id": event_id}, limit=1, on_hold=True)  # the page says it's on hold
    if not rows:
        abort(404)
    event = rows[0]
    if host_only and not can_manage(event):
        abort(403)
    return event


def can_manage(event):
    """Who can edit, cancel and take people off a game: its host. A club event belongs to the club: any of its
    current officers, and not a host who has stopped being one (left, removed, or stepped down)."""
    if not event["club_id"]:
        return event["host_id"] == g.user["id"]
    return get_db().execute("SELECT 1 FROM club_members WHERE club_id = ? AND user_id = ? AND role = 'officer'",
                            (event["club_id"], g.user["id"])).fetchone() is not None


# SQL for "is this game full?": spots held for invited friends count as taken (for their 30 minutes).
SPOTS_LEFT_SQL = (f"(e.max_players - e.extra_players - {HELD}"
                  " - (SELECT COUNT(*) FROM rsvps r WHERE r.event_id = e.id))")
IS_FULL_SQL = f"(e.max_players IS NOT NULL AND {SPOTS_LEFT_SQL} <= 0)"
# ...and "is it mine?": I host it, I'm going, or a spot is held for me. Needs :me and :hold_now.
IS_MINE_SQL = ("(e.host_id = :me OR EXISTS (SELECT 1 FROM rsvps m WHERE m.event_id = e.id AND m.user_id = :me)"
               " OR EXISTS (SELECT 1 FROM invites mi WHERE mi.event_id = e.id AND mi.guest_id = :me"
               " AND mi.status = 'pending'))")
# Full games are hidden everywhere (nobody can join them), except your own and the Home "Full" tab.
SHOWN_UNLESS_FULL = f"(NOT {IS_FULL_SQL} OR {IS_MINE_SQL})"
def can_see_inside(event):
    """The note (often the exact spot), the player list and the calendar file of a private or members-only
    game are for its host, players, invited friends and (members-only) club members."""
    if event["host_id"] == g.user["id"] or event["i_am_going"] or event["i_am_invited"]:
        return True
    return not event["is_private"] and (not event["members_only"] or event["i_am_member"])


def can_see_place(event):
    """Where a private or members-only game is, for lists and its page: only the people inside (and a club's
    officers, who run its events). Everyone else sees "Place shown once you're in"."""
    if not (event["is_private"] or event["members_only"]):
        return True
    return g.get("user") is not None and (can_see_inside(event) or bool(event["club_id"] and can_manage(event)))


# SQL twin of can_see_inside, for lists of games (e.g. what someone is hosting, on their profile).
INSIDE_VISIBLE = """(e.host_id = :me
    OR EXISTS (SELECT 1 FROM rsvps v WHERE v.event_id = e.id AND v.user_id = :me)
    OR EXISTS (SELECT 1 FROM invites vi WHERE vi.event_id = e.id AND vi.guest_id = :me AND vi.status = 'pending')
    OR (e.is_private = 0 AND (e.members_only = 0 OR EXISTS (SELECT 1 FROM club_members vm WHERE vm.club_id = e.club_id
                                                              AND vm.user_id = :me AND vm.role IN ('member', 'officer')))))"""


def spots_left(event):
    """Open spots anyone can take (held spots for invited friends don't count). None = unlimited."""
    if event["max_players"] is None:
        return None
    return max(event["max_players"] - event["going_count"] - event["extra_players"] - event["held_count"], 0)


FACES = 3  # profile photos shown on a game's card


def going_faces(event):
    """Who's going, for the faces on a game's card: up to 3 (people with a photo first), and a line like
    "Maya, Sam +2 going". Private and members-only games show nobody to outsiders, like their player list."""
    if (event["is_private"] or event["members_only"]) and (g.get("user") is None or not can_see_inside(event)):
        return [], ""
    me = g.user["id"] if g.get("user") is not None else 0
    rows = get_db().execute(
        """SELECT u.id, u.full_name, u.avatar_updated FROM rsvps r JOIN users u ON u.id = r.user_id
           WHERE r.event_id = ? AND u.suspended = 0
             AND u.id NOT IN (SELECT blocked_id FROM blocks WHERE blocker_id = ?)
             AND u.id NOT IN (SELECT blocker_id FROM blocks WHERE blocked_id = ?)
           ORDER BY u.avatar_updated IS NULL, r.created_at LIMIT ?""", (event["id"], me, me, FACES)).fetchall()
    if not rows:
        return [], ""
    total = event["going_count"] + event["extra_players"]
    ordered = sorted(rows, key=lambda row: row["id"] != me)  # "You" first
    names = [("You" if row["id"] == me else row["full_name"].split()[0]) for row in ordered[:2]]
    more = total - len(names)
    return rows, ", ".join(names) + (f" +{more}" if more > 0 else "") + " going"


def ride_note(event):
    """A ski trip's cars in a few words, for its card and page: "2 car seats open", "1 needs a ride", or "" when
    there's nothing to say. Private and members-only trips only tell the people inside."""
    if event["sport"] not in TRIP_SPORTS or event["cancelled"] or game_over(event):
        return ""
    if (event["is_private"] or event["members_only"]) and (g.get("user") is None or not can_see_inside(event)):
        return ""
    free = event["car_seats"] - event["need_ride"]
    if free > 0:
        return f"{free} car seat{'s' if free != 1 else ''} open"
    if free < 0:
        return f"{-free} need{'s' if free == -1 else ''} a ride"
    return ""


def read_ride(form, sport):
    """How someone is getting to a trip: (ride, seats for others). ("", 0) if they didn't say or it isn't a trip."""
    ride = form.get("ride", "")
    if sport not in TRIP_SPORTS or ride not in RIDES:
        return "", 0
    seats = _int(form.get("ride_seats")) or 0
    return ride, min(max(seats, 0), MAX_RIDE_SEATS) if ride == "driving" else 0


def game_over(event):
    """The game has ended (a post's game card says Ended, not I'm in)."""
    return from_db(event["ends_at"]) < now_local()


def can_quick_join(event):
    """For the Join button on feed cards: private and team games need their page (password, teams); a game that
    already happened can't be joined."""
    return (not event["cancelled"] and not game_over(event) and not event["i_am_going"] and not event["team_size"] and not not_for_me(event)
            and (not event["members_only"] or event["i_am_member"])
            and (event["i_am_invited"] or (not event["is_private"] and spots_left(event) != 0)))


def filled_in_title(event):
    """Its name is the one we filled in from its place, not the host's own words. (Trips posted before Dec 27, 2026
    were called "Ski trip to ...".)"""
    name = default_title(event["sport"], place_name(event))
    return event["title"] in (name, name.replace("Ski & snowboard trip", "Ski trip", 1))


def event_title(event):
    """Need-players posts show a live count ("Need 2 more for Soccer") instead of the saved title."""
    sport = SPORTS[event["sport"]]
    if not event["is_quick"]:
        trip = event["sport"] in TRIP_SPORTS
        if filled_in_title(event) and (event["is_private"] or (trip and not can_see_place(event))):
            # "Tennis at the IMA" was filled in for the host, and a private game's place isn't for everyone
            return "Ski & snowboard trip" if trip else f"Private {sport} game"
        return event["title"]
    if event["cancelled"] or from_db(event["ends_at"]) < now_local():
        return f"{sport} pickup game"
    if event["is_private"]:
        return f"Private {sport.lower()} game"
    if event["team_size"]:
        return f"{sport} {event['team_size']}v{event['team_size']}: challenge us"
    left = spots_left(event)
    if left is None:
        return f"{sport} pickup game"
    return f"{sport}: full" if left == 0 else f"Need {left} more for {sport}"


def place_map(location):
    """Map pin + walking-directions links for a place, or None (Off campus, Online)."""
    if location not in LOCATION_COORDS:
        return None
    coords = LOCATION_COORDS[location]
    drive = location in MOUNTAINS
    if coords:
        destination = f"{coords[0]},{coords[1]}"
    elif drive:
        destination = quote(MOUNTAIN_SEARCH[location])
    else:  # no single pin: let the maps app search for it by name
        destination = quote(f"{location}, University of Washington, Seattle")
    return {
        "name": location,
        "lat": coords[0] if coords else None,
        "lng": coords[1] if coords else None,
        # Both links start from wherever the person is right now.
        "google": f"https://www.google.com/maps/dir/?api=1&destination={destination}&travelmode={'driving' if drive else 'walking'}",
        "apple": f"https://maps.apple.com/?daddr={destination}&dirflg={'d' if drive else 'w'}",
    }


# ------------------------------------------------------------ off campus: exactly where

MAPS_HOSTS = ("maps.apple.com", "google.com", "www.google.com", "maps.google.com", "goo.gl", "maps.app.goo.gl")
# Coordinates in the links Google Maps and Apple Maps share: ".../@47.66,-122.31,17z", "...!3d47.66!4d-122.31",
# "?q=47.66,-122.31" / "ll=" / "daddr=" ..., or typed as "47.66, -122.31"
COORDS_IN_TEXT = [re.compile(p) for p in (
    r"@(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)",
    r"!3d(-?\d{1,2}\.\d+)!4d(-?\d{1,3}\.\d+)",
    r"[?&](?:q|ll|sll|daddr|destination|query|center|coordinate)=(-?\d{1,2}\.\d+)(?:,|%2C)\s*(-?\d{1,3}\.\d+)",
    r"^\s*(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)\s*$")]


def read_spot(form):
    """An off-campus game's exact spot: (lat, lng, address-or-maps-link, error). A dropped pin ("47.66,-122.31")
    wins; otherwise coordinates are read from a pasted Google / Apple Maps link, or the text is kept as an address.
    Short share links (maps.app.goo.gl/...) have no coordinates in them: they're kept and opened as they are."""
    pin = (form.get("pin") or "").strip()
    text = one_line(form.get("place_address"))[:300]
    lat = lng = None
    if pin:
        found = re.fullmatch(r"(-?\d{1,2}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)", pin)
        if not found:
            return None, None, "", "That pin didn't work. Drop it again."
        lat, lng = float(found.group(1)), float(found.group(2))
    elif text:
        for pattern in COORDS_IN_TEXT:
            found = pattern.search(text)
            if found:
                lat, lng = float(found.group(1)), float(found.group(2))
                break
    if lat is not None and not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None, None, "", "That spot isn't on the map. Drop the pin again."
    if text.lower().startswith(("http://", "https://")):
        host = (urlparse(text).hostname or "").lower()
        if host not in MAPS_HOSTS:
            return None, None, "", "Paste a Google Maps or Apple Maps link, or type the address."
    return (round(lat, 6) if lat is not None else None, round(lng, 6) if lng is not None else None, text, None)


STREET_ADDRESS = re.compile(r"^\d+\w*\s.*\b(st|street|ave|avenue|rd|road|dr|drive|way|ln|lane|blvd|ct|court|pl|place|"
                            r"hwy|highway|ne|nw|se|sw)\b", re.IGNORECASE)
MAX_PLACE_NAME = 50


def place_name(event):
    """Where a game is, in words. For a trip somewhere we don't list, that's the name the host typed ("Leavenworth
    Ski Hill, Leavenworth, WA" -> "Leavenworth Ski Hill"), so people can tell where it goes without opening it.
    A pin, a maps link or a street address has no name to show: those stay "Off campus (see note)"."""
    if event["sport"] not in TRIP_SPORTS or event["location"] != OFF_CAMPUS:
        return event["location"]
    name = (event["place_address"] or "").split(",")[0].strip()
    if (not re.search(r"[^\W\d_]", name) or "/" in name or len(name) > MAX_PLACE_NAME
            or STREET_ADDRESS.search(name)):
        return event["location"]
    return name[0].upper() + name[1:]


def event_place(event):
    """Where a game is, for its page and the map: a campus place's pin, or an off-campus game's own pin, link or
    address, with Google Maps and Apple Maps directions. None when there's nothing to point at."""
    if event["location"] != OFF_CAMPUS:
        return place_map(event["location"])
    lat, lng = event["place_lat"], event["place_lng"]
    text = event["place_address"] or ""
    is_link = text.lower().startswith(("http://", "https://"))
    name = text if text and not is_link else "Off campus"
    if lat is not None:
        destination = f"{lat},{lng}"
        # No travel mode: off campus can be a park nearby or a mountain, so the maps app picks (not a 50-mile walk).
        return {"name": name, "lat": lat, "lng": lng,
                "google": f"https://www.google.com/maps/dir/?api=1&destination={destination}",
                "apple": f"https://maps.apple.com/?daddr={destination}"}
    if is_link:  # a short share link: open it in whichever app made it
        return {"name": name, "lat": None, "lng": None, "google": text, "apple": text, "link_only": True}
    if text:
        return {"name": text, "lat": None, "lng": None,
                "google": f"https://www.google.com/maps/dir/?api=1&destination={quote(text)}",
                "apple": f"https://maps.apple.com/?daddr={quote(text)}"}
    return None


LIVE_SOON = timedelta(hours=1)       # Play's live map: games starting later today (or within an hour, after 11 PM)...
LIVE_AFTER = timedelta(minutes=10)   # ...going on now, or ended in the last 10 minutes


def live_window_end(now):
    """The map shows games starting before this: the rest of today (or the next hour, late at night)."""
    return max(datetime.combine(now.date() + timedelta(days=1), time(), tzinfo=now.tzinfo), now + LIVE_SOON)


def live_games(now):
    """What's happening today, for Play's live map (like Snap Map): starting later today, going on, or
    ended in the last 10 minutes. Same rules as the list: no blocked hosts, only games open to you, members-only
    for members, private ones only for their players and invited friends."""
    return query_events(
        ["e.cancelled = 0", "e.starts_at <= :soon", "e.ends_at >= :ended", NOT_BLOCKED, games_open_to_me(),
         MEMBERS_ONLY_FOR_MEMBERS,
         "(e.is_private = 0 OR EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me)"
         " OR EXISTS (SELECT 1 FROM invites i WHERE i.event_id = e.id AND i.guest_id = :me AND i.status = 'pending'))"],
        {"soon": to_db(live_window_end(now)), "ended": to_db(now - LIVE_AFTER)}, limit=60)


def live_status(event, now):
    """("live" | "soon" | "ended", "Live" / "in 20 min" / "Ended")."""
    starts, ends = from_db(event["starts_at"]), from_db(event["ends_at"])
    if ends <= now:
        return "ended", "Ended"
    if starts <= now:
        return "live", "Live"
    minutes = max(1, round((starts - now).total_seconds() / 60))
    if minutes <= 60:
        return "soon", f"in {minutes} min"
    return "soon", starts.strftime("%I:%M %p").lstrip("0")  # later today: its start time


def game_pins(games, now=None):
    """Play's live map: one bubble per place (a sport emoji, and how many games), with that place's games on it.
    Places with no single spot are left out; an off-campus game with a dropped pin gets its own bubble."""
    now = now or now_local()
    pins = {}
    for e in games:
        coords = LOCATION_COORDS.get(e["location"])
        key, name = e["location"], e["location"]
        if e["location"] == OFF_CAMPUS and e["place_lat"] is not None and not e["members_only"]:
            coords = (e["place_lat"], e["place_lng"])  # an off-campus game's own pin
            key = name = e["place_address"] if e["place_address"] and "://" not in e["place_address"] else "Off campus"
            key = f"{key}@{coords}"
        if not coords:
            continue
        state, label = live_status(e, now)
        pin = pins.setdefault(key, {"name": name, "lat": coords[0], "lng": coords[1], "games": [],
                                    "emoji": sport_mark(e["sport"]), "state": state, "label": label})
        if ["ended", "soon", "live"].index(state) > ["ended", "soon", "live"].index(pin["state"]):
            pin.update(state=state, label=label, emoji=sport_mark(e["sport"]))  # the liveliest game shows
        if len(pin["games"]) < 6:
            pin["games"].append({"title": event_title(e), "when": label,
                                 "url": url_for("events.detail", event_id=e["id"])})
    return list(pins.values())


SHOW_GAMES_PLAYED_FROM = 3  # "14 games played this week" on the landing page, once it isn't a sad number


def games_played_this_week():
    """Proof people play, for visitors: open games that started in the last 7 days (private ones aren't counted)."""
    now = now_local()
    count = get_db().execute("SELECT COUNT(*) FROM events WHERE cancelled = 0 AND is_private = 0 AND starts_at >= ?"
                             " AND starts_at <= ?", (to_db(now - timedelta(days=7)), to_db(now))).fetchone()[0]
    return count if count >= SHOW_GAMES_PLAYED_FROM else 0


SPOT_WEEK_GAMES = 8  # upcoming games listed on a spot's panel
MULTI_SPORT = 2      # a place for 2+ sports (by their emoji: gym and weightlifting are one 🏋️) gets the red dot


def short_place(location):
    """A map label: 'IMA', 'WAC', 'Rec Field 1', 'Denny Field'."""
    name, _, extra = location.partition(" (")
    extra = extra.rstrip(")")
    if extra.isupper() and len(extra) <= 5:
        return extra
    return name.replace("Recreation Field", "Rec Field").replace("The ", "", 1)


def spot_sport(places, games, my_sports):
    """(sport, place) for "Create an event here": one of your sports that's played at this spot, else the sport of
    a game there, else the first sport the place is for. Rooms count (the IMA pin covers its pool, mats...)."""
    fits = lambda sport: next((p for p in places if p in SPORT_LOCATIONS.get(sport, ())), None)  # noqa: E731
    for sport in [*my_sports, *(game["sport"] for game in games)]:
        if sport != "other" and fits(sport):
            return sport, fits(sport)
    for sport, spots in SPORT_LOCATIONS.items():
        if sport != "other" and places[0] in spots:
            return sport, places[0]
    return "", places[0]


def spot_pins(now=None, only=None):
    """Play's map, under the game bubbles: every place games are played (the IMA, courts, fields, the track), so the
    map is never empty. Tap one and a panel opens: its hours today (closed is said plainly), the games there this
    week, what UW Rec has booked there for the rest of today (IM games, rentals; a club practice only shows as booked) and "Create an event
    here" with the place and a sport filled in. Rooms inside one building share its pin (the IMA's pool, mats...)."""
    from .placecheck import public_label, time_range  # placecheck imports this module
    from .placehours import _clock, hours_on
    now = now or now_local()
    groups = {}
    for place, coords in LOCATION_COORDS.items():
        if coords:
            groups.setdefault(coords, []).append(place)
    end_of_day = datetime.combine(now.date() + timedelta(days=1), time(0, 0), tzinfo=now.tzinfo)
    # This week's games anyone may see, at any of these places (one query, grouped below)
    week = query_events(
        ["e.cancelled = 0", "e.ends_at >= :now", "e.starts_at < :week", NOT_BLOCKED, games_open_to_me(),
         MEMBERS_ONLY_FOR_MEMBERS, SHOWN_UNLESS_FULL,
         "(e.is_private = 0 OR EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me)"
         " OR EXISTS (SELECT 1 FROM invites i WHERE i.event_id = e.id AND i.guest_id = :me AND i.status = 'pending'))"],
        {"now": to_db(now), "week": to_db(now + timedelta(days=7))}, limit=300)
    my_sports = user_sports(g.user["id"]) if g.get("user") is not None else []
    spots = []
    for (lat, lng), places in groups.items():
        main = places[0]
        if only is not None and main != only:
            continue
        hours = hours_on(main, now.date())
        text = ("Closed today" if hours is None else None if hours == "any"
                else f"Open until {_clock(hours[1])} today" if hours[0] == "00:00"
                else f"Open {_clock(hours[0])} – {_clock(hours[1])} today")
        marks = ",".join("?" * len(places))
        rows = get_db().execute(
            f"""SELECT * FROM rec_reservations WHERE location IN ({marks}) AND ends_at > ? AND starts_at < ?
                ORDER BY starts_at LIMIT 6""", (*places, to_db(now), to_db(end_of_day))).fetchall()
        bookings = [{"label": (public_label(r["label"]) if r["location"] == main
                               else f"{r['location'].split(' (')[0]}: {public_label(r['label'])}"),
                     "when": time_range(r["starts_at"], r["ends_at"])} for r in rows]
        here = [e for e in week if e["location"] in places and e["location"] != OFF_CAMPUS]
        games = [{"title": event_title(e), "sport": e["sport"],
                  "when": fmt_when(e["starts_at"]), "url": url_for("events.detail", event_id=e["id"]),
                  "going": e["going_count"] + e["extra_players"], "max": e["max_players"]}
                 for e in here[:SPOT_WEEK_GAMES]]
        sport, place = spot_sport(places, games, my_sports)
        # A place for more than one sport (the IMA, the fields, Red Square, the North courts' tennis and pickleball)
        # isn't one sport's: its pin is a red dot. One sport (the golf range, the South courts): that sport's emoji
        played = {key for key, spots in SPORT_LOCATIONS.items() if key != "other" and any(p in spots for p in places)}
        # The page carries only how many games (the panel loads their titles when the pin is tapped, from
        # place_panel), so Play's filtered list is the only list of games on the page.
        spots.append({"name": main, "short": short_place(main), "lat": lat, "lng": lng, "hours": text,
                      "closed": hours is None, "bookings": bookings, "game_count": len(here),
                      **({"games": games} if only is not None else {}),
                      "multi": len({SPORT_EMOJI.get(key) for key in played}) >= MULTI_SPORT, "sports": len(played),
                      "emoji": sport_mark(sport),
                      "new_url": url_for("events.create", location=place, sport=sport or None)})
    return spots


@bp.route("/events/place-panel")
@login_required
def place_panel():
    """A map place's panel, when its pin is tapped: the place (hours, UW Rec bookings) and its games this week."""
    spots = spot_pins(only=request.args.get("place", ""))
    if not spots:
        abort(404)
    return jsonify(spots[0])


MAX_GAMES_PER_HOUR = 60  # games one person can post in an hour (five 12-week practices fit): stops bell spam


def posting_too_fast(adding):
    """An error if posting `adding` more games would go over MAX_GAMES_PER_HOUR, else None. Each game tells the
    host's friends and club, so a script posting hundreds would fill everyone's bell."""
    recent = get_db().execute("SELECT COUNT(*) FROM events WHERE host_id = ? AND created_at >= datetime('now', '-1 hour')",
                              (g.user["id"],)).fetchone()[0]  # (events.created_at is UTC, from SQLite)
    if recent + adding > MAX_GAMES_PER_HOUR:
        left = max(0, MAX_GAMES_PER_HOUR - recent)
        return (f"You can post up to {MAX_GAMES_PER_HOUR} games an hour, and you've posted {recent}. "
                + (f"Try {left} or fewer weeks, or try again in a bit." if left else "Try again in a bit."))
    return None


def round_up_5(dt):
    return dt + timedelta(minutes=-dt.minute % 5)


def insert_event(data, reserve=(), ride=("", 0)):
    """Save a new game with its host going (`ride`: how the host gets to a trip), and reserve spots for the friends in `reserve` (the caller has
    checked they're friends and that they fit). One commit, so nobody can take those spots in between."""
    db = get_db()
    cur = db.execute(
        """INSERT INTO events (host_id, title, sport, location, starts_at, ends_at, skill_level,
                               max_players, extra_players, note, is_quick, club_id, is_private, password, team_size,
                               open_to, members_only, try_it, place_lat, place_lng, place_address, series_id)
           VALUES (:host_id, :title, :sport, :location, :starts_at, :ends_at, :skill_level,
                   :max_players, :extra_players, :note, :is_quick, :club_id, :is_private, :password, :team_size,
                   :open_to, :members_only, :try_it, :place_lat, :place_lng, :place_address, :series_id)""",
        {"host_id": g.user["id"], "extra_players": 0, "is_quick": 0, "club_id": None, "is_private": 0,
         "password": "", "team_size": None, "open_to": "everyone", "members_only": 0, "try_it": 0,
         "place_lat": None, "place_lng": None, "place_address": "", "series_id": None, **data},
    )
    # The host is automatically going to their own event (on team 1 in a team vs team game).
    db.execute("INSERT INTO rsvps (event_id, user_id, created_at, team, remind_minutes, ride, ride_seats)"
               " VALUES (?, ?, ?, ?, ?, ?, ?)",
               (cur.lastrowid, g.user["id"], to_db(now_local()), 1 if data.get("team_size") else None,
                default_reminder(data["sport"]), *ride))
    if reserve:
        event = get_event(cur.lastrowid)
        hold_spots(event["id"], g.user["id"], reserve, 1 if data.get("team_size") else None,
                   f"{g.user['full_name'].split()[0]} wants you in {event_title(event)} "
                   f"({fmt_when(event['starts_at'])}). You down?", url_for("events.detail", event_id=event["id"]))
    db.commit()
    return cur.lastrowid


def read_game_options(form, sport, event=None):
    """Private game (password) and format (regular or team vs team), from the New event and Need players forms.
    Returns (is_private, password, team_size, error). The format can't change after the game is made."""
    is_private = 1 if form.get("is_private") == "1" else 0   # club events can also say "members"
    password = one_line(form.get("password")) if is_private else ""
    if is_private and not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        return 0, "", None, f"Pick a password for your private game ({MIN_PASSWORD} to {MAX_PASSWORD} characters)."
    team_size = event["team_size"] if event is not None else None
    team_raw = form.get("team_size", "").strip()
    sizes = SPORT_TEAM_SIZES.get(sport, [])
    if event is None and team_raw:
        if not sizes:
            return 0, "", None, f"{SPORTS[sport]} isn't played team vs team. Pick Regular game."
        if not is_number(team_raw) or int(team_raw) not in sizes:
            return 0, "", None, f"{SPORTS[sport]} teams can be {', '.join(f'{n}v{n}' for n in sizes)}."
        team_size = int(team_raw)
    if event is not None and team_size and team_size not in sizes:
        return 0, "", None, f"A {team_size}v{team_size} game can't be changed to {SPORTS[sport]}."
    if is_private and team_size:
        return 0, "", None, "Team vs team is for games anyone can join. Pick Anyone, or a regular game."
    return is_private, password, team_size, None


PASSWORD_WORDS = ("husky", "dawgs", "purple", "gold", "rally", "court", "field", "pitch", "spike", "smash",
                  "dunk", "goal", "serve", "sprint", "relay", "lake", "rain", "cedar", "salmon", "orca",
                  "summit", "ferry", "harbor", "maple", "comet", "rocket", "tiger", "falcon", "ember", "river",
                  "canyon", "glacier", "thunder", "breeze", "nova", "pixel", "mango", "cobalt", "jade", "quartz")


# Which form field an error message is about, so the step-by-step form opens on it and marks it (wizard.js).
ERROR_FIELDS = [("closed", "location"), ("closes at", "location"), ("inside those hours", "location"),
                ("name is too long", "title"), ("can be at most", "ends_at"), ("can't be played at", "location"), ("Off campus", "note"),
                ("location", "location"), ("sport", "sport"), ("skill level", "skill_level"),
                ("start time", "starts_at"), ("end time", "ends_at"), ("end after it starts", "ends_at"),
                ("Event date", "starts_at"), ("when you're playing", "starts_in"), ("Note", "note"),
                ("password", "password"), ("Team vs team", "is_private"), ("team", "team_size"),
                ("open to", "open_to"), ("repeat", "repeat"), ("friends", "reserve"), ("participants", "players"),
                ("players", "players"), ("spots", "players")]


def form_error(message):
    """flash() the problem and remember which field it's about (the form template reads g.error_field)."""
    flash(message, "error")
    g.error_field = next((field for words, field in ERROR_FIELDS if words.lower() in message.lower()), "")


def suggested_password():
    """A private game's password, filled in for the host (they can change it): easy to say out loud, and too many
    options to guess (40 × 40 × 900, with 10 tries an hour)."""
    first, second = (secrets.choice(PASSWORD_WORDS) for _ in range(2))
    return f"{first}-{second}-{secrets.randbelow(900) + 100}"


def created_message(is_private, reserve, public_text):
    if is_private:
        return "Your private game is up! Send the invite link to your friends." if not reserve else \
            "Your private game is up! Your friends got an invite. Send the link to anyone else."
    return public_text + (" Your friends' spots are held for 30 minutes." if reserve else "")


def read_reservations(form, room):
    """Friends the host picked to reserve spots for. Returns (friend ids, error). `room` = spots they can use."""
    chosen = list(dict.fromkeys(int(value) for value in form.getlist("reserve") if is_number(value)))
    friends = {friend["id"] for friend in friends_of(g.user["id"])}
    if any(friend_id not in friends for friend_id in chosen):
        return [], "You can only reserve spots for your friends."
    if len(chosen) > MAX_PARTY:
        return [], f"You can reserve up to {MAX_PARTY} spots at once."
    if len(chosen) > room:
        return [], f"There's only room to reserve {room} spot{'s' if room != 1 else ''} for friends."
    if invited_too_often(g.user["id"], chosen):
        return [], "You've reserved spots for one of these friends in a lot of games today. Try again tomorrow."
    return chosen, None


# -------------------------------------------------------------------- feed

# A club's members-only events only show up for its members (and on the club's own page).
MEMBERS_ONLY_FOR_MEMBERS = """(e.members_only = 0 OR EXISTS (SELECT 1 FROM club_members cm WHERE cm.club_id = e.club_id
                                                              AND cm.user_id = :me AND cm.role IN ('member', 'officer')))"""

# Games from someone I blocked (or who blocked me) never show up in my feed.
NOT_BLOCKED = """NOT EXISTS (SELECT 1 FROM blocks b WHERE (b.blocker_id = :me AND b.blocked_id = e.host_id)
                                              OR (b.blocker_id = e.host_id AND b.blocked_id = :me))"""

def celebrate_progress(user_id):
    """Unlock new badges (with confetti)."""
    new = sync_badges(user_id)
    if len(new) == 1:
        flash(f"New badge: {new[0].emoji} {new[0].name}", "celebrate")
    elif new:
        flash(f"{len(new)} new badges: {' '.join(badge.emoji for badge in new)}", "celebrate")


@bp.route("/")
def feed():
    if g.user is None:
        return render_template("landing.html", clubs=featured_clubs(), games_this_week=games_played_this_week(),
                               ski_season=now_local().month in SKI_SEASON_MONTHS)

    my_sports = user_sports(g.user["id"])
    filters = {key: request.args.get(key, "") for key in ("scope", "sport", "location", "skill", "when", "open")}
    picked_scope = filters["scope"] in ("interests", "all", "full")
    if not picked_scope:
        filters["scope"] = "interests" if my_sports else "all"
    # Values from an old or hand-edited link that aren't real choices are ignored, not counted as filters.
    for key, choices in (("sport", SPORTS), ("location", LOCATIONS), ("skill", SKILL_LEVELS),
                         ("when", ("today", "week", "month")), ("open", OPEN_SPOT_CHOICES)):
        if filters[key] not in choices:
            filters[key] = ""

    now = now_local()
    where = ["e.cancelled = 0", "e.ends_at >= :now", NOT_BLOCKED, games_open_to_me(), MEMBERS_ONLY_FOR_MEMBERS]
    params = {"now": to_db(now)}

    nothing_in_mine = False  # opened Play and my sports have no games: every game shows instead of an empty page
    if filters["sport"] in SPORTS:
        where.append("e.sport = :sport")
        params["sport"] = filters["sport"]
    elif filters["scope"] == "interests" and my_sports:
        names = [f":s{i}" for i in range(len(my_sports))]
        mine = f"e.sport IN ({', '.join(names)})"
        mine_params = {f"s{i}": sport for i, sport in enumerate(my_sports)}
        if not picked_scope and not query_events([*where, SHOWN_UNLESS_FULL, mine], {**params, **mine_params}, limit=1):
            nothing_in_mine = True
            filters["scope"] = "all"
        else:
            where.append(mine)
            params.update(mine_params)
    # Full games (reserved spots count) are hidden except in the "Full" tab. Your own games always show.
    where.append(f"({IS_FULL_SQL} AND NOT {IS_MINE_SQL})" if filters["scope"] == "full" else SHOWN_UNLESS_FULL)
    if filters["location"] in LOCATIONS:
        where.append("e.location = :location")
        where.append(f"(e.is_private = 0 OR {IS_MINE_SQL})")  # the filter mustn't give away a private game's place
        params["location"] = filters["location"]
    if filters["skill"] in SKILL_LEVELS:
        # "All levels" games welcome every level, so they match any level someone picks.
        # Club events can be for several levels ("Casual, Intermediate"): any of them matches.
        where.append("(e.skill_level IN (:skill, 'All levels') OR ', ' || e.skill_level || ', ' LIKE '%, ' || :skill || ', %')")
        params["skill"] = filters["skill"]
    if filters["open"] in OPEN_SPOT_CHOICES:
        # "We're a group of 5": games with at least that many spots anyone can take right now
        # (not private games, which need a password, or team games, which are joined as a team).
        where.append(f"e.is_private = 0 AND e.team_size IS NULL AND (e.max_players IS NULL OR {SPOTS_LEFT_SQL} >= :min_open)")
        params["min_open"] = int(filters["open"])
    if filters["when"] == "today":
        where.append("e.starts_at < :until")
        params["until"] = to_db(datetime.combine(now.date() + timedelta(days=1), time()))
    elif filters["when"] == "week":
        where.append("e.starts_at < :until")
        params["until"] = to_db(now + timedelta(days=7))
    elif filters["when"] == "month":  # until the end of this calendar month
        where.append("e.starts_at < :until")
        next_month = (now.replace(day=28) + timedelta(days=4)).replace(day=1)
        params["until"] = to_db(datetime.combine(next_month.date(), time()))

    # "Show more games" grows the list a page at a time (one extra row tells us if there's more).
    page = request.args.get("page", "1")
    page = min(int(page), MAX_FEED_PAGES) if is_number(page) and int(page) > 0 else 1
    events = query_events(where, params, limit=page * FEED_PAGE_SIZE + 1)
    more_page = page + 1 if len(events) > page * FEED_PAGE_SIZE and page < MAX_FEED_PAGES else None
    capped = len(events) > page * FEED_PAGE_SIZE and page >= MAX_FEED_PAGES  # even more games than we list
    events = events[:page * FEED_PAGE_SIZE]

    # "Need players" posts starting soon (any sport) go in their own strip at the top. While filtering,
    # the strip is hidden and those games stay in the list, so the results match the filters exactly.
    filtering = filters["scope"] == "full" or any(filters[key] for key in ("sport", "location", "skill", "when", "open"))
    need_players = [] if filtering else [
        e for e in query_events(
            ["e.cancelled = 0", "e.is_quick = 1", "e.ends_at >= :now", "e.starts_at <= :soon", NOT_BLOCKED,
             games_open_to_me(), MEMBERS_ONLY_FOR_MEMBERS,
             SHOWN_UNLESS_FULL,  # before the limit of 10: full posts can't push open ones out of the strip
             # a game well under way isn't a call for players any more (unless it's yours to find)
             "(e.starts_at >= :late OR EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me))",
             # a private post isn't a call to everyone: only its players and invited friends see it up top
             "(e.is_private = 0 OR EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me)"
             " OR EXISTS (SELECT 1 FROM invites i WHERE i.event_id = e.id AND i.guest_id = :me AND i.status = 'pending'))"],
            {"now": to_db(now), "soon": to_db(now + QUICK_WINDOW), "late": to_db(now - LATE_JOIN_WINDOW),
             "hold_now": to_db(now)},
            limit=10,
        )
        if spots_left(e) != 0 or e["i_am_going"] or e["i_am_invited"]
    ]
    # (the live map above the list shows what's on soon, so these games stay in the list too: no separate strip)

    up_next = query_events(
        ["e.cancelled = 0", "e.ends_at >= :now", "e.starts_at <= :soon",
         "EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me)"],
        {"now": to_db(now), "soon": to_db(now + UP_NEXT_WINDOW)}, limit=1)

    celebrate_progress(g.user["id"])
    mark_seen("need_players")
    return render_template("events/feed.html", events=events, need_players=need_players,
                           filters=filters, my_sports=my_sports, nothing_in_mine=nothing_in_mine, up_next=up_next[0] if up_next else None,
                           month_name=now.strftime("%B"), more_page=more_page, capped=capped,
                           top_dawgs=top_dawgs(now=now, viewer=g.user["id"]), top_dawgs_from=TOP_DAWGS_SHOW_FROM,
                           texts_card=show_texts_card(), ski_season=now.month in SKI_SEASON_MONTHS,
                           map_pins=game_pins(live_games(now), now), spot_pins=spot_pins(now))


def show_texts_card():
    """'New: get updates by text' on Home, for people who joined before texts (or skipped them): until they
    add a number or tap Not now."""
    from .sms import sms_available
    user = g.user
    return sms_available() and not user["phone_verified"] and not user["texts_card_done"]


# ---------------------------------------------------------- create / edit

def read_event_form(form, event=None):
    """Validate the create/edit form. Returns (data, error)."""
    title = one_line(form.get("title"))
    sport = form.get("sport", "")
    location = form.get("location", "")
    skill_level = form.get("skill_level") or "All levels"  # not asked for private games
    note = multi_line(form.get("note"))
    now = now_local()

    if len(title) > 80:
        return None, "Event name is too long (80 characters max)."
    if sport not in SPORTS:
        return None, "Please choose a sport."
    if location not in LOCATIONS:
        return None, "Please choose a location."
    if location not in SPORT_LOCATIONS[sport]:
        return None, f"{SPORTS[sport]} can't be played at {location}. Choose another place."
    place_lat = place_lng = None
    place_address = ""
    if location == OFF_CAMPUS:
        place_lat, place_lng, place_address, error = read_spot(form)
        if error:
            return None, error
        if not note and not place_address and place_lat is None:
            return None, "Off campus: drop a pin, add the address, or say where in the note, so people can find you."
    if skill_level not in SKILL_LEVELS:
        return None, "Please choose a skill level."
    place = place_name({"sport": sport, "location": location, "place_address": place_address})
    if event is not None and title == event["title"] and filled_in_title(event):
        title = ""  # a name we filled in follows the place when the host moves the game
    title = title or default_title(sport, place)
    try:
        starts = parse_form(form.get("starts_at", ""))
    except ValueError:
        return None, "Event start time cannot be empty."
    try:
        ends = parse_form(form.get("ends_at", ""))
    except ValueError:
        return None, "Event end time cannot be empty."
    if ends <= starts:
        return None, "The event has to end after it starts."
    for moment in (starts, ends):
        if not exists_in_seattle(moment):
            return None, (f"{fmt_clock(to_db(moment))} doesn't exist on {moment.strftime('%b')} {moment.day}: "
                          "clocks jump ahead an hour for daylight saving. Pick another time.")
    max_hours = SPORT_MAX_HOURS.get(sport, DEFAULT_MAX_HOURS)
    if real_gap(starts, ends) > timedelta(hours=max_hours):  # real hours, even the night the clocks change
        longest = f"{max_hours // 24} days" if max_hours % 24 == 0 else f"{max_hours} hours"
        return None, f"{SPORTS[sport]} events can be at most {longest} long."
    if ends <= now:
        return None, "The end time has already passed."
    start_changed = event is None or to_db(starts) != event["starts_at"]
    if start_changed and starts < now:
        return None, "Event date can't be before now."
    if starts > now + timedelta(days=MAX_DAYS_AHEAD):
        return None, "Event date can't be more than a year away."
    # Only while the place is open. (An edit that keeps the same time and place isn't held to newer hours.)
    if event is None or (to_db(starts), to_db(ends), location) != (event["starts_at"], event["ends_at"],
                                                                     event["location"]):
        closed = closed_message(location, starts, ends)
        if closed and not form.get("closed_ok"):  # a warning, not a wall: "Post anyway" lets them go ahead
            g.closed_warning = closed
            return None, closed

    if len(note) > 500:
        return None, "Note is too long (500 characters max)."

    is_private, password, team_size, error = read_game_options(form, sport, event)
    if error:
        return None, error
    max_players, extra_players, error = read_players(form, sport, team_size, event)
    if error:
        return None, error
    open_to, error = read_open_to(form, is_private)
    if error:
        return None, error

    return {
        "title": title, "sport": sport, "location": location, "skill_level": skill_level,
        "starts_at": to_db(starts), "ends_at": to_db(ends), "max_players": max_players,
        "extra_players": extra_players, "note": note,
        "is_private": is_private, "password": password, "team_size": team_size, "open_to": open_to,
        "place_lat": place_lat, "place_lng": place_lng, "place_address": place_address,
    }, None


def read_open_to(form, is_private):
    """Who an open game is for (private games are for whoever the host invites). Returns (open_to, error)."""
    open_to = form.get("open_to") or "everyone"
    if is_private:
        return "everyone", None
    if open_to not in OPEN_TO_LABELS:  # (an older game may still say "Women & nonbinary")
        return "everyone", "Please pick who the game is open to."
    return open_to, None


def not_for_me(event):
    """Why this game isn't open to me, from the gender I chose on my profile (None = it's open to me)."""
    groups = OPEN_TO_GENDERS.get(event["open_to"])
    gender = g.user["gender"] if g.get("user") is not None else ""
    if groups and gender in STATED_GENDERS and gender not in groups:
        return f"This game is for {OPEN_TO_PHRASE[event['open_to']]}."
    return None


def join_confirm(event):
    """For the Join buttons: people who left gender blank are asked to confirm a game that's for a group."""
    gender = g.user["gender"] if g.get("user") is not None else ""
    if event["open_to"] in OPEN_TO_GENDERS and gender not in STATED_GENDERS:
        return f"This game is for {OPEN_TO_PHRASE[event['open_to']]}. Join?"
    return ""


def games_open_to_me():
    """SQL: leave out games whose group doesn't include the gender on my profile (nothing is hidden if it's blank)."""
    gender = g.user["gender"] if g.get("user") is not None else ""
    if gender not in STATED_GENDERS:
        return "1"
    fits = ["everyone"] + [key for key, genders in OPEN_TO_GENDERS.items() if gender in genders]
    return f"e.open_to IN ({', '.join(repr(key) for key in fits)})"


def default_title(sport, location):
    """A name for games created without one: "Basketball at the IMA", "Soccer at Denny Field"."""
    if sport in TRIP_SPORTS:
        where = location[0].lower() + location[1:] if location.startswith("The ") else location
        return "Ski & snowboard trip" if location == OFF_CAMPUS else f"Ski & snowboard trip to {where}"
    place = location.split(" (")[0]
    place = {"IMA": "the IMA", "Online": "online"}.get(place, place)
    if place.startswith("The "):  # "at the HUB", "at the Quad"
        place = "the " + place[4:]
    if location == OFF_CAMPUS:
        return f"{SPORTS[sport]} off campus"
    return f"{SPORTS[sport]} {'' if place == 'online' else 'at '}{place}"


def read_players(form, sport, team_size, event=None, allow_no_limit=True):
    """How many can play, and how many friends not on the app are already coming.
    Returns (max_players, extra_players, error). "Players" includes the host; in team vs team it's both teams.
    max_players None = no limit (New event's "No limit" box; Need players posts always count down)."""
    # Friends who aren't on the app get an invite link after posting (so they're counted once they join).
    extra = event["extra_players"] if event is not None else 0
    if team_size:
        return 2 * team_size, 0, None
    if allow_no_limit and form.get("no_limit"):
        return None, extra, None
    raw = form.get("players", "").strip()
    players = int(raw) if raw.isascii() and raw.isdigit() else (DEFAULT_PLAYERS.get(sport, 10) if not raw else 0)
    if not 2 <= players <= MAX_PLAYERS:
        return None, 0, f"Pick 2 to {MAX_PLAYERS} participants (you included)."
    taken = (event["going_count"] + event["extra_players"] + event["held_count"]) if event is not None else 1 + extra
    if players < taken:
        return None, 0, (f"{taken} spots are already taken or held for invited friends, so it can't be fewer "
                         "participants than that." if event else "That's more people than participants.")
    return players, extra, None


def club_levels(form):
    """The levels a club picked for its event (any mix): "All levels" for none or all of them."""
    picked = [level for level in CLUB_LEVELS if level in form.getlist("levels")]
    return "All levels" if len(picked) in (0, len(CLUB_LEVELS)) else ", ".join(picked)


def level_list(skill_level):
    """Back from "Casual, Intermediate" to the boxes to tick (none for "All levels")."""
    return [level for level in skill_level.split(", ") if level in CLUB_LEVELS]


def default_times(sport=""):
    if sport in TRIP_SPORTS:  # a day trip: tomorrow, early enough to drive up
        start = datetime.combine(now_local().date() + timedelta(days=1), time.fromisoformat(TRIP_START))
        return start.strftime("%Y-%m-%dT%H:%M"), (start + timedelta(hours=TRIP_HOURS)).strftime("%Y-%m-%dT%H:%M")
    start = (now_local() + timedelta(hours=1)).replace(minute=0)
    return start.strftime("%Y-%m-%dT%H:%M"), (start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")


SKI_PAGE_DAYS = 21  # trips shown on /ski: the next three weekends
SKI_PAGE_TRIPS = 6


@bp.route("/ski")
def ski():
    """sportivecircle.com/ski, the link in our Instagram bio for ski season: rides and crews to the mountain, for
    skiing and snowboarding. Logged in, it's Play's Mountain chip. Logged out, one screen: the trips coming up
    (where, day, seats left; never names, titles or notes), the drive and parking for each mountain, and one
    button. Signing up from here picks Skiing / Snowboarding and lands on the trips."""
    trips_page = url_for("events.feed", scope="all", sport=SKI_SPORT)
    if g.user is not None:
        return redirect(trips_page)
    now = now_local()
    trips = query_events(["e.sport = :sport", "e.cancelled = 0", "e.ends_at >= :now", "e.starts_at < :until",
                          "e.is_private = 0", "e.members_only = 0", SHOWN_UNLESS_FULL],
                         {"sport": SKI_SPORT, "now": to_db(now), "until": to_db(now + timedelta(days=SKI_PAGE_DAYS))},
                         limit=SKI_PAGE_TRIPS)
    mountains = [(place, PLACE_TIPS.get((SKI_SPORT, place), "")) for place in MOUNTAINS]
    return render_template("events/ski.html", trips=trips, mountains=mountains,
                           signup=url_for("auth.signup", sport=SKI_SPORT, next=trips_page),
                           login=url_for("auth.login", next=trips_page))


@bp.route("/events/new", methods=("GET", "POST"))
@login_required
def create():
    club = club_for_new_event(request.values.get("club", type=int))
    if request.method == "POST":
        form = request.form
        data, error = read_event_form(form)
        repeat = _int(form.get("repeat")) or 1
        if error is None and club is not None:
            # Club events: any mix of levels; they can be for members only, and repeat weekly (practices).
            data.update(club_id=club["id"], skill_level=club_levels(form),
                        members_only=1 if form.get("is_private") == "members" else 0,
                        try_it=1 if form.get("try_it") else 0)
            if data["try_it"] and (data["members_only"] or data["is_private"]):
                error = "A try-it-out session is for new people, so it has to be open to everyone."
        # Any game can repeat every week (a club's practice, or "Tuesday 9 PM basketball at the IMA"): people come
        # back for their game. Each week is its own game, and every week has to fit the place's hours.
        if error is None:
            if not 1 <= repeat <= MAX_REPEAT_WEEKS:
                error = f"A game can repeat for up to {MAX_REPEAT_WEEKS} weeks."
            elif from_db(data["starts_at"]) + timedelta(weeks=repeat - 1) > now_local() + timedelta(days=MAX_DAYS_AHEAD):
                error = "The last week would be more than a year away. Repeat for fewer weeks."
            else:  # the hours change with the season (the golf range, the WAC)
                for week in range(1, repeat):
                    closed = closed_message(data["location"], from_db(data["starts_at"]) + timedelta(weeks=week),
                                            from_db(data["ends_at"]) + timedelta(weeks=week))
                    if closed and not form.get("closed_ok"):
                        g.closed_warning = closed
                        error = f"Week {week + 1}: {closed}"
                        break
        if error is None:
            get_db().commit()
            get_db().execute("BEGIN IMMEDIATE")  # one post at a time, so a double tap can't make two copies
            error = posting_too_fast(repeat)  # (checked under the lock: two tabs can't both slip under the limit)
            if error is not None:
                get_db().rollback()
        if error is None:
            duplicate = get_db().execute(
                "SELECT 1 FROM events WHERE host_id = ? AND title = ? AND starts_at = ? AND cancelled = 0",
                (g.user["id"], data["title"], data["starts_at"]),
            ).fetchone()
            if duplicate:
                error = "This event has already been created."
        if error is None:
            room = (data["team_size"] - 1 if data["team_size"] else
                    MAX_PARTY if data["max_players"] is None else data["max_players"] - 1 - data["extra_players"])
            reserve, error = read_reservations(form, room)
        if error is None:
            ride = read_ride(form, data["sport"])
            event_id = insert_event(data, reserve, ride)
            posted, skipped = 1, 0
            for week in range(1, repeat):  # the same practice every week after the first
                starts = from_db(data["starts_at"]) + timedelta(weeks=week)
                ends = from_db(data["ends_at"]) + timedelta(weeks=week)
                if not (exists_in_seattle(starts) and exists_in_seattle(ends)):
                    skipped += 1  # that week's clock time doesn't exist (clocks jump ahead in March)
                    continue
                insert_event(dict(data, starts_at=to_db(starts), ends_at=to_db(ends), series_id=event_id), ride=ride)
                posted += 1
            if posted > 1:  # the weeks know each other by the first one's id ("Join every week")
                get_db().execute("UPDATE events SET series_id = id WHERE id = ?", (event_id,))
                get_db().commit()
            announce_new_game(get_event(event_id))  # friends and the club's people (the first week only)
            if club is not None:
                post_club_event(club, event_id, data, posted)
                flash(f"Posted {posted} weekly events. Your followers see it in Club updates." if posted > 1 else
                      "Posted! Your followers see it in Club updates.", "celebrate")
                if skipped:
                    flash("One week was skipped: clocks jump ahead that night, so that time doesn't exist.", "info")
            else:
                thing = "trip" if data["sport"] in TRIP_SPORTS else "game"
                flash(created_message(data["is_private"], reserve, f"Your {thing} is up!" if posted == 1 else
                                      f"Your {thing} is up, every {from_db(data['starts_at']).strftime('%A')} for "
                                      f"{posted} weeks!"), "celebrate")
                if skipped:
                    flash("One week was skipped: clocks jump ahead that night, so that time doesn't exist.", "info")
            return redirect(url_for("events.detail", event_id=event_id))
        get_db().rollback()  # let go of the write lock taken for the duplicate check
        form_error(error)
    elif request.args.get("again", type=int):
        form = play_again_form(request.args.get("again", type=int))
    else:
        sport = request.args.get("sport", "") or (club["sport"] if club else "")
        starts, ends = default_times(sport)
        form = MultiDict({"starts_at": starts, "ends_at": ends, "skill_level": "All levels",
                          "password": suggested_password(), "sport": sport,
                          # "Start a weekly game" on Play: a quarter of weeks, already picked
                          "repeat": WEEKLY_GAME_WEEKS if request.args.get("weekly") else 1,
                          # "Post a game here" on a spot on Play's map
                          "location": request.args.get("location", "") if request.args.get("location") in LOCATION_COORDS else ""})
    return render_template("events/form.html", form=form, event=None, club=club, weekly=bool(request.args.get("weekly")), friends=friends_of(g.user["id"]),
                           min_start=now_local().strftime("%Y-%m-%dT%H:%M"))


WEEKLY_GAME_WEEKS = 10  # what "Start a weekly game" picks: a UW quarter of classes
MAX_REPEAT_WEEKS = 12  # about a quarter of weekly games or practices


def play_again_form(event_id):
    """"Play again with this group": the game form filled in like a game you hosted or played in (sport, place,
    level, players), a week later than it was (or the next week after now), with the friends from it ticked to get
    a spot held. Only for its players: anyone else gets an empty form."""
    starts, ends = default_times()
    blank = MultiDict({"starts_at": starts, "ends_at": ends, "skill_level": "All levels", "password": suggested_password()})
    rows = query_events(["e.id = :id"], {"id": event_id}, limit=1)
    event = rows[0] if rows else None
    if event is None or event["club_id"] or not (event["host_id"] == g.user["id"] or event["i_am_going"]):
        return blank
    first, last = from_db(event["starts_at"]), from_db(event["ends_at"])
    week = timedelta(weeks=1)
    while first <= now_local():  # the same weekday and time, the next week that's still ahead
        first, last = first + week, last + week
    if first == from_db(event["starts_at"]):  # a game still ahead: the week after it
        first, last = first + week, last + week
    played = {row[0] for row in get_db().execute("SELECT user_id FROM rsvps WHERE event_id = ?", (event_id,))}
    played.add(event["host_id"])
    friends = [str(f["id"]) for f in friends_of(g.user["id"]) if f["id"] in played and f["id"] != g.user["id"]]
    return MultiDict([("title", event["title"]), ("sport", event["sport"]), ("location", event["location"]),
                      ("place_address", event["place_address"]),
                      ("pin", f"{event['place_lat']},{event['place_lng']}" if event["place_lat"] is not None else ""),
                      ("skill_level", event["skill_level"]), ("open_to", event["open_to"]),
                      ("players", str(event["max_players"] or "")), ("note", event["note"] or ""),
                      ("starts_at", first.strftime("%Y-%m-%dT%H:%M")), ("ends_at", last.strftime("%Y-%m-%dT%H:%M")),
                      ("password", suggested_password()), *(("reserve", friend) for friend in friends)])


def post_club_event(club, event_id, data, repeat):
    """A new club event goes in the club's updates, so followers and members hear about it (Clubs tab)."""
    get_db().execute("INSERT INTO club_posts (club_id, author_id, body, created_at, event_id, weeks)"
                     " VALUES (?, ?, ?, ?, ?, ?)",
                     (club["id"], g.user["id"], club_event_text(data, repeat), to_db(now_local()), event_id, repeat))
    get_db().commit()


def update_club_post(event, data):
    """An edited club event: its post in the club's updates (which are public) is rewritten with the new time and
    place, or without them once it's members-only or private (and with them again if it goes back to public).
    A post about a weekly series is linked to its first week: editing that one week doesn't rewrite the series'
    post with its new day or place (the other weeks didn't move), only who it's for, when that changes."""
    db = get_db()
    for post in db.execute("SELECT id, weeks FROM club_posts WHERE event_id = ?", (event["id"],)).fetchall():
        if post["weeks"] > 1:
            was = (bool(event["members_only"]), bool(event["is_private"]))
            if was == (bool(data.get("members_only")), bool(data.get("is_private"))):
                continue
            data = {**data, "title": event["title"], "location": event["location"],
                    "place_address": event["place_address"], "starts_at": event["starts_at"]}
        db.execute("UPDATE club_posts SET body = ? WHERE id = ?", (club_event_text(data, post["weeks"]), post["id"]))


def mark_club_post_canceled(event_id):
    """A canceled club event: its post (if it's about this one event) says so, instead of still advertising it."""
    get_db().execute("UPDATE club_posts SET body = 'Canceled: ' || body WHERE event_id = ? AND weeks = 1"
                     " AND body NOT LIKE 'Canceled: %'", (event_id,))


def club_event_text(data, repeat):
    """What a club's updates say about a new event (no when or where for members-only and private ones)."""
    if data.get("members_only"):  # updates are public: members see when and where on the Events tab
        return (f"New members-only events: every {from_db(data['starts_at']).strftime('%A')} for {repeat} weeks."
                if repeat > 1 else "New members-only event.") + " Members: see the Events tab."
    if data.get("is_private"):  # private: only invited people and password holders get the details
        return ("New private events." if repeat > 1 else "New private event.") + " Invited people: see your invites."
    when = fmt_when(data["starts_at"])
    welcome = "Try it out, new people welcome! " if data.get("try_it") else ""
    if repeat > 1:
        starts = from_db(data["starts_at"])
        text = (f"New: {data['title']}, every {starts.strftime('%A')} at {fmt_clock(data['starts_at'])} "
                f"for {repeat} weeks, starting {when} · {place_name(data)}")
    else:
        text = f"New event: {data['title']} · {when} · {place_name(data)}"
    return welcome + text


def club_for_new_event(club_id):
    """The club an officer is creating an event for (None for a normal event)."""
    if not club_id:
        return None
    club = get_db().execute(
        """SELECT c.* FROM clubs c JOIN club_members m ON m.club_id = c.id
           WHERE c.id = ? AND m.user_id = ? AND m.role = 'officer' AND c.status = 'approved'""",
        (club_id, g.user["id"])).fetchone()
    if club is None:
        abort(403)
    return club


@bp.route("/events/<int:event_id>/edit", methods=("GET", "POST"))
@login_required
def edit(event_id):
    event = get_event(event_id, host_only=True)
    if event["cancelled"]:
        flash("This game was canceled, so it can't be edited.", "error")
        return redirect(url_for("events.detail", event_id=event_id))
    if from_db(event["ends_at"]) < now_local():  # it happened: it stays in everyone's history as it was
        flash("This game is over, so it can't be edited. Post a new one instead.", "error")
        return redirect(url_for("events.detail", event_id=event_id))
    if request.method == "POST":
        form = request.form
        data, error = read_event_form(form, event)
        if error is None and event["club_id"]:
            data.update(skill_level=club_levels(form), members_only=1 if form.get("is_private") == "members" else 0)
        elif error is None:
            data.update(members_only=0)
        if error is None:
            db = get_db()
            # The size check is repeated inside the UPDATE: someone may have joined since the form was checked.
            saved = db.execute(
                f"""UPDATE events SET revision = revision + 1, title = :title, sport = :sport, location = :location,
                       starts_at = :starts_at, ends_at = :ends_at, skill_level = :skill_level,
                       max_players = :max_players, note = :note, is_private = :is_private, password = :password,
                       open_to = :open_to, members_only = :members_only,
                       place_lat = :place_lat, place_lng = :place_lng, place_address = :place_address
                   WHERE id = :id AND cancelled = 0 AND (:max_players IS NULL OR :max_players >= (
                       SELECT e.extra_players + {HELD} + (SELECT COUNT(*) FROM rsvps r WHERE r.event_id = e.id)
                       FROM events e WHERE e.id = :id))""",
                {**data, "id": event_id, "hold_now": now_param()},
            ).rowcount
            if not saved and db.execute("SELECT cancelled FROM events WHERE id = ?", (event_id,)).fetchone()[0]:
                db.rollback()  # canceled while this was being edited: nothing to change, nobody to tell
                flash("This game was canceled, so it can't be edited.", "error")
                return redirect(url_for("events.detail", event_id=event_id))
            if not saved:
                db.rollback()
                form_error("Someone just joined, so there are more people in than that. Pick more players.")
                return render_template("events/form.html", form=form, event=get_event(event_id), min_start="")
            if data["starts_at"] != event["starts_at"]:  # a reminder for the old time doesn't cover the new one
                db.execute("UPDATE rsvps SET reminder_sent = 0 WHERE event_id = ?", (event_id,))
            was, now_is = default_reminder(event["sport"]), default_reminder(data["sport"])
            if was != now_is:  # it became a ski trip (or stopped being one): the usual reminder changes with it
                db.execute("UPDATE rsvps SET remind_minutes = ? WHERE event_id = ? AND remind_minutes = ?",
                           (now_is, event_id, was))
            if data["members_only"] and not event["members_only"]:  # now members-only: outsiders are out
                left_out = drop_non_members(event)
            else:
                left_out = 0
            if event["club_id"]:
                update_club_post(event, data)
            update_announcements(get_event(event_id))  # friends' "posted a game" notices: the new time, or gone
            told = tell_players_it_changed(event, data, by=g.user)
            db.commit()
            flash(("Saved. Everyone going sees it in their notifications (this game changed a lot today, so not "
                   "everyone got another email)." if told and g.get("change_emails_skipped") else
                   "Saved. Everyone going got a heads-up." if told else "Saved.")
                  + (f" {left_out} who aren't members are off the game now and were told." if left_out else ""),
                  "success")
            return redirect(url_for("events.detail", event_id=event_id))
        form_error(error)
    else:
        form = MultiDict({
            "title": event["title"], "sport": event["sport"], "location": event["location"],
            "skill_level": event["skill_level"], "starts_at": to_form(event["starts_at"]),
            "ends_at": to_form(event["ends_at"]), "note": event["note"],
            "players": event["max_players"] or "", "no_limit": "" if event["max_players"] else "1",
            "is_private": "1" if event["is_private"] else ("members" if event["members_only"] else ""),
            "password": event["password"], "open_to": event["open_to"],
            "place_address": event["place_address"],
            "pin": f"{event['place_lat']},{event['place_lng']}" if event["place_lat"] is not None else "",
        })
        form.setlist("levels", level_list(event["skill_level"]))
    return render_template("events/form.html", form=form, event=event, min_start="")


@bp.route("/events/<int:event_id>/cancel", methods=("POST",))
@login_required
def cancel(event_id):
    event = get_event(event_id, host_only=True)
    if event["cancelled"] or from_db(event["ends_at"]) < now_local():
        return redirect(url_for("events.detail", event_id=event_id))
    db = get_db()
    # Only if nobody canceled it in the meantime (two officers at once): players are told once.
    if not db.execute("UPDATE events SET cancelled = 1, revision = revision + 1 WHERE id = ? AND cancelled = 0",
                      (event_id,)).rowcount:
        db.commit()
        return redirect(url_for("events.detail", event_id=event_id))
    db.commit()
    told = players_except_host(event, by=g.user)
    tell_players_it_was_cancelled(event, by=g.user)
    flash("Canceled. Everyone who joined was told." if told else "Canceled.", "info")
    return redirect(url_for("events.my_events"))


def players_except_host(event, by=None):
    """Everyone going, except whoever made the change (`by`; the host when not given). When another officer
    changes a club event, the host is told like everyone else."""
    return get_db().execute(
        """SELECT u.id, u.email, u.full_name FROM rsvps r JOIN users u ON u.id = r.user_id
           WHERE r.event_id = ? AND r.user_id != ? AND u.suspended = 0""",
        (event["id"], by["id"] if by is not None else event["host_id"])).fetchall()


def drop_non_members(event):
    """A club event just became members-only: people going who aren't members (and invites to them) are off it,
    with a notice. Returns how many. The caller commits."""
    db = get_db()
    outsiders = db.execute(
        """SELECT r.user_id FROM rsvps r WHERE r.event_id = ? AND r.user_id != ? AND r.user_id NOT IN
           (SELECT user_id FROM club_members WHERE club_id = ? AND role IN ('member', 'officer'))""",
        (event["id"], event["host_id"], event["club_id"])).fetchall()
    for row in outsiders:
        db.execute("DELETE FROM rsvps WHERE event_id = ? AND user_id = ?", (event["id"], row["user_id"]))
        notify(row["user_id"], "game_updates", f"{event_title(event)} is now for {event['club_name']} members only, "
               "so you're off it.", url_for("clubs.view", club_id=event["club_id"]), key=f"change:{event['id']}")
    outside = """event_id = ? AND status IN ('pending', 'requested') AND guest_id NOT IN
                 (SELECT user_id FROM club_members WHERE club_id = ? AND role IN ('member', 'officer'))"""
    db.execute(f"DELETE FROM notices WHERE key = ? AND user_id IN (SELECT guest_id FROM invites WHERE {outside})",
               (f"invite:{event['id']}", event["id"], event["club_id"]))
    db.execute(f"UPDATE invites SET status = 'canceled' WHERE {outside}", (event["id"], event["club_id"]))
    # "Maya posted Open run (Sat 3 PM). Want in?" in outsiders' bells: gone, it's not for them anymore.
    db.execute("""DELETE FROM notices WHERE key = ? AND user_id NOT IN
                  (SELECT user_id FROM club_members WHERE club_id = ? AND role IN ('member', 'officer'))""",
               (f"friend_game:{event['id']}", event["club_id"]))
    return len(outsiders)


def what_changed(event, data):
    """Plain words for what the host changed that players need to know ("new time: Sat, Oct 3 · 3:00 PM")."""
    changes = []
    if data["starts_at"] != event["starts_at"]:
        changes.append(f"new time: {fmt_when(data['starts_at'])}")
    elif data["ends_at"] != event["ends_at"]:
        changes.append(f"now ends at {fmt_clock(data['ends_at'])}")
    if place_name(data) != place_name(event):
        changes.append(f"new place: {place_name(data)}")
    if data["sport"] != event["sport"]:
        changes.append(f"now {SPORTS[data['sport']]}")
    if data["note"] != event["note"]:
        changes.append("new note")
    return changes


def tell_players_it_changed(event, data, by=None):
    """The host (or, for a club event, `by`, the officer who did it) changed something important: a notice in
    everyone's bell, plus an email when the time or place changed (so nobody shows up at the old one).
    Returns True if anyone was told. Caller commits."""
    changes = what_changed(event, data)
    players = players_except_host(event, by)
    # Friends with a spot held ("You down?") are deciding on the old time and place: their invite is updated too.
    invited = get_db().execute(
        """SELECT i.guest_id, v.full_name AS inviter_name FROM invites i JOIN users v ON v.id = i.inviter_id
           JOIN users u ON u.id = i.guest_id WHERE i.event_id = ? AND i.status = 'pending' AND u.suspended = 0""",
        (event["id"],)).fetchall()
    if not changes or not (players or invited):
        return False
    title = data["title"] if not event["is_quick"] else event_title({**dict(event), **data})
    host = (by["full_name"] if by is not None else event["host_name"]).split()[0]
    link = url_for("events.detail", event_id=event["id"])
    for player in players:
        notify(player["id"], "game_updates", f"{host} changed {title}: {', '.join(changes)}", link,
               key=f"change:{event['id']}")
    for row in invited:
        notify(row["guest_id"], "invites", f"{row['inviter_name'].split()[0]} wants you in {title}, which changed: "
               f"{', '.join(changes)}. You down?", link, key=f"invite:{event['id']}")
    if any(change.startswith(("new time", "new place", "now ends", "now ")) for change in changes):
        # The bell always has the latest; emails and texts about one game: at most CHANGE_ALERTS_PER_DAY a day each.
        db, now = get_db(), now_local()
        since = to_db(now - timedelta(days=1))
        everyone = len(players)
        players = [player for player in players if db.execute(
            "SELECT COUNT(*) FROM change_alerts WHERE event_id = ? AND user_id = ? AND sent_at >= ?",
            (event["id"], player["id"], since)).fetchone()[0] < CHANGE_ALERTS_PER_DAY]
        g.change_emails_skipped = len(players) < everyone  # the host is told honestly (edit())
        db.executemany("INSERT INTO change_alerts (user_id, event_id, sent_at) VALUES (?, ?, ?)",
                       [(player["id"], event["id"], to_db(now)) for player in players])
        db.commit()  # the change is saved before the texts and emails go out, so nobody else waits on them
        for player in players:
            # The text says what really changed, like the email ("now ends at 9 PM" isn't a new start time).
            text_user(player["id"], kind="important", body=f"{host} changed {title}: {', '.join(changes)}. "
                                    f"{public_url('events.detail', event_id=event['id'])}")
        for player in players:
            try:
                subject = f"Changed: {title}"
                body, html = compose(
                    subject, f"{title} changed",
                    [f"Hey {player['full_name'].split()[0]}, {host} changed this game: {', '.join(changes)}.",
                     *([f"🏅 Now {SPORTS[data['sport']]}"] if data["sport"] != event["sport"] else []),
                     f"When: {fmt_when(data['starts_at'])} – {fmt_clock(data['ends_at'])}", f"Where: {place_name(data)}"],
                    button=("See the game", public_url("events.detail", event_id=event["id"])),
                    reason="You're getting this because you joined this game.",
                    preheader=f"{host} changed {title}.")
                send_email(player["email"], subject, body, html=html)
            except Exception:  # one bad address shouldn't stop the others
                log.exception("Couldn't email %s about a changed event", player["email"])
    return True


def tell_players_it_was_cancelled(event, page_stays=True, by_host=True, by=None):
    """Tell everyone who joined (except the host), so nobody shows up to an empty field.
    page_stays=False when the game is about to be deleted (the host's account is going), so links go to the feed.
    by_host=False when Sportive Circle canceled it (a suspended host, a denied club): it doesn't name the host.
    A club event's post in the club's updates is marked "Canceled:" too, however it was canceled."""
    if event["club_id"]:
        mark_club_post_canceled(event["id"])
    players = players_except_host(event, by)
    title, when = event_title(event), fmt_when(event["starts_at"])
    name = by["full_name"] if by is not None else event["host_name"]  # the officer who canceled a club event
    who = name.split()[0] if by_host else "Sportive Circle"
    who_full = name if by_host else "Sportive Circle"
    link = url_for("events.detail", event_id=event["id"]) if page_stays else url_for("events.feed")
    # "Maya posted a game. Want in?" is over too.
    get_db().execute("DELETE FROM notices WHERE key = ?", (f"friend_game:{event['id']}",))
    for player in players:
        notify(player["id"], "game_updates", f"{who} canceled {title} ({when})",
               link, key=f"change:{event['id']}")
    # Friends with an open invite ("You down?") hear about it too, and the invite closes.
    db = get_db()
    invited = db.execute("SELECT guest_id FROM invites WHERE event_id = ? AND status IN ('pending', 'requested')",
                         (event["id"],)).fetchall()
    db.execute("UPDATE invites SET status = 'canceled' WHERE event_id = ? AND status IN ('pending', 'requested')",
               (event["id"],))
    for row in invited:
        notify(row["guest_id"], "invites", f"{who} canceled {title} ({when}), "
               "so that invite is off.", url_for("events.feed"), key=f"invite:{event['id']}")
    db.commit()
    for player in players:
        text_user(player["id"], f"{who} canceled {title} ({when}).", kind="important")
    for player in players:
        try:
            subject = f"Canceled: {title} ({when})"
            body, html = compose(
                subject, f"{title} was canceled",
                [f"Hey {player['full_name'].split()[0]}, heads up: {who_full} canceled this game.",
                 f"When: {when}", f"Where: {place_name(event)}", "No worries, there are more games waiting for you."],
                button=("Find another game", public_url("events.feed")),
                reason="You're getting this because you joined this game.",
                preheader=f"{who_full} canceled {title}.")
            send_email(player["email"], subject, body, html=html)
        except Exception:  # one bad address shouldn't stop the others
            log.exception("Couldn't email %s about a canceled event", player["email"])


# ------------------------------------------------------ "Need players" post

@bp.route("/need-players", methods=("GET", "POST"))
@login_required
def quick():
    """Need players used to be its own form. There's one game form now (it has "Right now / In 30 min"), so
    links to this page go there; a post from an old open tab still works."""
    if request.method == "GET":
        return redirect(url_for("events.create", sport=request.args.get("sport") or None))
    form = request.form
    if request.method == "POST":
        error = None
        sport = form.get("sport", "")
        location = form.get("location", "")
        skill_level = form.get("skill_level") or "All levels"  # not asked for private games
        note = multi_line(form.get("note"))
        starts_in = dict(QUICK_START_OPTIONS).get(_int(form.get("starts_in")))
        duration = dict(QUICK_DURATIONS).get(_int(form.get("duration")))
        is_private, password, team_size, max_players, extra, reserve = 0, "", None, 0, 0, []

        if sport not in SPORTS:
            error = "Please choose a sport."
        elif location not in LOCATIONS:
            error = "Please choose a location."
        elif location not in SPORT_LOCATIONS[sport]:
            error = f"{SPORTS[sport]} can't be played at {location}. Choose another place."
        elif location == OFF_CAMPUS and read_spot(form)[3]:
            error = read_spot(form)[3]
        elif location == OFF_CAMPUS and not note and not read_spot(form)[2] and read_spot(form)[0] is None:
            error = "Off campus: drop a pin, add the address, or say where in the note, so people can find you."
        elif skill_level not in SKILL_LEVELS:
            error = "Please choose a skill level."
        elif starts_in is None or duration is None:
            error = "Please choose when you're playing."
        elif len(note) > 500:
            error = "Note is too long (500 characters max)."
        open_to = "everyone"
        if error is None:
            is_private, password, team_size, error = read_game_options(form, sport)
        if error is None:
            open_to, error = read_open_to(form, is_private)
        if error is None:
            max_players, extra, error = read_players(form, sport, team_size, allow_no_limit=False)
        if error is None:
            room = team_size - 1 if team_size else max_players - 1 - extra
            reserve, error = read_reservations(form, room)
            if error and is_private:
                error = error.replace("reserve", "invite")
        needed = (max_players or 0) - 1 - extra - len(reserve)
        if error is None and needed < 1 and not team_size:
            error = "Everyone's already coming, so there's no one to find. Pick more participants."
        if error is None:
            get_db().commit()
            get_db().execute("BEGIN IMMEDIATE")  # checked under the lock: two tabs can't both slip under the limit
            error = posting_too_fast(1)
            if error is not None:
                get_db().rollback()

        if error is None:
            # Real minutes from now, so a game never lands in the hour skipped when clocks jump ahead.
            starts = round_up_5(add_real(now_local(), timedelta(minutes=_int(form.get("starts_in")))))
            if not exists_in_seattle(starts):  # rounded up into the skipped hour (1:58 -> 2:00): it's 3:00
                starts += timedelta(hours=1)
            ends = add_real(starts, timedelta(minutes=_int(form.get("duration"))))
            error = closed_message(location, starts, ends)  # only while the place is open
            if error is not None:
                get_db().rollback()  # (the posting lock above)
        if error is None:
            event_id = insert_event({
                "title": f"{team_size}v{team_size} {SPORTS[sport]}" if team_size else f"Need {needed} for {SPORTS[sport]}",
                "sport": sport, "location": location,
                "skill_level": skill_level, "starts_at": to_db(starts), "ends_at": to_db(ends),
                "max_players": max_players, "extra_players": extra, "note": note, "is_quick": 1,
                "is_private": is_private, "password": password, "team_size": team_size, "open_to": open_to,
                **(dict(zip(("place_lat", "place_lng", "place_address"), read_spot(form)[:3]))
                   if location == OFF_CAMPUS else {}),
            }, reserve)
            announce_new_game(get_event(event_id))
            flash(created_message(is_private, reserve, "Posted! It's at the top of everyone's feed."), "celebrate")
            return redirect(url_for("events.detail", event_id=event_id))
        form_error(error)
    return render_template("events/quick.html", form=form, start_options=QUICK_START_OPTIONS,
                           durations=QUICK_DURATIONS, friends=friends_of(g.user["id"]))


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------ detail / RSVP

@bp.route("/events/<int:event_id>")
@login_required
def detail(event_id):
    event = get_event(event_id)
    me = g.user["id"]
    inside = can_see_inside(event)
    attendees = get_db().execute(
        """SELECT u.id, u.full_name, u.grad_year, u.avatar_updated, r.team, r.ride, r.ride_seats
           FROM rsvps r JOIN users u ON u.id = r.user_id
           WHERE r.event_id = ? AND (u.suspended = 0 OR u.id = ?) ORDER BY r.created_at""",  # suspended: hidden
        (event_id, me),
    ).fetchall() if inside else []
    invite = None if event["i_am_going"] else my_invite(event_id, me)
    my_team = next((person["team"] for person in attendees if person["id"] == me), None)
    teams = None
    if event["team_size"] and inside:
        counts = team_counts(event_id)
        teams = {team: {"players": [p for p in attendees if p["team"] == team], "count": counts[team],
                        "held": held_spots(event_id, team=team)} for team in (1, 2)}
    my_rsvp = get_db().execute("SELECT remind_minutes, ride, ride_seats FROM rsvps WHERE event_id = ? AND user_id = ?",
                               (event_id, me)).fetchone()
    # The "put it on your home screen" card: only on the first game they ever joined (Home has it too).
    first_game = get_db().execute("SELECT event_id FROM rsvps WHERE user_id = ? ORDER BY created_at, event_id LIMIT 1",
                                  (me,)).fetchone()
    return render_template("events/detail.html", event=event, attendees=attendees, inside=inside,
                           manage=can_manage(event),
                           first_game=bool(first_game) and first_game["event_id"] == event_id,
                           my_reminder=my_rsvp["remind_minutes"] if my_rsvp else None, remind_choices=remind_choices(event["sport"]),
                           join_weeks=weeks_to_join(event), my_weeks=weeks_im_in(event),
                           my_ride=my_rsvp if my_rsvp and event["sport"] in TRIP_SPORTS else None,
                           ended=from_db(event["ends_at"]) < now_local(),
                           share_url=public_url("events.detail", event_id=event_id),
                           blocked=is_blocked_between(me, event["host_id"]),
                           invite=invite, hold_minutes=hold_minutes_left(invite),
                           invited=pending_invites(event_id), teams=teams, my_team=my_team,
                           requests=requested_invites(event_id) if event["i_am_going"] or can_manage(event) else [],
                           # my own held spot is still mine to take, even if the game looks full to others
                           spots_for_me=None if spots_left(event) is None
                           else spots_left(event) + (1 if hold_minutes_left(invite) else 0),
                           held=None if hold_minutes_left(invite) or event["i_am_going"] else full_for_now(event))


def full_for_now(event):
    """Why a game with open spots still says Full: friends invited by players hold them for 30 minutes.
    Returns {"spots", "whose", "opens_at" (clock), "minutes", "seconds"} or None if it's really full (or not full)."""
    if event["max_players"] is None or event["team_size"]:
        return None
    me = g.user["id"]
    db = get_db()
    playing = db.execute("SELECT COUNT(*) FROM rsvps WHERE event_id = ?", (event["id"],)).fetchone()[0]
    if playing + event["extra_players"] >= event["max_players"]:
        return None  # full with real players: nothing opens on its own
    holds = holds_for_others(event["id"], except_user=me)
    if holds is None:
        return None
    spots, names, soonest = holds
    seconds = max(0, int((from_db(soonest) - now_local()).total_seconds()))
    if not can_see_inside(event):
        whose = "invited friends"  # private or members-only: who's playing is for the people inside
    else:
        who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        whose = f"friends {who} invited"
    return {"spots": spots, "whose": whose, "opens_at": fmt_clock(soonest), "minutes": max(1, -(-seconds // 60)),
            "seconds": seconds}


def full_for_now_message(held):
    spots = f"{held['spots']} spot{'s are' if held['spots'] != 1 else ' is'}"
    return (f"Sorry, this game is full for now: {spots} held for {held['whose']}. "
            f"If nobody takes it, a spot opens at {held['opens_at']} (in {held['minutes']} min).")


KEPT_OUT = "The host took you off this game, so you can't rejoin it. There are more games on Home."


def kept_out(event, invite):
    """The host took me off this game. Only the host inviting me again lets me back in (not a friend's invite)."""
    if invite is not None and invite["inviter_id"] == event["host_id"]:
        return False
    return get_db().execute("SELECT 1 FROM removed_players WHERE event_id = ? AND user_id = ?",
                            (event["id"], g.user["id"])).fetchone() is not None


def join_problem(event, password=None):
    """Why I can't join this game right now (None = I can). Checks everything except the capacity,
    which try_join checks in the same statement that adds the player."""
    me = g.user["id"]
    invite = my_invite(event["id"], me)
    if event["cancelled"]:
        return "This game was canceled."
    if event["on_hold"]:
        return "This club event is on hold while the club is reviewed."
    if from_db(event["ends_at"]) < now_local():
        return "This game already ended."
    if event["i_am_going"]:
        return "You're already going."
    if is_blocked_between(me, event["host_id"]):
        # Blocking means no contact at all, and that includes showing up to each other's games.
        return "You can't join this game."
    if not_for_me(event):
        return not_for_me(event)
    if kept_out(event, invite):
        return KEPT_OUT
    if event["members_only"] and not event["i_am_member"]:
        return f"This event is for {event['club_name']} members."
    if event["team_size"] and invite is None:
        return "Team games are invite-only. Challenge them with your own team, or ask a player to invite you."
    if event["is_private"] and invite is None:
        if too_many_password_tries(event["id"], me):
            return "Too many wrong passwords. Try again in an hour, or ask to be invited."
        if not password or not same_secret(password.strip(), event["password"]):
            if password and password.strip():  # tapping Join before typing it isn't a wrong guess
                count_wrong_password(event["id"], me)
            return "That's not the password." if password else "This game is private. Enter the password."
    return None


def try_join(event, password=None, team=None):
    """Join (or explain why not). Returns (joined, message). Uses my held spot if I was invited."""
    problem = join_problem(event, password)
    if problem:
        return False, problem
    me = g.user["id"]
    invite = my_invite(event["id"], me)
    team = invite["team"] if invite and invite["team"] else team
    db = get_db()
    # The capacity check and the insert happen in one statement, so two people tapping "Join" at the
    # same moment can't both take the last spot. Spots held for other invited friends don't count as open.
    # OR IGNORE: a double tap (or two tabs) must not crash on the one-RSVP-per-person rule.
    cur = db.execute(
        f"""INSERT OR IGNORE INTO rsvps (event_id, user_id, created_at, team, remind_minutes)
            SELECT e.id, :me, :now, :team, :remind FROM events e
            WHERE e.id = :id AND e.cancelled = 0 AND (e.max_players IS NULL OR
                  e.extra_players + (SELECT COUNT(*) FROM rsvps r WHERE r.event_id = e.id)
                  + ({HELD} - (SELECT COUNT(*) FROM invites o WHERE o.event_id = e.id AND o.guest_id = :me
                                AND o.status = 'pending' AND o.expires_at > :hold_now)) < e.max_players)
              AND (:team IS NULL OR e.team_size IS NULL OR
                   (SELECT COUNT(*) FROM rsvps r WHERE r.event_id = e.id AND r.team = :team)
                   + (SELECT COUNT(*) FROM invites t WHERE t.event_id = e.id AND t.team = :team AND t.guest_id != :me
                      AND t.status = 'pending' AND t.expires_at > :hold_now) < e.team_size)""",
        {"me": me, "id": event["id"], "now": to_db(now_local()), "hold_now": now_param(), "team": team,
         "remind": default_reminder(event["sport"])})
    if not cur.rowcount:
        db.commit()
        if db.execute("SELECT 1 FROM rsvps WHERE event_id = ? AND user_id = ?", (event["id"], me)).fetchone():
            return False, "You're already going."
        held = full_for_now(event)
        return False, full_for_now_message(held) if held else "Sorry, this game is full."
    # "Maya posted a game" is old news once you're in it.
    db.execute("DELETE FROM notices WHERE user_id = ? AND key = ?", (me, f"friend_game:{event['id']}"))
    if invite:
        db.execute("UPDATE invites SET status = 'accepted' WHERE id = ?", (invite["id"],))
        notify(invite["inviter_id"], "invites", f"{g.user['full_name'].split()[0]} is in for {event_title(event)}.",
               url_for("events.detail", event_id=event["id"]), key=f"reply:{event['id']}:{me}")
    db.commit()
    return True, "You're in! See you there."


@bp.route("/events/<int:event_id>/join", methods=("POST",))
@login_required
def join(event_id):
    event = get_event(event_id)
    joined, message = try_join(event, request.form.get("password"))
    if joined and request.form.get("next") and weeks_to_join(get_event(event_id)):  # from a card: its page has the button
        message = "You're in! It's a weekly game: open it to join every week."
    flash(message, "celebrate" if joined else ("info" if message == "You're already going." else "error"))
    if joined:
        clash = overlapping_event(event)
        if clash:
            flash(f"Heads up: this overlaps with “{event_title(clash)}” ({fmt_clock(clash['starts_at'])}), "
                  "which you're also going to.", "info")
    if joined and event["sport"] in TRIP_SPORTS:  # next: how are you getting there?
        return redirect(url_for("events.detail", event_id=event_id, _anchor="ride"))
    if request.form.get("next") and (joined or not event["is_private"]):  # joined from a feed card: stay there
        return redirect(safe_next(request.form["next"]))
    return redirect(url_for("events.detail", event_id=event_id))


def weeks_ahead(event):
    """The weeks of a weekly game that aren't over (this one included). [] for a game that doesn't repeat."""
    if event["series_id"] is None:
        return []
    return query_events(["e.series_id = :series", "e.cancelled = 0", "e.ends_at >= :now"],
                        {"series": event["series_id"], "now": to_db(now_local())})


def weeks_to_join(event):
    """The weeks "Join every week" would put me in: the ones I'm not in yet that I may join and that have room.
    A private game's other weeks open up once I'm in one of them, while they still have the same password."""
    if event["team_size"] or (event["is_private"] and not event["i_am_going"]):
        return []
    return [week for week in weeks_ahead(event)
            if not week["i_am_going"] and not week["team_size"] and spots_left(week) != 0
            and (not week["is_private"] or (event["is_private"] and week["password"] == event["password"]))
            and join_problem(week, week["password"]) is None]


def weeks_im_in(event):
    """The weeks "Leave every week" would take me out of (a host cancels instead)."""
    return [week for week in weeks_ahead(event) if week["i_am_going"] and week["host_id"] != g.user["id"]]


@bp.route("/events/<int:event_id>/weeks/join", methods=("POST",))
@login_required
def join_weeks(event_id):
    """"Join every week": one tap joins every week that still has room. Each week is still its own game."""
    joined, missed = [], 0
    for week in weeks_to_join(get_event(event_id)):
        if try_join(week, week["password"])[0]:
            joined.append(week)
        else:
            missed += 1  # someone took its last spot just now
    if not joined:
        flash("There are no more weeks you can join.", "info")
        return redirect(url_for("events.detail", event_id=event_id))
    flash(f"You're in for {len(joined)} week{'s' if len(joined) != 1 else ''}! Can't make one? Leave just that week.",
          "celebrate")
    if missed:
        flash(f"{missed} week{'s' if missed != 1 else ''} just filled up.", "info")
    clashes = [(week, clash) for week in joined if (clash := overlapping_event(week))]
    if clashes:
        week, clash = clashes[0]
        more = f" ({len(clashes) - 1} more week{'s' if len(clashes) != 2 else ''} overlap too)" if len(clashes) > 1 else ""
        flash(f"Heads up: {fmt_when(week['starts_at'])} overlaps with “{event_title(clash)}”, "
              f"which you're also going to{more}.", "info")
    return redirect(url_for("events.detail", event_id=event_id))


@bp.route("/events/<int:event_id>/weeks/leave", methods=("POST",))
@login_required
def leave_weeks(event_id):
    """"Leave every week": out of every week that isn't over. Weeks already played stay in your history."""
    weeks = weeks_im_in(get_event(event_id))
    db = get_db()
    db.executemany("DELETE FROM rsvps WHERE event_id = ? AND user_id = ?", [(week["id"], g.user["id"]) for week in weeks])
    db.commit()
    flash(f"You left {len(weeks)} week{'s' if len(weeks) != 1 else ''}." if weeks else "You weren't going to this game.",
          "info")
    return redirect(url_for("events.detail", event_id=event_id))


def overlapping_event(event):
    """Another event I'm going to that overlaps this one's time, if any."""
    rows = query_events(
        ["e.id != :id", "e.cancelled = 0", "e.starts_at < :ends", "e.ends_at > :starts",
         "EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me)"],
        {"id": event["id"], "starts": event["starts_at"], "ends": event["ends_at"]}, limit=1)
    return rows[0] if rows else None


# Seattle's time zone rules, so calendar apps put the event at the right local time (RFC 5545).
ICS_TIMEZONE = [
    "BEGIN:VTIMEZONE", "TZID:America/Los_Angeles",
    "BEGIN:DAYLIGHT", "TZOFFSETFROM:-0800", "TZOFFSETTO:-0700", "TZNAME:PDT", "DTSTART:19700308T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU", "END:DAYLIGHT",
    "BEGIN:STANDARD", "TZOFFSETFROM:-0700", "TZOFFSETTO:-0800", "TZNAME:PST", "DTSTART:19701101T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "END:STANDARD",
    "END:VTIMEZONE",
]


def ics_fold(line):
    """Calendar files allow at most 75 bytes per line; longer lines continue on the next line after a space."""
    data = line.encode("utf-8")
    if len(data) <= 75:
        return line
    parts, current = [], b""
    for char in line:
        encoded = char.encode("utf-8")
        if len(current) + len(encoded) > (75 if not parts else 74):
            parts.append(current.decode("utf-8"))
            current = b""
        current += encoded
    parts.append(current.decode("utf-8"))
    return "\r\n ".join(parts)


@bp.route("/events/<int:event_id>/calendar.ics")
@login_required
def calendar_file(event_id):
    """'Add to calendar': a standard .ics file that Apple/Google/Outlook calendars open."""
    event = get_event(event_id)
    if not can_see_inside(event):
        abort(404)

    def ics_time(value):
        return from_db(value).strftime("%Y%m%dT%H%M%S")

    def ics_text(value):
        # Notes typed in a browser end lines with \r\n; a bare \r left in would end the calendar line early.
        value = value.replace("\r\n", "\n").replace("\r", "\n")
        return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

    link = public_url("events.detail", event_id=event["id"])
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Sportive Circle UW//EN", "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        *ICS_TIMEZONE,
        "BEGIN:VEVENT",
        f"UID:event-{event['id']}@sportivecircle",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        f"SEQUENCE:{event['revision']}",  # calendar apps replace their copy when this goes up
        f"DTSTART;TZID=America/Los_Angeles:{ics_time(event['starts_at'])}",
        f"DTEND;TZID=America/Los_Angeles:{ics_time(event['ends_at'])}",
        f"SUMMARY:{ics_text(event_title(event))}",
        f"LOCATION:{ics_text(place_name(event))}",
        f"DESCRIPTION:{ics_text((event['note'] + chr(10) if event['note'] else '') + link)}",
        f"URL:{link}",
        f"STATUS:{'CANCELLED' if event['cancelled'] else 'CONFIRMED'}",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return Response("\r\n".join(ics_fold(line) for line in lines) + "\r\n", mimetype="text/calendar",
                    headers={"Content-Disposition": f"attachment; filename=sportive-circle-{event['id']}.ics"})


@bp.route("/events/<int:event_id>/reminder", methods=("POST",))
@login_required
def set_reminder(event_id):
    """Each player picks when their reminder email comes: 1 hour or 30 min before (a trip: the evening before), or none."""
    minutes = request.form.get("remind", type=int)
    if minutes not in remind_choices(get_event(event_id)["sport"]):
        abort(400)
    get_db().execute("UPDATE rsvps SET remind_minutes = ? WHERE event_id = ? AND user_id = ?",
                     (minutes, event_id, g.user["id"]))
    get_db().commit()
    return redirect(url_for("events.detail", event_id=event_id))


@bp.route("/events/<int:event_id>/ride", methods=("POST",))
@login_required
def set_ride(event_id):
    """Everyone going to a ski trip says how they're getting there: driving (with seats for others), need a ride,
    or meeting there."""
    event = get_event(event_id)
    ride, seats = read_ride(request.form, event["sport"])
    if not ride:
        abort(400)
    if not event["cancelled"] and not game_over(event):
        get_db().execute("UPDATE rsvps SET ride = ?, ride_seats = ? WHERE event_id = ? AND user_id = ?",
                         (ride, seats, event_id, g.user["id"]))
        get_db().commit()
    return redirect(url_for("events.detail", event_id=event_id, _anchor="ride"))


@bp.route("/events/<int:event_id>/leave", methods=("POST",))
@login_required
def leave(event_id):
    event = get_event(event_id)
    if event["host_id"] == g.user["id"]:
        flash("You're the host. Cancel the game instead.", "error")
    elif from_db(event["ends_at"]) < now_local():
        flash("This game is over, so it stays in your history.", "info")
    else:
        db = get_db()
        left = db.execute("DELETE FROM rsvps WHERE event_id = ? AND user_id = ?", (event_id, g.user["id"])).rowcount
        db.commit()
        flash("You left. Your spot is open again." if left else "You weren't going to this game.", "info")
    return redirect(url_for("events.detail", event_id=event_id))


@bp.route("/events/<int:event_id>/players/<int:user_id>/remove", methods=("POST",))
@login_required
def remove_player(event_id, user_id):
    """The host takes someone off their game (e.g. they don't fit who it's for). They get a notice."""
    event = get_event(event_id, host_only=True)
    if user_id in (g.user["id"], event["host_id"]) or from_db(event["ends_at"]) < now_local():
        abort(400)
    db = get_db()
    cur = db.execute("DELETE FROM rsvps WHERE event_id = ? AND user_id = ?", (event_id, user_id))
    if cur.rowcount:
        db.execute("INSERT OR REPLACE INTO removed_players (event_id, user_id, removed_at) VALUES (?, ?, ?)",
                   (event_id, user_id, to_db(now_local())))
        notify(user_id, "game_updates", f"{g.user['full_name'].split()[0]} took you off {event_title(event)}.",
               url_for("events.detail", event_id=event_id), key=f"removed:{event_id}")
    db.commit()
    flash("Removed from the game." if cur.rowcount else "They're not in this game.", "info")
    return redirect(url_for("events.detail", event_id=event_id))


# --------------------------------------------------------------- My events

@bp.route("/me/events")
@login_required
def my_events():
    now = {"now": to_db(now_local())}
    # On-hold club events stay here (marked On hold), so players can still find a game they're in.
    hosting = query_events(["e.host_id = :me", "e.cancelled = 0", "e.ends_at >= :now"], now, on_hold=True)
    going = query_events(
        ["e.host_id != :me", "e.ends_at >= :now",
         "EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me)"], now, on_hold=True)
    past = query_events(
        ["e.ends_at < :now", "e.cancelled = 0",
         "EXISTS (SELECT 1 FROM rsvps r WHERE r.event_id = e.id AND r.user_id = :me)"],
        now, order="e.starts_at DESC", limit=10, on_hold=True)
    return render_template("events/mine.html", hosting=hosting, going=going, past=past)
