"""Clubs: verified, active UW clubs only. Anyone can browse them; any Husky can join.

To keep out random or inactive clubs, officers *register* their club with proof (at least one of
its social accounts, like its Instagram) and an admin approves it before it goes public.
The registration form also captures what each club is actually like (tryouts? dues?
experience? gear?), so students know exactly what they're signing up for.
"""
import io
import json
import os
import logging
import re
import hmac
import secrets
import threading
from datetime import timedelta

from flask import Blueprint, Response, abort, current_app, flash, g, redirect, render_template, request, url_for
from werkzeug.datastructures import MultiDict

from .auth import login_required, safe_next
from .constants import LOCATIONS, SPORTS
from .db import get_db, user_sports
from .links import public_url
from .mail import compose, send_email
from .moderation import is_admin
from .notifications import mark_seen
from .phones import phone_from_form
from .photos import make_avatar
from .sms import text_user
from .textutil import fold, is_number, multi_line, one_line, social_handle
from .timeutil import fmt_when, from_db, now_local, to_db

bp = Blueprint("clubs", __name__)
log = logging.getLogger(__name__)

MAX_DESCRIPTION = 1000
MAX_POST = 1000
MIN_ACTIVE_MEMBERS = 5
MAX_PENDING_PER_PERSON = 3

# The choices on the registration form (and the "Quick facts" on a club's page).
CLUB_KINDS = {
    "rec_club": "UW Recreation Rec Club",
    "rso": "Registered Student Organization",
}
FOCUS = {"competitive": "Competitive", "recreational": "Recreational", "instructional": "Instructional (learn the sport)",
         "mixed": "A mix"}
JOINING = {"open": "Open: just show up", "tryouts": "Tryouts", "application": "Application"}
EXPERIENCE = {"none": "No experience needed", "some": "Some experience helps", "experienced": "Experienced players"}
WHO_CAN_JOIN = {"everyone": "Anyone", "women": "Women", "men": "Men", "nonbinary": "Nonbinary",  # in the form
                "other": "Other"}
# "Clubs to suggest" in a student's sports: which men's / women's clubs For you shows (no choice: neither).
CLUB_SHOW = {"men": "Men's + co-ed", "women": "Women's + co-ed", "all": "All"}
WHO_CAN_JOIN_LABELS = {**WHO_CAN_JOIN, "women_nb": "Women & nonbinary"}  # older clubs may still say this
# Optional social accounts: (label, emoji, rule to check it, how to turn it into a link)
SOCIALS = {
    "instagram": ("Instagram", "📸", r"[A-Za-z0-9._]{1,30}", "https://instagram.com/{}"),
    "tiktok": ("TikTok", "🎵", r"[A-Za-z0-9._]{2,24}", "https://www.tiktok.com/@{}"),
    "snapchat": ("Snapchat", "👻", r"[A-Za-z][A-Za-z0-9._-]{2,14}", "https://www.snapchat.com/add/{}"),
    "x_handle": ("X / Twitter", "𝕏", r"[A-Za-z0-9_]{1,15}", "https://x.com/{}"),
    "facebook": ("Facebook", "📘", r"https://(www\.|m\.)?(facebook|fb)\.com/\S{1,150}", "{}"),
    "youtube": ("YouTube", "▶️", r"https://(www\.|m\.)?(youtube\.com|youtu\.be)/\S{1,150}", "{}"),
    "discord": ("Discord", "💬", r"https://(discord\.gg|(www\.)?discord\.com/invite)/[A-Za-z0-9-]{2,40}/?", "{}"),
}
LINK_SOCIALS = ("facebook", "youtube", "discord")  # saved as full links, not usernames


def social_links(club, members=True):
    """[(label, emoji, url, shown text)] for the socials a club filled in. A Discord invite the club keeps for
    members is left out for everyone else (members=False)."""
    links = []
    for key, (label, emoji, _, link) in SOCIALS.items():
        value = club[key]
        if key == "discord" and club["discord_members_only"] and not members:
            continue
        if value:
            shown = value.replace("https://", "").replace("www.", "") if value.startswith("https://") else f"@{value}"
            links.append((label, emoji, link.format(value), shown))
    return links


UW_REC_LIST = "https://www.washington.edu/ima/rec-clubs/club-offerings/"  # one page listing all 42 Rec Clubs


def club_link_row(club, socials):
    """The one row of links under a club's description, most useful first: Instagram, the club's own website, its
    other socials, its HuskyLink or UW page, email. A link that goes where another one already does shows once, and
    UW Rec's page of every Rec Club (not about this club) only shows when a club has no other link."""
    def bare(url):
        return url.lower().split("://")[-1].removeprefix("www.").rstrip("/")

    def same(a, b):
        return bare(a) == bare(b)
    from .linkcheck import dead  # websites that were gone two days in a row (linkcheck.py)
    gone = dead([club["contact_url"], club["verification_url"]])
    instagram = [link for link in socials if link[0] == "Instagram"]
    rows = list(instagram)
    if club["contact_url"] and club["contact_url"] not in gone:
        rows.append(("Website", "🔗", club["contact_url"], club["contact_url"].split("://")[-1]))
    rows += [link for link in socials if link[0] != "Instagram"]
    page = club["verification_url"] if club["verification_url"] not in gone else ""
    if page and not any(same(page, url) for _, _, url, _ in rows):
        label = ("HuskyLink" if "huskylink.washington.edu" in page else "UW Rec" if "washington.edu/ima" in page
                 else "UW page")
        if not (same(page, UW_REC_LIST) and rows):
            rows.append((label, "🏛️", page, page.split("://")[-1]))
    if club["club_email"]:
        rows.append(("Email", "✉️", f"mailto:{club['club_email']}", club["club_email"]))
    return rows


# SQL for "how many confirmed members" (members + officers; followers and people waiting don't count).
# A member count only says something once a club has people here; "0 members" makes a real club look empty.
SHOW_MEMBERS_FROM = 5
MEMBER_COUNT = ("(SELECT COUNT(*) FROM club_members m WHERE m.club_id = c.id"
                " AND m.role IN ('member', 'officer')"
                " AND m.user_id NOT IN (SELECT id FROM users WHERE suspended = 1)) AS member_count")  # matches the roster

SHOW_ME = {"all": "All clubs", "men": "Men's & co-ed", "women": "Women's & co-ed"}  # the Clubs tab's "Show me"

CHOICES = {"club_kind": CLUB_KINDS, "focus": FOCUS, "joining": JOINING, "experience": EXPERIENCE,
           "who_can_join": WHO_CAN_JOIN_LABELS}


def get_club(club_id):
    club = get_db().execute(
        f"""SELECT c.*, {MEMBER_COUNT}
           FROM clubs c WHERE c.id = ?""", (club_id,)).fetchone()
    if club is None:
        abort(404)
    return club


def my_role(club_id):
    """'officer', 'member', or None (not in the club / logged out)."""
    if g.get("user") is None:
        return None
    row = get_db().execute("SELECT role FROM club_members WHERE club_id = ? AND user_id = ?",
                           (club_id, g.user["id"])).fetchone()
    return row["role"] if row else None


def is_owner(club):
    """The person who registered the club runs its officer list. If they're no longer an officer (left,
    deleted their account, or were suspended), any officer can, so a club is never stuck. Admins always can."""
    if g.get("user") is None:
        return False
    if is_admin():
        return True
    if my_role(club["id"]) != "officer":
        return False
    owner = club["created_by"]
    if owner == g.user["id"]:
        return True
    still_officer = get_db().execute(  # a suspended owner can't log in, so they don't count either
        """SELECT 1 FROM club_members m JOIN users u ON u.id = m.user_id
           WHERE m.club_id = ? AND m.user_id = ? AND m.role = 'officer' AND u.suspended = 0""",
        (club["id"], owner)).fetchone() if owner else None
    return still_officer is None


def can_see(club):
    """Approved clubs are public. Pending/rejected ones: only their officers and admins."""
    return club["status"] == "approved" or my_role(club["id"]) == "officer" or is_admin()


def poster_clubs(user_id):
    """Approved clubs this person can post as: the owner, and the officers the owner lets post (not every officer
    runs the club's socials)."""
    return get_db().execute(
        """SELECT c.id, c.name, c.sport FROM clubs c JOIN club_members m ON m.club_id = c.id
           WHERE m.user_id = ? AND m.role = 'officer' AND c.status = 'approved'
             AND (m.can_post = 1 OR c.created_by = m.user_id) ORDER BY fold(c.name)""",
        (user_id,)).fetchall()


def can_post_as(club_id, user_id):
    return any(club["id"] == club_id for club in poster_clubs(user_id))


def friends_in_club(club_id, me, limit=2):
    """(first names of a few friends who follow or are in the club, how many in all), for "Maya and 2 friends"."""
    rows = get_db().execute(
        """SELECT u.full_name FROM club_members m JOIN users u ON u.id = m.user_id
           WHERE m.club_id = ? AND m.role IN ('member', 'officer', 'follower') AND u.suspended = 0 AND u.id != ?
             AND EXISTS (SELECT 1 FROM friendships f WHERE f.status = 'accepted'
                         AND ((f.requester_id = ? AND f.addressee_id = u.id) OR (f.addressee_id = ? AND f.requester_id = u.id)))
           ORDER BY m.joined_at DESC""", (club_id, me, me, me)).fetchall()
    return [row["full_name"].split()[0] for row in rows[:limit]], len(rows)


def friends_line(club_id, me):
    """"Maya follows this club", "Maya and Sam are in this club", "Maya and 3 other friends …", or None."""
    names, count = friends_in_club(club_id, me)
    if not count:
        return None
    if count == 1:
        return f"Your friend {names[0]} is in this club"
    if count == 2:
        return f"Your friends {names[0]} and {names[1]} are in this club"
    return f"Your friends {names[0]} and {count - 1} others are in this club"


def officer_week(club_id):
    """This week for a club's officers: new followers, new join requests, people going to its events."""
    db = get_db()
    since = to_db(now_local() - timedelta(days=7))
    new_people = db.execute(
        """SELECT COUNT(*) FROM club_members m JOIN users u ON u.id = m.user_id
           WHERE m.club_id = ? AND m.joined_at >= ? AND m.role != 'officer' AND u.suspended = 0""",
        (club_id, since)).fetchone()[0]
    waiting = db.execute(
        """SELECT COUNT(*) FROM club_members m JOIN users u ON u.id = m.user_id
           WHERE m.club_id = ? AND m.role IN ('requested', 'tryout') AND u.suspended = 0""", (club_id,)).fetchone()[0]
    now = now_local()
    going = db.execute(
        """SELECT COUNT(DISTINCT r.user_id) FROM rsvps r JOIN events e ON e.id = r.event_id
           WHERE e.club_id = ? AND e.cancelled = 0 AND e.starts_at >= ? AND e.starts_at < ? AND r.user_id != e.host_id""",
        (club_id, to_db(now - timedelta(days=7)), to_db(now + timedelta(days=7)))).fetchone()[0]
    posts = db.execute("SELECT COUNT(*) FROM club_posts WHERE club_id = ? AND created_at >= ?",
                       (club_id, since)).fetchone()[0]
    return {"new_people": new_people, "waiting": waiting, "going": going, "posts": posts}


def clubs_of(user_id):
    """Verified clubs someone is a member or officer of (shown on their profile), officer roles first."""
    return get_db().execute(
        """SELECT c.id, c.name, c.sport, c.logo_updated, m.role FROM clubs c JOIN club_members m ON m.club_id = c.id
           WHERE m.user_id = ? AND m.role IN ('member', 'officer') AND c.status = 'approved'
           ORDER BY m.role = 'officer' DESC, fold(c.name)""", (user_id,)).fetchall()


def suggested_clubs(user_id, sports, limit=3):
    """Verified clubs for your sports that you haven't joined yet (for Home)."""
    if not sports:
        return []
    marks = ", ".join("?" for _ in sports)
    return get_db().execute(
        f"""SELECT c.*, {MEMBER_COUNT}
            FROM clubs c WHERE c.status = 'approved' AND c.sport IN ({marks})
              AND NOT EXISTS (SELECT 1 FROM club_members m WHERE m.club_id = c.id AND m.user_id = ?)
            ORDER BY member_count DESC LIMIT ?""", (*sports, user_id, limit)).fetchall()


def featured_clubs(limit=6):
    """Verified clubs for the landing page."""
    return get_db().execute(
        f"""SELECT c.*, {MEMBER_COUNT}
           FROM clubs c WHERE c.status = 'approved' ORDER BY member_count DESC, fold(c.name) LIMIT ?""", (limit,)).fetchall()


def read_club_form(form, club_id=None, phone_on_file=""):
    """Validate the registration/edit form. Returns (data, error, field): `field` is the input
    with the problem, so the step-by-step form can open right on it. `phone_on_file` is kept when an
    officer who can't see it (only admins and whoever registered the club can) leaves the phone box empty."""
    get = lambda key: form.get(key, "").strip()
    single = lambda key: one_line(form.get(key))  # names, emails, links: no line breaks
    data = {key: single(key) for key in ("name", "sport", "meets", "location", "contact_url", "club_kind",
                                         "officer_role", "focus", "joining", "experience",
                                         "who_can_join", "dues", "gear", "club_email", "join_question")}
    data.update({key: get(key) for key in ("description", "how_to_join")})
    for key in SOCIALS:
        value = get(key)
        data[key] = value if key in LINK_SOCIALS else social_handle(key, value)
    data["competes"] = 1 if form.get("competes") else 0
    data["schedule_visibility"] = form.get("schedule_visibility") if form.get("schedule_visibility") in SCHEDULE_SEEN_BY else "uw"
    data["discord_members_only"] = 1 if form.get("discord_members_only") else 0
    typed_phone = form.get("contact_phone", "").strip()
    data["contact_phone"] = (phone_from_form(form.get("contact_phone_country"), typed_phone) or ""
                             if typed_phone else phone_on_file)
    members = get("member_estimate")

    def problem(field, message):
        return None, message, field

    if not 3 <= len(data["name"]) <= 60:
        return problem("name", "Club name must be 3 to 60 characters.")
    if data["sport"] not in SPORTS:
        return problem("sport", "Please choose the club's main sport (pick Other if it's a mix).")
    for key, options in CHOICES.items():
        if data[key] not in options:
            return problem(key, "Please answer every question in the form.")
    # The HuskyLink / UW Recreation page isn't asked anymore (people put their website there and got stuck):
    # clubs are checked through their social accounts. Clubs that gave one earlier keep it.
    old = get_db().execute("SELECT verification_url FROM clubs WHERE id = ?", (club_id or 0,)).fetchone()
    data["verification_url"] = old["verification_url"] if old else ""
    if not 20 <= len(data["description"]) <= MAX_DESCRIPTION:
        return problem("description", f"Tell people about your club in 20 to {MAX_DESCRIPTION} characters.")
    # What students need to decide and show up, and a way to reach you. Dues (blank = free), what to bring and a
    # question for people joining are optional: fewer boxes, so clubs finish registering.
    required = {
        "meets": "when you practice or have events", "location": "where you meet",
        "how_to_join": "how new members get started",
        "club_email": "a club email (so students and our team can reach you)",
    }
    for key, label in required.items():
        if not data[key]:
            return problem(key, f"Please add {label}. Every answer helps people decide to join and reach you.")
    if len(data["join_question"]) > 150:
        return problem("join_question", "Keep your question for new members under 150 characters.")
    for key, limit, label in (("meets", 120, "When you practice / have events"), ("location", 120, "Where"), ("dues", 60, "Dues"),
                              ("gear", 120, "What to bring"), ("how_to_join", 500, "How to join")):
        if len(data[key]) > limit:
            return problem(key, f"Keep '{label}' under {limit} characters.")
    if not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,120}\.[a-z]{2,}", data["club_email"], re.I):
        return problem("club_email", "Please enter a valid club email.")
    for key, (label, _, rule, _) in SOCIALS.items():
        if data[key] and not re.fullmatch(rule, data[key]):
            example = {"facebook": "a link like https://facebook.com/yourclub",
                       "youtube": "a link like https://youtube.com/@yourclub",
                       "discord": "an invite link like https://discord.gg/abc123"}.get(key, "just the username, like @uwyourclub")
            return problem(key, f"That {label} doesn't look right. Use {example}.")
    # A social account or a website (or both): at least one is how we check the club is real.
    if not any(data[key] for key in SOCIALS) and not data["contact_url"]:
        return problem("instagram", "Add at least one of your club's social media accounts (like its Instagram) "
                       "or its website. That's how we check the club is real.")
    if data["contact_url"] and (not data["contact_url"].startswith("https://") or " " in data["contact_url"]
                                or len(data["contact_url"]) > 200):
        return problem("contact_url", "The website / Discord / GroupMe link must be a full https:// link.")
    if not data["contact_phone"]:
        return problem("contact_phone", "Add a phone number we can reach you at about this club (only our team "
                       "sees it). Pick the country, then the number.")
    if not 2 <= len(data["officer_role"]) <= 40:
        return problem("officer_role", "What's your role in the club? (e.g. President, Captain, Treasurer)")
    if not is_number(members) or int(members) < MIN_ACTIVE_MEMBERS:
        return problem("member_estimate", f"Sportive Circle is for active clubs with at least {MIN_ACTIVE_MEMBERS} members.")
    data["member_estimate"] = min(int(members), 5000)
    if not form.get("attest"):
        return problem("attest", "Please confirm you're a current officer and the club is active this quarter.")
    taken = get_db().execute("SELECT id FROM clubs WHERE name = ? COLLATE NOCASE AND id != ?",
                             (data["name"], club_id or 0)).fetchone()
    if taken:
        return problem("name", "A club with that name is already on Sportive Circle. Ask its officers to add you instead!")
    return data, None, None


FIELDS = ("name", "sport", "description", "meets", "location", "schedule_visibility", "contact_url", "club_kind", "verification_url",
          "officer_role", "member_estimate", "focus", "joining", "experience", "who_can_join", "dues", "gear",
          "competes", "how_to_join", "club_email", "instagram", "join_question", "tiktok", "snapchat", "x_handle",
          "facebook", "youtube", "discord", "discord_members_only", "contact_phone")


# ---------------------------------------------------------------- browse

@bp.route("/clubs")
def directory():
    """Open to everyone, even people without an account. Only verified clubs are listed."""
    from .events import IS_FULL_SQL  # imported here: events.py imports this module
    q = request.args.get("q", "").strip()[:100]
    sport = request.args.get("sport", "")
    mine = request.args.get("mine") == "1" and g.get("user") is not None
    my_sports = user_sports(g.user["id"]) if g.get("user") else []
    fits = request.args.get("fits") == "1" and bool(my_sports)  # clubs for the sports on your profile
    easy = request.args.getlist("easy")  # quick filters: beginner / free / no_tryouts
    # "Show me" is no longer on the page (one row of chips only), so it no longer sticks in the session:
    # an old link with ?show= still works for that one view.
    show = request.args.get("show") if request.args.get("show") in SHOW_ME else "all"
    where, params = [], {"me": g.user["id"] if g.get("user") else 0}
    if show == "men":
        where.append("c.who_can_join IN ('everyone', 'men')")
    elif show == "women":
        where.append("c.who_can_join IN ('everyone', 'women', 'women_nb')")
    if mine:  # my clubs, including ones still being reviewed (those only for their officers: others can't open them)
        where.append("EXISTS (SELECT 1 FROM club_members m WHERE m.club_id = c.id AND m.user_id = :me"
                     " AND (c.status = 'approved' OR m.role = 'officer')) AND c.status != 'denied'")  # denied: clutter
    else:
        where.append("c.status = 'approved'")
    for n, word in enumerate(fold(q).split()[:5]):  # every word, any order, accents and capitals ignored
        # The sport counts by the name people see ("Skiing", "Ultimate Frisbee"), not how it's stored.
        sports = [key for key, name in SPORTS.items() if word in fold(name)]
        by_sport = "".join(f" OR c.sport = :w{n}s{i}" for i in range(len(sports)))
        params.update({f"w{n}s{i}": key for i, key in enumerate(sports)})
        where.append(f"(fold(c.name || ' ' || c.description) LIKE :w{n} ESCAPE '\\'{by_sport})")
        params[f"w{n}"] = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    if sport in SPORTS:
        where.append("c.sport = :sport")
        params["sport"] = sport
    elif fits:
        where.append("c.sport IN (%s)" % ", ".join(f":fit{i}" for i in range(len(my_sports))))
        params.update({f"fit{i}": key for i, key in enumerate(my_sports)})
    if "beginner" in easy:
        where.append("c.experience = 'none'")
    if "free" in easy:
        where.append(FREE_DUES)
    if "no_tryouts" in easy:
        where.append("c.joining = 'open'")
    # "For you" first (your clubs, and clubs for your sports that you can join), then every other club A-Z.
    # Which men's or women's clubs count as "for you": from the gender on their profile, else the "Clubs to show
    # me" choice in their sports. Nobody's guessed: with neither, only clubs open to everyone are suggested.
    gender = (g.user["gender"] if g.get("user") else "") or ""
    show = (g.user["club_show"] if g.get("user") else "") or ""
    params.update({f"you{i}": key for i, key in enumerate(my_sports)})
    yours = " OR ".join([f"c.sport = :you{i}" for i in range(len(my_sports))]) or "0"
    group = {"woman": "women", "man": "men"}.get(gender, gender) if gender in ("woman", "man", "nonbinary") else \
        show if show in ("men", "women") else ""
    can_join = ("1" if show == "all" and not group else
                "c.who_can_join = 'everyone' OR c.who_can_join = :gender_group OR "
                "(c.who_can_join = 'women_nb' AND :gender_group IN ('women', 'nonbinary'))")
    params.update({"gender_group": group})
    clubs = get_db().execute(
        f"""SELECT c.*, {MEMBER_COUNT},
                   ((SELECT m.role FROM club_members m WHERE m.club_id = c.id AND m.user_id = :me) IS NOT NULL
                    OR (({yours}) AND ({can_join}))) AS for_you,
                   (SELECT m.role FROM club_members m WHERE m.club_id = c.id AND m.user_id = :me) AS my_status,
                   (SELECT COUNT(*) FROM club_members m JOIN users wu ON wu.id = m.user_id WHERE m.club_id = c.id
                                     AND m.role IN ('requested', 'tryout') AND wu.suspended = 0) AS waiting,
                   -- the games the club page shows anyone: not private ones (invite-only), not full ones
                   (SELECT COUNT(*) FROM events e WHERE e.club_id = c.id AND e.cancelled = 0
                                                   AND e.ends_at >= :now AND e.is_private = 0
                                                   AND NOT {IS_FULL_SQL}) AS upcoming
            FROM clubs c WHERE {" AND ".join(where)}
            ORDER BY for_you DESC, fold(c.name) LIMIT 300""",
        {**params, "now": to_db(now_local()), "hold_now": to_db(now_local())}).fetchall()
    return render_template("clubs/directory.html", clubs=clubs, q=q, sport=sport, mine=mine, easy=easy,
                           fits=fits, my_sports=my_sports, show_members_from=SHOW_MEMBERS_FROM,
                           show=show, show_me=SHOW_ME)


@bp.route("/clubs/<int:club_id>")
def view(club_id):
    """Open to everyone (once verified). Member names and event details need an account."""
    club = get_club(club_id)
    if not can_see(club):
        abort(404)
    db = get_db()
    posts = db.execute(
        """SELECT p.*, CASE WHEN u.suspended = 1 THEN NULL ELSE u.full_name END AS full_name  -- suspended: "An officer"
           FROM club_posts p LEFT JOIN users u ON u.id = p.author_id
           WHERE p.club_id = ? ORDER BY p.id DESC LIMIT 20""", (club_id,)).fetchall()
    members, requests = [], []
    role = my_role(club_id)
    if request.args.get("approved") and role == "officer" and club["status"] == "approved":
        flash(f"{club['name']} is verified! Every student can find it now.", "celebrate")  # confetti
    if g.get("user") is not None:
        members = roster(club_id)
    can_decide = role == "officer" or is_admin()  # admins too: a club whose only officer was suspended
    if can_decide:
        requests = db.execute(
            """SELECT u.id, u.full_name, u.avatar_updated, m.role, m.message, m.joined_at
               FROM club_members m JOIN users u ON u.id = m.user_id
               WHERE m.club_id = ? AND m.role IN ('requested', 'tryout') AND u.suspended = 0
               ORDER BY m.joined_at""", (club_id,)).fetchall()
    # Members and officers follow the club too (like any account's followers), and so do people waiting to join.
    followers = db.execute("SELECT COUNT(*) FROM club_members m JOIN users u ON u.id = m.user_id"
                           " WHERE m.club_id = ? AND u.suspended = 0", (club_id,)).fetchone()[0]
    from .events import SHOWN_UNLESS_FULL  # imported here: events.py imports this module
    # Members-only events are the club's business: outsiders see how many there are, not when or where.
    # Private ones are invite-only: officers see them here, everyone else through their invites.
    # (Filtered before the limit, so ten hidden events can't push the open ones off the page.)
    shown = {"club": club_id, "now": to_db(now_local()), "me": g.user["id"] if g.get("user") else 0,
             "hold_now": to_db(now_local()), "member": role in MEMBER_ROLES or is_admin(),
             "officer": role == "officer" or is_admin()}
    upcoming = f"e.club_id = :club AND e.cancelled = 0 AND e.ends_at >= :now AND {SHOWN_UNLESS_FULL}"
    events = db.execute(
        f"""SELECT e.id, e.title, e.sport, e.starts_at, e.location, e.members_only, e.is_private FROM events e
            WHERE {upcoming} AND (e.members_only = 0 OR :member) AND (e.is_private = 0 OR :officer)
            ORDER BY e.starts_at LIMIT 10""", shown).fetchall()
    members_only_hidden = 0 if shown["member"] else db.execute(
        f"SELECT COUNT(*) FROM events e WHERE {upcoming} AND e.members_only = 1", shown).fetchone()[0]
    me = g.user["id"] if g.get("user") else None
    feed_posts, feed_photos = [], {}
    if me and club["status"] == "approved":  # what the club posted to the feed (photos, video, 🔥, replies)
        from .posts import club_post_items  # (posts.py imports this module)
        feed_posts, feed_photos = club_post_items(club_id)
        for item in feed_posts:
            item["on_club_page"] = True
    return render_template("clubs/view.html", club=club, show_members_from=SHOW_MEMBERS_FROM, posts=posts, members=members, events=events,
                           schedule_visible=can_see_schedule(club, role), show_followers_from=SHOW_FOLLOWERS_FROM,
                           feed_posts=feed_posts, feed_photos=feed_photos, max_photos=10,
                           friends_line=friends_line(club_id, me) if me and role not in MEMBER_ROLES else None,
                           week=officer_week(club_id) if role == "officer" and club["status"] == "approved" else None,
                           members_only_hidden=members_only_hidden,
                           role=role, owner=is_owner(club), requests=requests, claim_status=my_claim(club_id),
                           my_claim_code=claim_code(club_id, g.user["id"]) if g.get("user") else "",
                           club_email_masked=masked_email(club["club_email"]) if club["club_email"] else "",
                           can_post=bool(me) and can_post_as(club_id, me), can_decide=can_decide, followers=followers, kinds=CLUB_KINDS, focus=FOCUS,
                           links=club_link_row(club, social_links(club, members=role in MEMBER_ROLES or is_admin())),
                           discord_hidden=bool(club["discord"] and club["discord_members_only"]
                                               and not (role in MEMBER_ROLES or is_admin())),
                           joining=JOINING,
                           experience=EXPERIENCE, who=WHO_CAN_JOIN_LABELS)


# ---------------------------------------------------- roster (officers)

def roster(club_id):
    """Members and officers, officers first. Emails are only shown to the club's officers (see the template)."""
    return get_db().execute(
        """SELECT u.id, u.full_name, u.email, u.grad_year, u.avatar_updated, m.role, m.joined_at
           FROM club_members m JOIN users u ON u.id = m.user_id
           WHERE m.club_id = ? AND m.role IN ('member', 'officer') AND u.suspended = 0  -- suspended: hidden everywhere
           ORDER BY m.role = 'officer' DESC, u.full_name""", (club_id,)).fetchall()


def spreadsheet_safe(text):
    """Excel and Google Sheets run a cell starting with = + - @ (or a tab/CR) as a formula, so a member named
    '=HYPERLINK(...)' could run one on the officer's computer. A leading ' makes it plain text."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@bp.route("/clubs/<int:club_id>/roster.csv")
@login_required
def roster_csv(club_id):
    """For officers: the member list as a spreadsheet (dues, waivers, the club's own group chat)."""
    import csv  # only needed here
    club = require_officer(club_id)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Name", "UW email", "Class of", "Role", "Joined"])
    for person in roster(club_id):
        writer.writerow([spreadsheet_safe(person["full_name"]), person["email"], person["grad_year"] or "",
                         person["role"].title(), person["joined_at"][:10]])
    import unicodedata  # only needed here
    plain = unicodedata.normalize("NFKD", club["name"]).encode("ascii", "ignore").decode()
    filename = re.sub(r"[^A-Za-z0-9]+", "-", plain).strip("-").lower() or "club"
    return Response(output.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}-roster.csv"})


# ---------------------------------------------------- logo

def require_officer(club_id):
    club = get_club(club_id)
    if my_role(club_id) != "officer":
        abort(403)
    return club


@bp.route("/clubs/<int:club_id>/logo")
def logo(club_id):
    club = get_club(club_id)
    row = get_db().execute("SELECT image FROM club_logos WHERE club_id = ?", (club_id,)).fetchone()
    if row is None or not can_see(club):
        abort(404)
    response = Response(row["image"], mimetype="image/jpeg")
    # The URL changes whenever the logo does (?v=...), so browsers can keep it.
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


@bp.route("/clubs/<int:club_id>/logo/edit", methods=("GET", "POST"))
@login_required
def edit_logo(club_id):
    """Officers add the club's real logo, so it looks like their club (not just a sport emoji)."""
    club = require_officer(club_id)
    if request.method == "POST":
        db = get_db()
        if request.form.get("remove"):
            db.execute("DELETE FROM club_logos WHERE club_id = ?", (club_id,))
            db.execute("UPDATE clubs SET logo_updated = NULL WHERE id = ?", (club_id,))
            db.commit()
            flash("Logo removed.", "info")
            return redirect(url_for("clubs.view", club_id=club_id))
        upload = request.files.get("logo")
        if upload is None or not upload.filename:
            flash("Choose an image first.", "error")
        else:
            try:
                image = make_avatar(upload.read())
            except ValueError as error:
                flash(str(error), "error")
            else:
                db.execute("INSERT OR REPLACE INTO club_logos (club_id, image) VALUES (?, ?)", (club_id, image))
                db.execute("UPDATE clubs SET logo_updated = ? WHERE id = ?",
                           (f"{now_local().strftime('%Y%m%d%H%M')}-{secrets.token_hex(3)}", club_id))
                db.commit()
                flash("Logo saved.", "success")
                return redirect(url_for("clubs.view", club_id=club_id))
    return render_template("clubs/logo.html", club=club)


# ---------------------------------------------------- share (link + QR code for flyers and the involvement fair)

def _taken_paths():
    """First parts of the site's own addresses (/feed, /clubs, /login...): a short link can't be one of them."""
    return {rule.rule.strip("/").split("/")[0].lower() for rule in current_app.url_map.iter_rules()}


def short_link(club):
    """The club's short link, sportivecircle.com/hrc: its initials (Husky Running Club → hrc), with a number when
    another club has them. Made the first time it's needed, then it never changes (it's on posters and in bios)."""
    db = get_db()
    slug = db.execute("SELECT slug FROM clubs WHERE id = ?", (club["id"],)).fetchone()["slug"]
    if not slug:
        words = re.findall(r"[a-z0-9]+", fold(club["name"]))
        base = "".join(word[0] for word in words) if len(words) > 1 else (words[0] if words else "club")
        base = base[:12] if len(base) >= 2 else (words[0] if words else "club")[:12]
        taken = _taken_paths()
        slug, n = base, 1
        while slug in taken or db.execute("SELECT 1 FROM clubs WHERE slug = ?", (slug,)).fetchone():
            n += 1
            slug = f"{base}{n}"
        db.execute("UPDATE clubs SET slug = ? WHERE id = ?", (slug, club["id"]))
        db.commit()
    return current_app.config["PUBLIC_URL"].rstrip("/") + "/" + slug


@bp.route("/<string:slug>")
def by_short_link(slug):
    """sportivecircle.com/hrc opens the club (the site's own pages always come first)."""
    club = get_db().execute("SELECT id FROM clubs WHERE slug = ? AND status = 'approved'", (slug.lower(),)).fetchone()
    if club is None:
        abort(404)
    return redirect(url_for("clubs.view", club_id=club["id"]))


@bp.route("/clubs/<int:club_id>/share")
def share(club_id):
    club = get_club(club_id)
    if club["status"] != "approved":
        abort(404)
    from .pages import VERBS  # (pages.py imports this module)
    return render_template("clubs/share.html", club=club, link=short_link(club),
                           headline=f"{VERBS.get(club['sport'], 'Play')} with {club['name']}")


@bp.route("/clubs/<int:club_id>/qr.svg")
def qr_code(club_id):
    """A QR code that opens the club's page: purple on white, ready to print on a flyer."""
    import segno  # only needed here
    club = get_club(club_id)
    if club["status"] != "approved":
        abort(404)
    code = segno.make(short_link(club), error="m")
    output = io.BytesIO()
    code.save(output, kind="svg", scale=8, dark="#4b2e83", light="#ffffff", border=2, xmldecl=False)
    response = Response(output.getvalue(), mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


# ---------------------------------------------------- register / edit

@bp.route("/clubs/new", methods=("GET", "POST"))
@login_required
def create():
    """Register an existing, active UW club. It goes public once an admin approves it."""
    form = request.form if request.method == "POST" else MultiDict(
        {"sport": request.args.get("sport", ""), "joining": "open", "experience": "none", "who_can_join": "everyone"})
    if request.method == "POST":
        pending = get_db().execute(
            """SELECT COUNT(*) FROM clubs c JOIN club_members m ON m.club_id = c.id
               WHERE m.user_id = ? AND m.role = 'officer' AND c.status = 'pending'""", (g.user["id"],)).fetchone()[0]
        data, error, error_field = read_club_form(form)
        if error is None and pending >= MAX_PENDING_PER_PERSON:
            error = "You already have clubs waiting for review. We'll get to them soon!"
        if error is None:
            db = get_db()
            now = to_db(now_local())
            cur = db.execute(
                f"INSERT INTO clubs ({', '.join(FIELDS)}, status, created_by, created_at) "
                f"VALUES ({', '.join(':' + f for f in FIELDS)}, 'pending', :me, :now)",
                {**data, "me": g.user["id"], "now": now})
            db.execute("INSERT INTO club_members (club_id, user_id, role, joined_at) VALUES (?, ?, 'officer', ?)",
                       (cur.lastrowid, g.user["id"], now))
            db.commit()
            flash("Thanks! We'll check it's a real UW club (usually within 2 days) and email you when it's live.",
                  "success")
            return redirect(url_for("clubs.view", club_id=cur.lastrowid))
        flash(error, "error")
    return _club_form_page(form, None, error_field if request.method == "POST" else None)


def _club_form_page(form, club, error_field, unchanged=False):
    return render_template("clubs/form.html", form=form, club=club, locations=LOCATIONS, kinds=CLUB_KINDS, schedule_seen_by=SCHEDULE_SEEN_BY,
                           focus=FOCUS, joining=JOINING, experience=EXPERIENCE, who=WHO_CAN_JOIN,
                           min_members=MIN_ACTIVE_MEMBERS, error_field=error_field, unchanged=unchanged,
                           owner=bool(club) and is_owner(club),
                           phone_hidden=bool(club) and not can_see_club_phone(club))


def can_see_club_phone(club):
    """The club's phone is for our team: admins, and the club's owner. Other officers can replace it."""
    return is_admin() or club["created_by"] == g.user["id"]


@bp.route("/clubs/<int:club_id>/edit", methods=("GET", "POST"))
@login_required
def edit(club_id):
    club = get_club(club_id)
    if my_role(club_id) != "officer":
        abort(403)
    if club["status"] == "denied":
        flash("This club request was denied, so it can't be changed or resent.", "error")
        return redirect(url_for("clubs.view", club_id=club_id))
    error_field = None
    if request.method == "POST":
        form = request.form
        data, error, error_field = read_club_form(form, club_id, phone_on_file=club["contact_phone"])
        if error is None and club["status"] == "rejected" and all(data[key] == club[key] for key in FIELDS):
            # Sent back with a note: resending it exactly as it was would just get the same answer.
            return _club_form_page(form, club, None, unchanged=True)
        if error is None:
            # Changing who the club *is* (or fixing a rejected one) sends it back for review.
            # Capitals and spaces don't count ("Uw tennis club" -> "UW Tennis Club" stays live).
            identity_changed = (_same_name(data["name"]) != _same_name(club["name"])
                                or data["club_kind"] != club["club_kind"])
            status = "pending" if identity_changed or club["status"] == "rejected" else club["status"]
            db = get_db()
            db.execute(f"UPDATE clubs SET {', '.join(f + ' = :' + f for f in FIELDS)}, status = :status,"
                       " review_note = CASE WHEN :was = 'rejected' THEN '' ELSE review_note END WHERE id = :id",
                       {**data, "status": status, "id": club_id, "was": club["status"]})
            db.commit()
            if status == "pending" and club["status"] == "approved":
                _tell_players_on_hold(club)
                db.commit()
            if status == "pending" and club["status"] != "pending":
                flash("Saved. The club's name or type changed, so we'll quickly check it again.", "info")
            else:
                flash("Club updated.", "success")
            return redirect(url_for("clubs.view", club_id=club_id))
        flash(error, "error")
    else:
        form = MultiDict({key: club[key] for key in FIELDS})
        form["member_estimate"] = club["member_estimate"] or ""  # a club just claimed: nobody said yet
        if not can_see_club_phone(club):
            form["contact_phone"] = ""
        form.setlist("competes", ["1"] if club["competes"] else [])
    return _club_form_page(form, club, error_field)


# ------------------------------------------------------------ membership

MEMBER_ROLES = ("member", "officer")
# Who can see a club's practice times and place (its choice; UW students by default)
SCHEDULE_SEEN_BY = {"uw": "UW students (logged in)", "members": "Members and followers",
                    "private": "Only members (people you approved)", "public": "Anyone"}
SHOW_FOLLOWERS_FROM = 10  # a club's follower count shows from 10: "4 followers" makes a club look empty


def can_see_schedule(club, role):
    """Whether the person looking may see when and where this club practices (FR-CLUB-53)."""
    seen_by = club["schedule_visibility"] if "schedule_visibility" in club.keys() else "uw"
    if seen_by == "public" or role == "officer" or is_admin():
        return True
    if seen_by == "private":  # lowkey clubs: only people the officers let in (anyone can follow a club)
        return role in ("member", "officer")
    if seen_by == "members":
        return role in ("member", "officer", "follower")
    return g.get("user") is not None

# SQL: officers who can still act (a suspended officer can't run the club, so they don't count toward "at least one").
ACTIVE_OFFICERS = """SELECT COUNT(*) FROM club_members m JOIN users u ON u.id = m.user_id
                     WHERE m.club_id = ? AND m.role = 'officer' AND u.suspended = 0"""
WAITING_ROLES = ("requested", "tryout")
# Dues officers typed that mean free: "Free", "Free!", "free (shirt optional)", "$0", "None", "No dues", blank.
# ("Free first quarter, then $40" has a price in it, so it isn't.)
# Only dues a club wrote down: blank means nobody said (a club listed from UW's pages, or officers who skipped it).
FREE_DUES = """(LOWER(TRIM(c.dues)) IN ('0', '$0', '0$', '$0.00', 'none', 'no', 'no dues', 'n/a', 'na')
               OR ((LOWER(TRIM(c.dues)) LIKE 'free%' OR LOWER(TRIM(c.dues)) LIKE 'no dues%')
                   AND c.dues NOT GLOB '*[1-9]*'))"""


def hand_club_games_to_the_club(user_id, club_id=None):
    """Club events belong to the club: when their host stops being an officer (steps down, leaves, is suspended
    or deletes their account), its upcoming events go to another active officer, the owner first, instead of
    being canceled or stuck with someone who can't run them. They stay in as a player and can leave like anyone.
    With no other active officer the events stay as they are. The caller commits."""
    other_officer = """SELECT m.user_id FROM club_members m JOIN users u ON u.id = m.user_id
                         JOIN clubs c ON c.id = m.club_id
                       WHERE m.club_id = events.club_id AND m.role = 'officer' AND m.user_id != :me
                         AND u.suspended = 0
                       ORDER BY m.user_id = c.created_by DESC, m.joined_at, m.user_id LIMIT 1"""
    get_db().execute(f"""UPDATE events SET host_id = ({other_officer})
                         WHERE host_id = :me AND club_id IS NOT NULL AND cancelled = 0 AND ends_at >= :now
                           AND (:club IS NULL OR club_id = :club) AND EXISTS ({other_officer})""",
                     {"me": user_id, "club": club_id, "now": to_db(now_local())})


def _same_name(name):
    """A club name compared without capitals or extra spaces."""
    return " ".join(name.split()).casefold()


def _dm(sender_id, recipient_id, body):
    """A direct message about club membership (officers and applicants can always talk)."""
    db = get_db()
    db.execute("INSERT INTO direct_messages (sender_id, recipient_id, body, created_at) VALUES (?, ?, ?, ?)",
               (sender_id, recipient_id, body, to_db(now_local())))


def _club_link(club_id):
    return public_url("clubs.view", club_id=club_id)


@bp.route("/clubs/<int:club_id>/follow", methods=("POST",))
@login_required
def follow(club_id):
    """⭐ Follow: see announcements and events without being a member."""
    club = get_club(club_id)
    if club["status"] != "approved":
        abort(404)
    db = get_db()
    cur = db.execute("INSERT OR IGNORE INTO club_members (club_id, user_id, role, joined_at) VALUES (?, ?, 'follower', ?)",
                     (club_id, g.user["id"], to_db(now_local())))
    db.commit()
    if cur.rowcount:
        flash(f"Following {club['name']}. Their updates show up in Clubs.", "success")
    back = request.form.get("next") or ""
    if back.startswith(("/feed", "/posts/")) and safe_next(back) == back:  # "+ Follow" on a feed card: stay there
        return redirect(back)
    return redirect(url_for("clubs.view", club_id=club_id))


@bp.route("/clubs/<int:club_id>/join", methods=("POST",))
@login_required
def join(club_id):
    """Ask to become a member. What happens depends on the club: tryouts, an application, or open.
    Either way, you're only a member once an officer confirms it."""
    club = get_club(club_id)
    if club["status"] != "approved":
        abort(404)
    if not club["claimed"]:  # nobody runs it here yet, so nobody could confirm them
        flash(f"{club['name']} isn't run on Sportive Circle yet. Follow it, and use its links to join for now.", "info")
        return redirect(url_for("clubs.view", club_id=club_id))
    role = my_role(club_id)
    if role in MEMBER_ROLES or role in WAITING_ROLES:
        return redirect(url_for("clubs.view", club_id=club_id))
    message = multi_line(request.form.get("message"))
    if len(message) > 500:
        flash("Please keep your answer under 500 characters.", "error")
        return redirect(url_for("clubs.view", club_id=club_id) + "#join")
    if club["join_question"] and club["joining"] == "application" and not message:
        flash("Answer the club's question first.", "error")
        return redirect(url_for("clubs.view", club_id=club_id) + "#join")
    new_role = "tryout" if club["joining"] == "tryouts" else "requested"
    db = get_db()
    db.execute("""INSERT INTO club_members (club_id, user_id, role, message, joined_at) VALUES (?, ?, ?, ?, ?)
                  ON CONFLICT(club_id, user_id) DO UPDATE SET role = excluded.role, message = excluded.message,
                                                          joined_at = excluded.joined_at""",
               (club_id, g.user["id"], new_role, message, to_db(now_local())))
    # Let the officers know there's someone new (once a day per person, so leaving and asking again isn't spam).
    emailed = db.execute("SELECT sent_at FROM club_join_emails WHERE club_id = ? AND user_id = ?",
                         (club_id, g.user["id"])).fetchone()
    officers = []
    if not emailed or from_db(emailed["sent_at"]) < now_local() - timedelta(days=1):
        db.execute("INSERT OR REPLACE INTO club_join_emails (club_id, user_id, sent_at) VALUES (?, ?, ?)",
                   (club_id, g.user["id"], to_db(now_local())))
        # Not to an officer who blocked them (or whom they blocked): blocking works both ways, here too.
        officers = db.execute("""SELECT u.id, u.email FROM club_members m JOIN users u ON u.id = m.user_id
                                 WHERE m.club_id = ? AND m.role = 'officer' AND u.suspended = 0
                                   AND NOT EXISTS (SELECT 1 FROM blocks b WHERE (b.blocker_id = u.id AND b.blocked_id = ?)
                                                                           OR (b.blocker_id = ? AND b.blocked_id = u.id))""",
                              (club_id, g.user["id"], g.user["id"])).fetchall()
    db.commit()
    what = "signed up for tryouts" if new_role == "tryout" else "wants to join"
    for officer in officers:
        text_user(officer["id"], f"{g.user['full_name']} {what} {club['name']}. Review: "
                                 f"{_club_link(club_id)}#requests")  # only if they turned texts on
        try:
            subject = f"{g.user['full_name']} {what} {club['name']}"
            answer = [f"Their answer to “{club['join_question']}”:", message] if message and club["join_question"] \
                else ([f"Their message: {message}"] if message else [])
            body, html = compose(subject, f"{g.user['full_name']} {what} {club['name']}", answer,
                                 after=["Confirm or decline them from your club's Members tab."],
                                 button=("Review requests", f"{_club_link(club_id)}#requests"),
                                 reason=f"You're getting this because you're an officer of {club['name']}.")
            send_email(officer["email"], subject, body, html=html)
        except Exception:  # email trouble shouldn't stop the request
            log.exception("Couldn't email officer %s about a join request", officer["email"])
    if new_role == "tryout":
        flash(f"You're signed up for {club['name']} tryouts. Next steps are below.", "celebrate")
    else:
        flash("Request sent. An officer will confirm you. Next steps are below.", "celebrate")
    return redirect(url_for("clubs.view", club_id=club_id) + ("#how-to-join" if club["how_to_join"] else ""))


@bp.route("/clubs/<int:club_id>/members/<int:user_id>/<decision>", methods=("POST",))
@login_required
def decide(club_id, user_id, decision):
    """Officers confirm or decline people waiting to join (and can remove members)."""
    club = get_club(club_id)
    # Admins too: a club whose only officer was suspended still has people waiting to be let in.
    if (my_role(club_id) != "officer" and not is_admin()) or decision not in ("approve", "decline", "remove"):
        abort(403)
    db = get_db()
    row = db.execute("SELECT role FROM club_members WHERE club_id = ? AND user_id = ?", (club_id, user_id)).fetchone()
    if row is None:
        abort(404)
    me = g.user["id"]
    same = "AND role = ?"  # only if nobody decided it in the meantime (two officers at once)
    if decision == "approve" and row["role"] in WAITING_ROLES:
        if not db.execute(f"UPDATE club_members SET role = 'member' WHERE club_id = ? AND user_id = ? {same}",
                          (club_id, user_id, row["role"])).rowcount:
            flash("Someone already decided this one.", "info")
            return redirect(url_for("clubs.view", club_id=club_id) + "#requests")
        made_it = "You made the team! " if row["role"] == "tryout" else ""
        _dm(me, user_id, f"{made_it}You're officially a member of {club['name']}. Welcome! "
                         f"{_club_link(club_id)}")
        flash("Confirmed. They're a member now.", "success")
    elif decision == "decline" and row["role"] in WAITING_ROLES:
        # They stay a follower, so they still see what the club is up to.
        if not db.execute(f"UPDATE club_members SET role = 'follower', message = '' WHERE club_id = ? AND user_id = ?"
                          f" {same}", (club_id, user_id, row["role"])).rowcount:
            flash("Someone already decided this one.", "info")
            return redirect(url_for("clubs.view", club_id=club_id) + "#requests")
        if row["role"] == "tryout":
            body = (f"Thanks so much for trying out for {club['name']}! We couldn't offer you a spot this time, "
                    "but we'd love to see you again next season. You're still following the club.")
        else:
            body = (f"Thanks for your interest in {club['name']}! We can't add you as a member right now, "
                    "but you're still following the club and we hope to see you around.")
        _dm(me, user_id, body)
        flash("Declined. They still follow the club.", "info")
    elif decision == "remove" and row["role"] == "member":
        db.execute("DELETE FROM club_members WHERE club_id = ? AND user_id = ?", (club_id, user_id))
        hand_club_games_to_the_club(user_id, club_id)
        _leave_members_only_games(club_id, user_id)
        flash("Removed from the club.", "info")
    db.commit()
    return redirect(url_for("clubs.view", club_id=club_id) + ("#requests" if decision != "remove" else "#members"))


def _leave_members_only_games(club_id, user_id):
    """Someone who's no longer a member isn't in the club's upcoming members-only games anymore either (and
    so stops seeing the spot, the players and the chat). Games they host stay; the caller commits."""
    db = get_db()
    upcoming = """SELECT id FROM events WHERE club_id = ? AND members_only = 1 AND cancelled = 0 AND ends_at >= ?
                  AND host_id != ?"""
    args = (club_id, to_db(now_local()), user_id)
    db.execute(f"DELETE FROM rsvps WHERE user_id = ? AND event_id IN ({upcoming})", (user_id, *args))
    db.execute(f"""UPDATE invites SET status = 'canceled' WHERE guest_id = ? AND status IN ('pending', 'requested')
                   AND event_id IN ({upcoming})""", (user_id, *args))


@bp.route("/clubs/<int:club_id>/withdraw", methods=("POST",))
@login_required
def withdraw(club_id):
    """The owner takes back a club request that isn't live yet (waiting or sent back) and nobody has joined.
    Without this, the only officer of a waiting club couldn't get rid of it ("make someone else an officer")."""
    club = get_club(club_id)
    if club["status"] not in ("pending", "rejected") or club["created_by"] != g.user["id"]:
        abort(403)
    db = get_db()
    if db.execute("SELECT 1 FROM club_members WHERE club_id = ? AND role != 'officer'", (club_id,)).fetchone():
        flash("People have already joined this club, so it can't be withdrawn. An admin can help.", "error")
        return redirect(url_for("clubs.view", club_id=club_id))
    db.execute("DELETE FROM clubs WHERE id = ? AND status IN ('pending', 'rejected')", (club_id,))
    db.commit()
    flash(f"Request for {club['name']} withdrawn.", "info")
    return redirect(url_for("clubs.directory"))


@bp.route("/clubs/<int:club_id>/leave", methods=("POST",))
@login_required
def leave(club_id):
    """Leave the club, cancel a request, or unfollow."""
    db = get_db()
    db.commit()
    db.execute("BEGIN IMMEDIATE")  # read who's officer/owner and leave in one go (no handover to someone leaving)
    role = my_role(club_id)
    officers = db.execute(ACTIVE_OFFICERS, (club_id,)).fetchone()[0]
    club = get_club(club_id)
    if role == "officer" and officers <= 1:
        flash("You're the only officer. Make someone else an officer before you leave.", "error")
    elif role == "officer" and club["created_by"] == g.user["id"]:
        flash("You're the owner. On Manage officers, make another officer the owner, then you can leave.", "error")
    elif role in ("requested", "tryout"):
        # Canceling a request goes back to following, the same as a decline (unfollowing is one more tap).
        db.execute("UPDATE club_members SET role = 'follower', message = '' WHERE club_id = ? AND user_id = ?",
                   (club_id, g.user["id"]))
        db.commit()
        flash(("Request canceled." if role == "requested" else "Tryout sign-up canceled.")
              + " You still follow the club.", "info")
    elif role == "follower":
        db.execute("DELETE FROM club_members WHERE club_id = ? AND user_id = ?", (club_id, g.user["id"]))
        db.commit()
        flash("Unfollowed.", "info")
    elif role is not None:
        # Leaving the club doesn't drop you from its followers (unfollowing is one more tap).
        db.execute("UPDATE club_members SET role = 'follower', message = '', can_post = 1"
                   " WHERE club_id = ? AND user_id = ?", (club_id, g.user["id"]))
        hand_club_games_to_the_club(g.user["id"], club_id)
        _leave_members_only_games(club_id, g.user["id"])
        db.commit()
        flash("You left the club. You still follow it.", "info")
    db.commit()
    return redirect(url_for("clubs.view", club_id=club_id))


@bp.route("/clubs/<int:club_id>/officers/<int:user_id>", methods=("POST",))
@login_required
def make_officer(club_id, user_id):
    if not is_owner(get_club(club_id)):
        abort(403)
    db = get_db()
    from .social import is_blocked_between  # social.py is loaded after this module
    if is_blocked_between(g.user["id"], user_id):  # blocking works both ways, here too
        flash("You can't make this person an officer.", "error")
        return redirect(url_for("clubs.view", club_id=club_id) + "#members")
    changed = db.execute("UPDATE club_members SET role = 'officer', can_post = 0"
                         " WHERE club_id = ? AND user_id = ? AND role = 'member'",
                         (club_id, user_id)).rowcount
    if changed:
        club = get_club(club_id)
        _dm(g.user["id"], user_id, f"You're now an officer of {club['name']}. You can edit the club, make club "
                                   f"events and confirm new members. {_club_link(club_id)}")
        flash("They're an officer now.", "success")
    else:
        flash("Only confirmed members can be made officers. They may have left the club.", "error")
    db.commit()
    return redirect(url_for("clubs.view", club_id=club_id) + "#members")


@bp.route("/clubs/<int:club_id>/officers", methods=("GET", "POST"))
@login_required
def officers(club_id):
    """The owner (who registered the club, or who it was handed to) adds officers by searching any Husky by name or
    UW NetID, takes officer rights away, and can hand ownership to another officer. Officers can edit the club,
    post updates, make club events and confirm members."""
    from .social import MAX_SEARCH_RESULTS, MIN_SEARCH_LENGTH, SEARCH_BEFORE_FILTERING, search_people  # loaded later
    club = get_club(club_id)
    if not is_owner(club):
        abort(403)
    db = get_db()
    if request.method == "POST":
        # One officer change at a time: two officers removing each other at once can't leave the club with none,
        # and a hand-over can't cross a removal.
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        club = get_club(club_id)
        if not is_owner(club):  # handed to someone else meanwhile
            db.rollback()
            abort(403)
        user_id = request.form.get("user", type=int)
        action = request.form.get("action")
        person = db.execute("SELECT id, full_name FROM users WHERE id = ? AND verified = 1 AND suspended = 0",
                            (user_id,)).fetchone()
        if person is None:
            db.rollback()
            abort(404)
        first = person["full_name"].split()[0]
        from .social import is_blocked_between  # social.py is loaded after this module
        if action == "add" and is_blocked_between(g.user["id"], user_id):
            flash("You can't add this person.", "error")
        elif action == "add":
            db.execute("""INSERT INTO club_members (club_id, user_id, role, joined_at, can_post)
                          VALUES (?, ?, 'officer', ?, 0)
                          ON CONFLICT(club_id, user_id) DO UPDATE SET role = 'officer', can_post = 0""",
                       (club_id, user_id, to_db(now_local())))
            if user_id != g.user["id"]:
                _dm(g.user["id"], user_id, f"You're now an officer of {club['name']}. You can edit the club, make "
                                           f"club events and confirm new members. {_club_link(club_id)}")
            flash(f"{first} is an officer now.", "success")
        elif action in ("posting_on", "posting_off"):
            # The owner picks who posts as the club (whoever runs its socials); the owner always can.
            on = action == "posting_on"
            if db.execute("UPDATE club_members SET can_post = ? WHERE club_id = ? AND user_id = ? AND role = 'officer'",
                          (1 if on else 0, club_id, user_id)).rowcount:
                if on and user_id != g.user["id"]:
                    _dm(g.user["id"], user_id, f"You can post as {club['name']} now: in the feed (Post as) or on "
                                               f"the club's page. {_club_link(club_id)}")
                flash(f"{first} can post as the club now." if on else f"{first} can't post as the club anymore.",
                      "success")
            else:
                flash(f"{first} isn't an officer.", "error")
        elif action == "owner":
            # Hand the club over: they must already be an officer. The old owner stays an officer.
            is_officer = db.execute("SELECT 1 FROM club_members WHERE club_id = ? AND user_id = ? AND role = 'officer'",
                                    (club_id, user_id)).fetchone()
            if not is_officer:
                flash("Make them an officer first, then you can make them the owner.", "error")
            elif user_id != club["created_by"]:
                if not db.execute("""UPDATE clubs SET created_by = ? WHERE id = ? AND created_by IS ?
                                     AND EXISTS (SELECT 1 FROM club_members WHERE club_id = ? AND user_id = ?
                                                 AND role = 'officer')""",
                                  (user_id, club_id, club["created_by"], club_id, user_id)).rowcount:
                    # handed to someone else meanwhile, or they just left / stopped being an officer
                    db.rollback()
                    flash("That didn't go through: the club changed hands or they're no longer an officer.", "error")
                    return redirect(url_for("clubs.view", club_id=club_id))
                _dm(g.user["id"], user_id, f"You're now the owner of {club['name']}. You can add or remove officers "
                                           f"and hand the club to someone else later. {_club_link(club_id)}")
                db.commit()
                flash(f"{first} is the owner now. You're still an officer.", "success")
                return redirect(url_for("clubs.view", club_id=club_id))
            else:
                flash("You're already the owner.", "info")
        elif action == "remove":
            if user_id == club["created_by"]:
                flash("The owner stays an officer. To step down, make another officer the owner first.", "error")
            else:
                count = db.execute(ACTIVE_OFFICERS, (club_id,)).fetchone()[0]
                is_officer = db.execute("SELECT 1 FROM club_members WHERE club_id = ? AND user_id = ? "
                                        "AND role = 'officer'", (club_id, user_id)).fetchone()
                if not is_officer:
                    flash(f"{first} isn't an officer.", "error")
                elif count <= 1:
                    flash("A club needs at least one officer. Add another officer first.", "error")
                else:
                    db.execute("UPDATE club_members SET role = 'member' WHERE club_id = ? AND user_id = ? "
                               "AND role = 'officer'", (club_id, user_id))
                    hand_club_games_to_the_club(user_id, club_id)
                    flash(f"{first} is a member now, not an officer.", "success")
        db.commit()
        return redirect(url_for("clubs.officers", club_id=club_id))
    current = db.execute(
        """SELECT u.id, u.full_name, u.avatar_updated, u.email, m.can_post FROM club_members m
           JOIN users u ON u.id = m.user_id
           WHERE m.club_id = ? AND m.role = 'officer' ORDER BY u.id = ? DESC, fold(u.full_name)""",
        (club_id, club["created_by"] or 0)).fetchall()
    q = one_line(request.args.get("q", ""))[:60]
    officer_ids = {o["id"] for o in current}
    results = [p for p in search_people(g.user["id"], q, limit=SEARCH_BEFORE_FILTERING)
               if p["id"] not in officer_ids][:MAX_SEARCH_RESULTS] if q else []
    return render_template("clubs/officers.html", club=club, officers=current, q=q, results=results,
                           min_search=MIN_SEARCH_LENGTH)


# --------------------------------------------------------- updates feed

@bp.route("/clubs/feed")
@login_required
def all_posts():
    """All clubs: what every verified club posts (their posts, updates and events), newest first. The Clubs tab
    opens here; My clubs is the same for just your clubs, and Find a club is the list."""
    return redirect(url_for("posts.feed", show="clubs"))  # the feed's clubs menu does this now


@bp.route("/clubs/updates", methods=("GET", "POST"))
@login_required
def updates():
    """My clubs: the clubs you're in or follow, what's coming up in them, and their posts. Officers post here too.
    The fuller it is, the more joining clubs is worth it, so with no clubs it suggests some."""
    me = g.user["id"]
    db = get_db()
    my_officer_clubs = poster_clubs(me)  # the clubs I can post as
    if request.method == "POST":
        club_id = request.form.get("club", type=int)
        body = multi_line(request.form.get("body"))
        if club_id not in {club["id"] for club in my_officer_clubs}:
            abort(403)
        if not body or len(body) > MAX_POST:
            flash(f"Updates must be 1 to {MAX_POST} characters.", "error")
        else:
            db.execute("INSERT INTO club_posts (club_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
                       (club_id, me, body, to_db(now_local())))
            db.commit()
            flash("Posted. Your followers will see it.", "success")
        return redirect(url_for("clubs.updates"))
    from .posts import MAX_PHOTOS, my_clubs_items  # (posts.py imports this module)
    items, photos = my_clubs_items()
    following = db.execute("SELECT COUNT(*) FROM club_members WHERE user_id = ?", (me,)).fetchone()[0]
    my_clubs = db.execute(
        """SELECT c.id, c.name, c.sport, c.logo_updated, m.role,
                  CASE WHEN m.role = 'officer' THEN (
                    SELECT COUNT(*) FROM club_members w JOIN users wu ON wu.id = w.user_id
                    WHERE w.club_id = c.id AND w.role IN ('requested', 'tryout') AND wu.suspended = 0) END AS waiting
           FROM clubs c JOIN club_members m ON m.club_id = c.id
           WHERE m.user_id = ? AND c.status = 'approved'
           ORDER BY m.role = 'officer' DESC, m.role = 'member' DESC, fold(c.name)""", (me,)).fetchall()
    from .events import MEMBERS_ONLY_FOR_MEMBERS, SHOWN_UNLESS_FULL, query_events  # events.py imports this module
    coming_up = query_events(
        ["e.club_id IS NOT NULL", "e.cancelled = 0", "e.ends_at >= :now", "e.is_private = 0", MEMBERS_ONLY_FOR_MEMBERS,
         SHOWN_UNLESS_FULL, "EXISTS (SELECT 1 FROM club_members m WHERE m.club_id = e.club_id AND m.user_id = :me)"],
        {"now": to_db(now_local())}, limit=6)
    mark_seen("club_updates")
    return render_template("clubs/updates.html", items=items, photos=photos, max_photos=MAX_PHOTOS,
                           my_officer_clubs=my_officer_clubs,
                           following=following, my_clubs=my_clubs, coming_up=coming_up,
                           suggestions=[] if following else suggested_clubs(me, user_sports(me), limit=6))


# --------------------------------------------------------- announcements

@bp.route("/clubs/<int:club_id>/posts", methods=("POST",))
@login_required
def post(club_id):
    club = get_club(club_id)
    if not can_post_as(club_id, g.user["id"]) or club["status"] != "approved":
        abort(403)
    body = multi_line(request.form.get("body"))
    if not body or len(body) > MAX_POST:
        flash(f"Announcements must be 1 to {MAX_POST} characters.", "error")
    else:
        db = get_db()
        db.execute("INSERT INTO club_posts (club_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
                   (club_id, g.user["id"], body, to_db(now_local())))
        db.commit()
        flash("Posted.", "success")
    return redirect(url_for("clubs.view", club_id=club_id) + "#announcements")


@bp.route("/clubs/<int:club_id>/posts/<int:post_id>/delete", methods=("POST",))
@login_required
def delete_post(club_id, post_id):
    if my_role(club_id) != "officer":
        abort(403)
    db = get_db()
    db.execute("DELETE FROM club_posts WHERE id = ? AND club_id = ?", (post_id, club_id))
    db.commit()
    return redirect(url_for("clubs.view", club_id=club_id) + "#announcements")


# --------------------------------------------------------- admin review

def pending_club_count():
    if not is_admin():
        return 0
    return get_db().execute("SELECT (SELECT COUNT(*) FROM clubs WHERE status = 'pending')"
                            " + (SELECT COUNT(*) FROM club_claims k JOIN users u ON u.id = k.user_id"
                            "    WHERE k.status = 'pending' AND k.email_code = '' AND u.suspended = 0)").fetchone()[0]


def public_url_for(path):
    """A path from the app ("/clubs/3") as a full link for a text message."""
    return current_app.config["PUBLIC_URL"].rstrip("/") + path if path.startswith("/") else path


def _tell_players_on_hold(club):
    """A club went back to review, so its upcoming events are on hold: tell everyone going (in their bell)."""
    from .notifications import notify  # imported here: notifications.py is loaded after this module
    # One notice per person (a weekly practice is 12 games: not 12 identical notices), about their next one.
    rows = get_db().execute(
        """SELECT r.user_id, e.id, e.title, MIN(e.starts_at) AS starts_at, COUNT(*) AS games
           FROM rsvps r JOIN events e ON e.id = r.event_id
           WHERE e.club_id = ? AND e.cancelled = 0 AND e.ends_at >= ? GROUP BY r.user_id""",
        (club["id"], to_db(now_local()))).fetchall()
    for row in rows:
        what = (f"{row['title']} ({fmt_when(row['starts_at'])})" if row["games"] == 1
                else f"Your {row['games']} {club['name']} events")
        verb = "is" if row["games"] == 1 else "are"
        notify(row["user_id"], "game_updates",
               f"{what} {verb} on hold while {club['name']} is checked again. You're still in "
               f"{'it' if row['games'] == 1 else 'them'}.",
               url_for("events.detail", event_id=row["id"]), key=f"on_hold:{club['id']}")


def _notify_officers(club, subject, heading, lines, button, notice):
    """Email every officer, and put `notice` (text, link) in their bell too: not everyone checks email."""
    from .notifications import notify  # imported here: notifications.py is loaded after this module
    body, html = compose(subject, heading, lines, button=button,
                         reason=f"You're getting this because you're an officer of {club['name']}.")
    officers = get_db().execute(
        """SELECT u.id, u.email FROM club_members m JOIN users u ON u.id = m.user_id
           WHERE m.club_id = ? AND m.role = 'officer' AND u.suspended = 0""", (club["id"],)).fetchall()
    for row in officers:
        notify(row["id"], "club_review", notice[0], notice[1], key=f"club_review:{club['id']}")
    get_db().commit()
    for row in officers:
        text_user(row["id"], f"{notice[0]} {public_url_for(notice[1])}")  # only if they turned texts on
        try:
            send_email(row["email"], subject, body, html=html)
        except Exception:  # email trouble shouldn't block the review
            log.exception("Couldn't email officer %s", row["email"])


# ---------------------------------------------------- claiming a listed club

CLAIM_CODE_TRIES = 5
# Codes emailed to a club's own address in a day: from one person, and from everyone together. Without a limit anyone
# could fill a real club's inbox, or keep asking for new codes to get 5 more guesses each time.
CLAIM_EMAILS_PER_PERSON, CLAIM_EMAILS_PER_CLUB = 3, 6
CLAIM_EMAIL_WAIT = timedelta(minutes=1)  # a double tap doesn't send a second code (which would undo the first)


def claim_code(club_id, user_id):
    """The code an officer posts on the club's Instagram or Discord to show they run it, like "SC-4821". The same
    for them every time (so they can post it before sending the claim), different for everyone else."""
    digest = hmac.new(current_app.config["SECRET_KEY"].encode(), f"claim:{club_id}:{user_id}".encode(), "sha256")
    return f"SC-{int(digest.hexdigest()[:8], 16) % 10000:04d}"


def masked_email(email):
    name, _, domain = email.partition("@")
    return f"{name[:2]}{'•' * max(len(name) - 2, 1)}@{domain}"


@bp.route("/clubs/<int:club_id>/claim", methods=("POST",))
@login_required
def claim(club_id):
    """"This is my club": an officer proves they run a club the app listed from UW's public info. Two ways:
    - the club's own email (from its public page): we email it a code; typing it back makes them the owner at once.
    - the club's Instagram or Discord: they post their code (claim_code) there and say where; an admin opens the
      club's account from Admin → Club requests, sees the code, and approves."""
    club = get_club(club_id)
    if club["status"] != "approved" or club["claimed"]:
        abort(404)
    how = request.form.get("how", "post")
    role, proof = one_line(request.form.get("role"))[:60], multi_line(request.form.get("proof"))[:500]
    back = redirect(url_for("clubs.view", club_id=club_id, claim=1) + "#join")
    if not role:
        flash("Say what your role in the club is, e.g. President.", "error")
        return back
    if how == "email" and not club["club_email"]:
        how = "post"
    db, me, now = get_db(), g.user["id"], now_local()
    if how == "email":
        db.commit()
        db.execute("BEGIN IMMEDIATE")  # count the codes sent and save this one in one go
    before = db.execute("SELECT * FROM club_claims WHERE club_id = ? AND user_id = ?", (club_id, me)).fetchone()
    if how == "email":
        day_ago = to_db(now - timedelta(days=1))
        if before and before["status"] == "pending" and before["email_code"] and before["email_sent_at"] \
                and before["email_tries"] < CLAIM_CODE_TRIES and from_db(before["email_sent_at"]) > now - CLAIM_EMAIL_WAIT:
            db.rollback()
            flash("We just emailed a code to the club. Give it a minute to arrive.", "info")
            return back
        mine = before["email_sends"] if before and (before["email_sent_at"] or "") > day_ago else 0
        everyones = db.execute("SELECT COALESCE(SUM(email_sends), 0) FROM club_claims WHERE club_id = ?"
                               " AND email_sent_at > ?", (club_id, day_ago)).fetchone()[0]
        if mine >= CLAIM_EMAILS_PER_PERSON or everyones >= CLAIM_EMAILS_PER_CLUB:
            db.rollback()
            flash("The club's email got enough codes for today. Try again tomorrow, or use Instagram or Discord "
                  "instead.", "error")
            return back
    if how == "post" and not proof:
        flash(f"Post your code {claim_code(club_id, g.user['id'])} on the club's Instagram or Discord first, "
              "then say where you posted it.", "error")
        return back
    email_code = f"{secrets.randbelow(10 ** 6):06d}" if how == "email" else ""
    db.execute("""INSERT INTO club_claims (club_id, user_id, role, proof, created_at, email_code, email_tries)
                  VALUES (?, ?, ?, ?, ?, ?, 0)
                  ON CONFLICT(club_id, user_id) DO UPDATE SET role = excluded.role, proof = excluded.proof,
                      status = 'pending', created_at = excluded.created_at, email_code = excluded.email_code,
                      email_tries = 0""",
               (club_id, g.user["id"], role, proof if how == "post" else "Checking by the club's email",
                to_db(now_local()), email_code))
    if how == "email":
        db.execute("UPDATE club_claims SET email_sends = ?, email_sent_at = ? WHERE club_id = ? AND user_id = ?",
                   (mine + 1, to_db(now), club_id, me))
    db.commit()
    if how == "email":
        subject = f"{email_code} is the code to run {club['name']} on Sportive Circle"
        body, html = compose(subject, f"Is {g.user['full_name']} one of your officers?",
                             [f"{g.user['full_name']} ({g.user['email']}) says they're {role} of {club['name']} and wants to "
                              "run its page on Sportive Circle. If that's right, give them this code:"],
                             code=email_code,
                             reason="You're getting this because this address is listed as the club's email. "
                                    "If you don't know them, ignore this email: nothing happens without the code.")
        try:
            send_email(club["club_email"], subject, body, html=html)
        except Exception:
            log.exception("Couldn't email a claim code for club %s", club_id)
            # No code went out, so the page mustn't ask for one: their claim goes back to how it was.
            if before is None:
                db.execute("DELETE FROM club_claims WHERE club_id = ? AND user_id = ? AND email_code = ?",
                           (club_id, me, email_code))
            else:
                db.execute(f"""UPDATE club_claims SET {', '.join(f'{key} = :{key}' for key in before.keys())}
                               WHERE id = :id AND email_code = :sent""", {**dict(before), "sent": email_code})
            db.commit()
            flash("We couldn't send the email. Try again, or use Instagram or Discord instead.", "error")
            return back
        flash(f"We emailed a code to {masked_email(club['club_email'])}, the club's address. Ask whoever reads it "
              "for the code and type it below.", "success")
        return back
    flash(f"Thanks! We'll check {club['name']}'s account for {claim_code(club_id, g.user['id'])} (usually within "
          "2 days) and let you know.", "success")
    return redirect(url_for("clubs.view", club_id=club_id))


@bp.route("/clubs/<int:club_id>/claim/code", methods=("POST",))
@login_required
def claim_with_code(club_id):
    """The code from the club's own email: right, and they run the club now."""
    club = get_club(club_id)
    db = get_db()
    row = db.execute("SELECT * FROM club_claims WHERE club_id = ? AND user_id = ? AND status = 'pending'"
                     " AND email_code != ''", (club_id, g.user["id"])).fetchone()
    if row is None or club["claimed"]:
        abort(404)
    typed = "".join(ch for ch in request.form.get("code", "") if ch in "0123456789")
    if not typed:
        flash("Type the 6-digit code from the club's email.", "error")  # not a wrong guess
    # Use up a try in one statement: guesses sent at the same moment can't all slip past the limit.
    elif not db.execute("UPDATE club_claims SET email_tries = email_tries + 1 WHERE id = ? AND email_code = ?"
                        " AND email_tries < ?", (row["id"], row["email_code"], CLAIM_CODE_TRIES)).rowcount:
        db.rollback()
        flash("Too many wrong codes. Send a new one, or use Instagram or Discord instead.", "error")
    elif secrets.compare_digest(typed, row["email_code"]):
        if not approve_claim(row, club):
            flash(SOMEONE_ELSE_RUNS_IT.format(club["name"]), "info")
            return redirect(url_for("clubs.view", club_id=club_id))
        flash(f"You run {club['name']} on Sportive Circle now! It has the verified badge.", "celebrate")
        return redirect(url_for("clubs.view", club_id=club_id))
    else:
        db.commit()
        flash("That code isn't right. Check the club's email and try again.", "error")
    return redirect(url_for("clubs.view", club_id=club_id, claim=1) + "#join")


def my_claim(club_id):
    """This person's request to run the club: {status, by_email, role}, or None."""
    if g.get("user") is None:
        return None
    row = get_db().execute("SELECT status, email_code, role FROM club_claims WHERE club_id = ? AND user_id = ?",
                           (club_id, g.user["id"])).fetchone()
    return {"status": row["status"], "by_email": bool(row["email_code"]),
            "role": row["role"]} if row else None


SOMEONE_ELSE_RUNS_IT = "Another officer now runs {} on Sportive Circle. Ask them to add you in Manage officers."


def approve_claim(claim_row, club):
    """They own the club now (officer, can post as it) and it gets the verified badge; other claims are closed.
    False if someone else's claim went through first (two codes typed at the same moment)."""
    from .notifications import notify  # imported here: notifications.py is loaded after this module
    db, link = get_db(), url_for("clubs.view", club_id=club["id"])
    # The role they gave is filled in on Edit club, so they aren't asked twice.
    if not db.execute("""UPDATE clubs SET claimed = 1, created_by = ?,
                             officer_role = CASE WHEN officer_role = '' THEN ? ELSE officer_role END
                         WHERE id = ? AND claimed = 0""",
                      (claim_row["user_id"], claim_row["role"][:40], club["id"])).rowcount:
        db.rollback()
        return False
    db.execute("""INSERT INTO club_members (club_id, user_id, role, joined_at, can_post) VALUES (?, ?, 'officer', ?, 1)
                  ON CONFLICT(club_id, user_id) DO UPDATE SET role = 'officer', can_post = 1""",
               (club["id"], claim_row["user_id"], to_db(now_local())))
    db.execute("UPDATE club_claims SET status = 'approved' WHERE id = ?", (claim_row["id"],))
    for other in db.execute("SELECT user_id FROM club_claims WHERE club_id = ? AND status = 'pending' AND id != ?",
                            (club["id"], claim_row["id"])).fetchall():
        notify(other["user_id"], "club_review", SOMEONE_ELSE_RUNS_IT.format(club["name"]), link)
    db.execute("UPDATE club_claims SET status = 'denied' WHERE club_id = ? AND status = 'pending'", (club["id"],))
    notify(claim_row["user_id"], "club_review",
           f"You run {club['name']} on Sportive Circle now! It has the verified badge, and you can post as the club.",
           link)
    # An automatic post for the feed (students' own posts are paused; this kind isn't): "X just claimed their page"
    if not db.execute("SELECT 1 FROM club_posts WHERE club_id = ? AND body LIKE '✅ %'", (club["id"],)).fetchone():
        db.execute("INSERT INTO club_posts (club_id, author_id, body, created_at) VALUES (?, NULL, ?, ?)",
                   (club["id"], f"✅ {club['name']} just claimed their page.", to_db(now_local())))
    db.commit()
    return True


@bp.route("/admin/claims/<int:claim_id>/<decision>", methods=("POST",))
@login_required
def review_claim(claim_id, decision):
    """Approve: they own the club now (officer, can post as it) and it gets the verified badge. Other people's
    claims on it are closed. Deny: they're told, and can try again with better proof."""
    if not is_admin() or decision not in ("approve", "deny"):
        abort(404)
    from .notifications import notify  # imported here: notifications.py is loaded after this module
    db = get_db()
    claim_row = db.execute("SELECT * FROM club_claims WHERE id = ?", (claim_id,)).fetchone()
    if claim_row is None:
        abort(404)
    club = get_club(claim_row["club_id"])
    back = redirect(url_for("clubs.review_queue"))
    if claim_row["status"] != "pending" or club["claimed"]:
        flash("That claim was already decided.", "info")
        return back
    link = url_for("clubs.view", club_id=club["id"])
    if decision == "deny":
        db.execute("UPDATE club_claims SET status = 'denied' WHERE id = ?", (claim_id,))
        notify(claim_row["user_id"], "club_review",
               f"We couldn't confirm you're an officer of {club['name']}. Put your code where we can see it, "
               "then claim it again.", link)
        db.commit()
        flash(f"Denied the claim on {club['name']}.", "info")
        return back
    if not approve_claim(claim_row, club):
        flash("That claim was already decided.", "info")
        return back
    flash(f"{claim_row['role']} is now running {club['name']}. It's verified.", "success")
    return back


# ---------------------------------------------------- UW Rec Clubs, listed before any officer signs up

UW_REC_CLUBS = os.path.join(os.path.dirname(__file__), "data", "uw_rec_clubs.json")  # tools/fetch_rec_clubs.py
CLUB_LINKS_BY_HAND = os.path.join(os.path.dirname(__file__), "data", "club_links_by_hand.json")
HAND_LINK_KEYS = ("instagram", "website", "facebook", "discord", "x_handle", "club_email")
CLUB_SOURCES = {"uw_rec": "UW Rec", "huskylink": "HuskyLink"}


def uw_rec_clubs(listing=None):
    """Every UW sports club on UW Rec's page and HuskyLink (name, sport, description, links), each with the club
    already on the app that matches it (same name, Instagram or HuskyLink group), or None. Without a listing: the
    copy saved in data/uw_rec_clubs.json."""
    if listing is None:
        with open(UW_REC_CLUBS, encoding="utf-8") as file:
            listing = json.load(file)
    with open(CLUB_LINKS_BY_HAND, encoding="utf-8") as file:
        by_hand = json.load(file)["clubs"]
    for club in listing["clubs"]:  # links a person checked win over what UW's pages say
        for key, value in by_hand.get(club["name"], {}).items():
            if key in HAND_LINK_KEYS and isinstance(value, str):
                club[key] = value.strip().lstrip("@") if key == "instagram" else value.strip()
    ours = get_db().execute("SELECT id, name, instagram, huskylink_id, claimed FROM clubs WHERE status != 'denied'").fetchall()
    by_name = {fold(row["name"]): row for row in ours}
    by_instagram = {row["instagram"].lower(): row for row in ours if row["instagram"]}
    by_huskylink = {row["huskylink_id"]: row for row in ours if row["huskylink_id"]}
    for club in listing["clubs"]:
        club["match"] = (by_name.get(fold(club["name"])) or by_instagram.get(club["instagram"].lower())
                         or by_huskylink.get(club["huskylink_id"]))
    return listing


LISTED_BLANKS = {"focus": "", "joining": "", "experience": "", "competes": 0, "meets": "", "location": "",
                 "how_to_join": "", "dues": ""}  # nothing guessed: the About tab only shows what the club published


def listed_club_values(club):
    """What the app shows about a club nobody runs here yet: its own description and every link it made public
    (Instagram, its UW Rec or HuskyLink page, Discord, website...). No facts guessed from the text: wrong ones are
    worse than none, so the About tab's quick facts stay hidden until an officer claims the club."""
    return {"description": club["description"] or (
                f"{club['uw_name']}, one of UW Recreation's Rec Clubs." if club["source"] == "uw_rec"
                else f"{club['name']}, a UW student organization."),
            "contact_url": club["website"], "instagram": club["instagram"], "facebook": club["facebook"],
            "x_handle": club["x_handle"], "discord": club["discord"], "huskylink_id": club["huskylink_id"],
            "verification_url": club.get("uw_page", ""), "club_email": club.get("club_email", ""),
            "who_can_join": club["who_can_join"], **LISTED_BLANKS}


def add_uw_rec_clubs(listing=None):
    """Lists every UW sports club that isn't on the app yet: verified by UW (approved), but nobody runs it here
    until an officer claims it. No "just joined" feed posts: 80 at once would bury everything else. Clubs already
    listed and still unclaimed get UW's latest description, links and About facts (claimed ones are the officers')."""
    from .clubsources import HUSKYLINK_CLUBS
    listing, db, added = uw_rec_clubs(listing), get_db(), []
    not_sports = [name for name, sport in HUSKYLINK_CLUBS.items() if sport is None]  # e.g. a sumo-watching club
    db.execute(f"DELETE FROM clubs WHERE claimed = 0 AND created_by IS NULL AND name IN ({', '.join('?' * len(not_sports))})",
               not_sports)
    for club in listing["clubs"]:
        values = listed_club_values(club)
        if club["match"]:
            if not club["match"]["claimed"]:
                # Links come from UW's lists as they are today, gone ones included (an old "website" that was
                # really its HuskyLink page is cleared); a description is only replaced by a new one.
                keep = {k: v for k, v in values.items() if v not in ("", None) or k != "description"}
                db.execute(f"UPDATE clubs SET {', '.join(f'{k} = ?' for k in keep)} WHERE id = ? AND claimed = 0",
                           (*keep.values(), club["match"]["id"]))
            continue
        columns = {"name": club["name"], "sport": club["sport"], "status": "approved", "claimed": 0,
                   "club_kind": "rec_club" if club["source"] == "uw_rec" else "rso", "created_at": to_db(now_local()),
                   **values}
        db.execute(f"INSERT INTO clubs ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                   tuple(columns.values()))
        added.append(club["name"])
    db.commit()
    return added


def clubs_round(app):
    """Called from the background loop: once a day the site reads UW Rec's club page and HuskyLink again, adds clubs
    that are new there and refreshes the unclaimed ones, so nobody has to press anything. Claimed first, so the two
    copies of the site never both do it; in its own thread (the sites can be slow). Never raises."""
    try:
        with app.app_context():
            db = get_db()
            claimed = db.execute("INSERT OR IGNORE INTO app_state (key, value) VALUES (?, ?)",
                                 (f"club_sync:{to_db(now_local())[:10]}", to_db(now_local()))).rowcount
            db.commit()
    except Exception:
        log.exception("Couldn't check the UW club list")
        return
    if claimed:
        threading.Thread(target=_sync_clubs, args=(app,), name="club-sync", daemon=True).start()


def _sync_clubs(app):
    from .clubsources import build_listing
    try:
        listing = build_listing(log=log.info)
    except Exception:
        log.exception("Couldn't read UW's club lists today; using the saved copy")
        listing = None
    try:
        with app.app_context():
            added = add_uw_rec_clubs(listing)
            log.info("UW clubs refreshed; %d new.", len(added))
    except Exception:
        log.exception("Couldn't refresh the UW clubs")
    if not app.config.get("CHECK_CLUB_LINKS", True):  # tests: no real websites to open
        return
    try:
        with app.app_context():
            from .linkcheck import check_club_websites
            check_club_websites()
    except Exception:
        log.exception("Couldn't check the club websites")


@bp.route("/admin/clubs/uw-rec", methods=("GET", "POST"))
@login_required
def uw_rec_import():
    """Admins check UW Rec's club list, then add the clubs that aren't on the app yet in one go."""
    if not is_admin():
        abort(404)
    if request.method == "POST":
        added = add_uw_rec_clubs()
        flash(f"Added {len(added)} club{'s' if len(added) != 1 else ''}. Officers can claim them from their pages."
              if added else "Every UW sports club is on the app already.", "success")
        return redirect(url_for("clubs.uw_rec_import"))
    listing = uw_rec_clubs()
    return render_template("clubs/uw_rec.html", listing=listing, sources=CLUB_SOURCES,
                           new=[c for c in listing["clubs"] if not c["match"]],
                           already=[c for c in listing["clubs"] if c["match"]])


@bp.route("/admin/clubs")
@login_required
def review_queue():
    if not is_admin():
        abort(404)
    status = request.args.get("status", "pending")
    if status not in ("pending", "approved", "rejected", "denied"):
        status = "pending"
    clubs = get_db().execute(
        f"""SELECT c.*, u.full_name AS applicant, u.email AS applicant_email,
                  {MEMBER_COUNT}
           FROM clubs c LEFT JOIN users u ON u.id = c.created_by WHERE c.status = ? ORDER BY c.id""",
        (status,)).fetchall()
    club_counts = {row["status"]: row["n"] for row in get_db().execute(
        "SELECT status, COUNT(*) AS n FROM clubs GROUP BY status")}
    claims = get_db().execute(
        """SELECT k.*, c.name AS club_name, c.sport, c.instagram, c.contact_url, c.club_email,
                  u.full_name, u.email
           FROM club_claims k JOIN clubs c ON c.id = k.club_id JOIN users u ON u.id = k.user_id
           WHERE k.status = 'pending' AND k.email_code = '' AND u.suspended = 0 ORDER BY k.id""").fetchall()
    claims = [{**dict(k), "code": claim_code(k["club_id"], k["user_id"])} for k in claims]  # by email: no admin
    return render_template("clubs/review.html", clubs=clubs, status=status, club_counts=club_counts, claims=claims,
                           social_links=social_links,
                           kinds=CLUB_KINDS, focus=FOCUS, joining=JOINING, experience=EXPERIENCE,
                           who=WHO_CAN_JOIN_LABELS)


REVIEW_DECISIONS = {
    # decision: (the statuses it's allowed from, the new status)
    "approve": (("pending", "rejected"), "approved"),
    "reject": (("pending", "rejected"), "rejected"),           # "Send back": the officers fix it and resend
    "deny": (("pending", "rejected"), "denied"),              # spam: hidden, can't be resent, nobody is told
    "remove": (("approved",), "pending"),                    # a verified club goes back to the waiting list
    "restore": (("denied",), "pending"),                     # a denial was a mistake
}


def _denied_suffix(club_id):
    """Added to a denied club's name. Club names are unique, so this frees the name for the real club."""
    return f" (denied #{club_id})"


@bp.route("/admin/clubs/<int:club_id>/<decision>", methods=("POST",))
@login_required
def review(club_id, decision):
    if not is_admin() or decision not in REVIEW_DECISIONS:
        abort(404)
    club = get_club(club_id)
    allowed_from, new_status = REVIEW_DECISIONS[decision]
    back = redirect(url_for("clubs.review_queue", status=club["status"]))
    if club["status"] not in allowed_from:
        flash("That club already moved on. Here's where it is now.", "info")
        return back
    note = multi_line(request.form.get("note"))[:500]
    if decision == "reject" and not note:
        flash("Add a short note so the officers know what to fix.", "error")
        return back
    db = get_db()
    moved = lambda status, saved_note: db.execute(  # only if nobody else decided in the meantime
        "UPDATE clubs SET status = ?, review_note = ?, reviewed_at = ? WHERE id = ? AND status = ?",
        (status, saved_note, to_db(now_local()), club_id, club["status"])).rowcount
    if decision in ("deny", "remove", "restore"):
        if not moved(new_status, note if decision == "remove" else club["review_note"]):
            flash("That club already moved on. Here's where it is now.", "info")
            return back
        if decision == "deny":   # free the name, so a squatter can't keep the real club from registering
            db.execute("UPDATE clubs SET name = ? WHERE id = ?", (club["name"] + _denied_suffix(club_id), club_id))
        elif decision == "restore" and club["name"].endswith(_denied_suffix(club_id)):
            original = club["name"][:-len(_denied_suffix(club_id))]
            if not db.execute("SELECT 1 FROM clubs WHERE name = ? COLLATE NOCASE", (original,)).fetchone():
                db.execute("UPDATE clubs SET name = ? WHERE id = ?", (original, club_id))
        db.commit()
        if decision == "deny":
            from .events import query_events, tell_players_it_was_cancelled  # events.py imports this module
            upcoming = query_events(["e.club_id = :club", "e.cancelled = 0", "e.ends_at >= :now"],
                                    {"club": club_id, "now": to_db(now_local())}, on_hold=True)
            db.execute("UPDATE events SET cancelled = 1, revision = revision + 1 WHERE club_id = ? AND cancelled = 0 "
                       "AND ends_at >= ?", (club_id, to_db(now_local())))
            db.commit()
            for event in upcoming:
                tell_players_it_was_cancelled(event, by_host=False)
            flash(f"Denied {club['name']}. It's hidden and can't be resent"
                  + (f"; {len(upcoming)} upcoming event{'s were' if len(upcoming) != 1 else ' was'} canceled." if upcoming else "."),
                  "info")
        elif decision == "restore":
            flash(f"{club['name']} is back on the waiting list.", "success")
        else:
            _tell_players_on_hold(club)
            db.commit()
            _notify_officers(club, f"About your Sportive Circle club: {club['name']}", "Your club is back in review",
                             [f"{club['name']} was moved back to our waiting list, so it's hidden for now."]
                             + ([f"Why: {note}"] if note else [])
                             + ["We'll check it again soon and let you know."],
                             ("See your club", _club_link(club_id)),
                             notice=(f"{club['name']} is back in review" + (f": “{note}”" if note else ".")
                                     + " It's hidden until it's approved again.", url_for("clubs.view", club_id=club_id)))
            flash(f"Removed {club['name']} from the club list. It's on the waiting list now.", "info")
        return redirect(url_for("clubs.review_queue", status=new_status))
    if not moved("approved" if decision == "approve" else "rejected", note):
        flash("That club already moved on. Here's where it is now.", "info")
        return back
    db.commit()
    link = _club_link(club_id)
    if decision == "approve":
        _notify_officers(club, f"{club['name']} is live on Sportive Circle!", f"{club['name']} is live!",
                         ["Your club is verified and now visible to every student.",
                          "Next: post an update and add your next practice as a club event."],
                         ("Open your club", link + "?approved=1"),
                         notice=(f"{club['name']} is verified and live!",
                                 url_for("clubs.view", club_id=club_id, approved=1)))
        flash(f"Approved {club['name']}. The officers got an email and a notification.", "success")
    else:
        _notify_officers(club, f"About your Sportive Circle club: {club['name']}", "One quick fix needed",
                         [f"We couldn't verify {club['name']} yet. Here's what to fix:", note,
                          "Update it and it'll be reviewed again."],
                         ("Update your club", link),
                         notice=(f"{club['name']} was sent back: “{note}” Update it and resend.",
                                 url_for("clubs.view", club_id=club_id)))
        flash(f"Sent {club['name']} back to the officers with your note.", "info")
    return redirect(url_for("clubs.review_queue", status=club["status"]))  # the tab the admin was on
