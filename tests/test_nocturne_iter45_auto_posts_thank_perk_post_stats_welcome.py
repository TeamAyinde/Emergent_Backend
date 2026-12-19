"""Iter45: auto party posts, custom thank-you perk/note, party post stats, welcome message for new followers."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import run, admin_password

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
LA = ZoneInfo("America/Los_Angeles")
T = 90
C = {"users": [], "events": [], "tickets": [], "updates": [], "venues": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(name, host=False):
    email = f"test_i45_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": name, "city": "Miami"}, timeout=T)
    assert r.status_code in (200, 201), r.text
    j = r.json()
    C["users"].append(j["user"]["id"])
    if host:
        DB.users.update_one({"id": j["user"]["id"]}, {"$set": {"role": "venue_owner"}})
        j = login(email, "TestPass123!")
    return j


def mk_event(venue_id, venue_name, date, owner="x", **kw):
    e = {"id": uid(), "title": f"TEST_ I45 {uuid.uuid4().hex[:4]}", "venue_id": venue_id, "venue_name": venue_name,
         "city": "Miami", "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW(), "created_by": owner, "status": "published", **kw}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    return e


def mk_host_venue(auto=False):
    j = register("TEST_ I45 Host", host=True)
    vid = uid()
    name = f"TEST_ I45 Venue {vid[:4]}"
    DB.venues.insert_one({"id": vid, "name": name, "owner_id": j["user"]["id"], "city": "Miami", "state": "FL", "category": "Nightclub",
                      "image_url": "https://images.unsplash.com/photo-1", "rating": 4.5, "price_range": "$$", "description": "TEST_",
                      "auto_party_posts": auto})
    C["venues"].append(vid)
    return j, vid, name


def mk_ticket(eid, user_id, at, qty=1, status="confirmed"):
    t = uid()
    DB.tickets.insert_one({"id": t, "event_id": eid, "user_id": user_id, "quantity": qty, "status": status, "checked_in": False,
                           "total_paid": 0, "created_at": at})
    C["tickets"].append(t)


def mk_update(vid, at, **kw):
    u = {"id": uid(), "venue_id": vid, "text": "TEST_ post", "image_url": None, "by": "x", "deleted": False, "created_at": at, "scheduled": False, **kw}
    DB.venue_updates.insert_one(dict(u))
    C["updates"].append(u["id"])
    return u


def social():
    sys.path.insert(0, "/app/backend")
    import server  # noqa: F401
    import routes.social as s
    return s


@pytest.fixture(scope="module")
def S():
    venue, guest, admin = login("venue@nocturne.app", "VenuePass123!"), login("guest@nocturne.app", "GuestPass123!"), login("admin@nocturne.app", admin_password())
    v = DB.venues.find_one({"owner_id": venue["user"]["id"], "name": "Club Noire"}, {"_id": 0})
    orig = {"auto": v.get("auto_party_posts", False), "welcome": v.get("welcome_message")}
    yield {"venue": venue, "guest": guest, "admin": admin, "venue_id": v["id"], "venue_name": v["name"]}
    # restore seed venue fields we may have touched
    restore = {"auto_party_posts": bool(orig["auto"])}
    DB.venues.update_one({"id": v["id"]}, {"$set": restore})
    if orig["welcome"] is None:
        DB.venues.update_one({"id": v["id"]}, {"$unset": {"welcome_message": ""}})
    else:
        DB.venues.update_one({"id": v["id"]}, {"$set": {"welcome_message": orig["welcome"]}})
    DB.venue_updates.delete_many({"id": {"$in": C["updates"]}})
    DB.venue_updates.delete_many({"event_id": {"$in": C["events"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.regular_rewards.delete_many({"user_id": {"$in": C["users"]}})
    DB.venue_follows.delete_many({"venue_id": {"$in": C["venues"]}})
    DB.venue_welcomes.delete_many({"venue_id": {"$in": C["venues"]}})
    DB.venues.delete_many({"id": {"$in": C["venues"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}, "email": {"$regex": "^test_i45_"}})


# ---------- Auto party posts switch ----------
class TestAutoPostsSwitch:
    def test_access(self, S):
        url = f"{API}/host/venues/{S['venue_id']}/auto-posts"
        assert requests.put(url, json={"on": False}, headers=h(S["guest"]), timeout=T).status_code == 403
        other, _, _ = mk_host_venue()
        assert requests.put(url, json={"on": False}, headers=h(other), timeout=T).status_code == 403
        assert requests.put(url, json={"on": False}, timeout=T).status_code in (401, 403)
        assert requests.put(url, json={}, headers=h(S["venue"]), timeout=T).status_code == 422

    def test_owner_and_admin_toggle(self, S):
        host, vid, _ = mk_host_venue()
        url = f"{API}/host/venues/{vid}/auto-posts"
        r = requests.put(url, json={"on": True}, headers=h(host), timeout=T)
        assert r.status_code == 200 and r.json() == {"venue_id": vid, "auto_party_posts": True}, r.text
        vs = {v["id"]: v for v in requests.get(f"{API}/host/venues", headers=h(host), timeout=T).json()}
        assert vs[vid]["auto_party_posts"] is True
        r = requests.put(url, json={"on": False}, headers=h(S["admin"]), timeout=T)
        assert r.status_code == 200 and DB.venues.find_one({"id": vid})["auto_party_posts"] is False

    def test_suggestions_include_auto(self, S):
        host, vid, vname = mk_host_venue(auto=True)
        e = mk_event(vid, vname, NOW() + timedelta(days=3), owner=host["user"]["id"])
        items = requests.get(f"{API}/host/update-suggestions", headers=h(host), timeout=T).json()
        it = [x for x in items if x["event_id"] == e["id"]]
        assert it and it[0]["auto"] is True
        DB.venues.update_one({"id": vid}, {"$set": {"auto_party_posts": False}})
        it = [x for x in requests.get(f"{API}/host/update-suggestions", headers=h(host), timeout=T).json() if x["event_id"] == e["id"]]
        assert it and it[0]["auto"] is False


# ---------- send_auto_party_posts ----------
class TestAutoPostsJob:
    def test_posts_due_only_once(self, S):
        s = social()
        host, vid, vname = mk_host_venue()
        hid = host["user"]["id"]
        due = mk_event(vid, vname, NOW() + timedelta(hours=3), owner=hid)  # slot (3 PM day before) already passed
        later = mk_event(vid, vname, NOW() + timedelta(days=4), owner=hid)  # slot still in the future
        off_host, off_vid, off_name = mk_host_venue(auto=False)
        off_due = mk_event(off_vid, off_name, NOW() + timedelta(hours=3), owner=off_host["user"]["id"])
        DB.venues.update_one({"id": vid}, {"$set": {"auto_party_posts": True}})
        n1 = run(s.send_auto_party_posts())
        ups = list(DB.venue_updates.find({"event_id": due["id"], "deleted": False}, {"_id": 0}))
        assert len(ups) == 1 and n1 in (0, 1), (n1, ups)  # 0 only if the backend loop raced us
        u = ups[0]
        assert u["auto"] is True and u["venue_id"] == vid and u["image_url"] == due["image_url"] and u["by"] == hid
        assert due["title"] in u["text"] and u["scheduled"] is False
        assert DB.venue_updates.count_documents({"event_id": later["id"]}) == 0
        assert DB.venue_updates.count_documents({"event_id": off_due["id"]}) == 0
        assert run(s.send_auto_party_posts()) == 0
        assert DB.venue_updates.count_documents({"event_id": due["id"], "deleted": False}) == 1
        # suggestion gone now that it's posted
        assert not [x for x in requests.get(f"{API}/host/update-suggestions", headers=h(host), timeout=T).json() if x["event_id"] == due["id"]]
        # when the later party's slot arrives it is posted
        start = later["date"].astimezone(LA)
        slot = (start - timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        assert run(s.send_auto_party_posts(slot - timedelta(minutes=30))) == 0
        assert run(s.send_auto_party_posts(slot + timedelta(minutes=1))) == 1
        assert DB.venue_updates.count_documents({"event_id": later["id"], "auto": True}) == 1
        DB.venues.update_one({"id": vid}, {"$set": {"auto_party_posts": False}})

    def test_non_https_cover_dropped(self, S):
        s = social()
        host, vid, vname = mk_host_venue()
        e = mk_event(vid, vname, NOW() + timedelta(hours=2), owner=host["user"]["id"], image_url="http://x.com/a.jpg")
        DB.venues.update_one({"id": vid}, {"$set": {"auto_party_posts": True}})
        run(s.send_auto_party_posts())
        u = DB.venue_updates.find_one({"event_id": e["id"]})
        DB.venues.update_one({"id": vid}, {"$set": {"auto_party_posts": False}})
        assert u and u["image_url"] is None


# ---------- Thank followers: custom perk + note ----------
def thank_setup():
    host, vid, vname = mk_host_venue()
    p = mk_event(vid, vname, NOW() - timedelta(days=2), owner=host["user"]["id"])
    g = register("TEST_ I45 fan")
    DB.venue_follows.insert_one({"venue_id": vid, "user_id": g["user"]["id"], "created_at": NOW() - timedelta(days=1)})
    return host, vid, p, g


class TestThankPerk:
    def test_entry_with_note(self, S):
        host, vid, p, g = thank_setup()
        r = requests.post(f"{API}/host/events/{p['id']}/thank-followers", json={"perk": "entry", "note": "  TEST_ see you soon  "}, headers=h(host), timeout=T)
        assert r.status_code == 200 and r.json() == {"thanked": 1, "drinks": 1, "already_had_reward": 0}, r.text
        rw = DB.regular_rewards.find_one({"venue_id": vid, "user_id": g["user"]["id"], "used": False})
        assert rw["perk"] == "entry" and rw["note"] == "TEST_ see you soon" and rw["kind"] == "follow_thanks"
        w = [x for x in requests.get(f"{API}/me/wallet", headers=h(g), timeout=T).json() if x.get("venue_id") == vid]
        assert w and w[0]["perk"] == "entry" and w[0]["note"] == "TEST_ see you soon"

    def test_no_body_defaults(self, S):
        host, vid, p, g = thank_setup()
        r = requests.post(f"{API}/host/events/{p['id']}/thank-followers", headers=h(host), timeout=T)
        assert r.status_code == 200 and r.json()["drinks"] == 1, r.text
        rw = DB.regular_rewards.find_one({"venue_id": vid, "user_id": g["user"]["id"], "used": False})
        assert rw["perk"] == "drink" and rw["note"] == "Thanks for following us!"

    def test_blank_note_defaults(self, S):
        host, vid, p, g = thank_setup()
        r = requests.post(f"{API}/host/events/{p['id']}/thank-followers", json={"perk": "drink", "note": "   "}, headers=h(host), timeout=T)
        assert r.status_code == 200
        assert DB.regular_rewards.find_one({"venue_id": vid, "user_id": g["user"]["id"]})["note"] == "Thanks for following us!"

    def test_validation(self, S):
        host, vid, p, g = thank_setup()
        url = f"{API}/host/events/{p['id']}/thank-followers"
        assert requests.post(url, json={"perk": "drink", "note": "x" * 141}, headers=h(host), timeout=T).status_code == 422
        assert requests.post(url, json={"perk": "shot"}, headers=h(host), timeout=T).status_code == 422
        ok = requests.post(url, json={"perk": "drink", "note": "  " + "y" * 140 + "  "}, headers=h(host), timeout=T)
        assert ok.status_code == 200 and ok.json()["drinks"] == 1, ok.text

    def test_push_mentions_perk_and_note(self, S, monkeypatch):
        s = social()
        sent = []
        monkeypatch.setattr(s, "notify", lambda ids, title, msg, *a, **k: sent.append((ids, title, msg)))
        host, vid, p, g = thank_setup()
        hu = DB.users.find_one({"id": host["user"]["id"]}, {"_id": 0})
        res = run(s.thank_followers(p["id"], hu, s.ThankIn(perk="entry", note="TEST_ hi there")))
        assert res["drinks"] == 1
        assert sent and sent[0][0] == [g["user"]["id"]]
        assert "free entry" in sent[0][2] and "TEST_ hi there" in sent[0][2], sent
        host2, vid2, p2, g2 = thank_setup()
        hu2 = DB.users.find_one({"id": host2["user"]["id"]}, {"_id": 0})
        run(s.thank_followers(p2["id"], hu2, s.ThankIn(perk="drink", note="TEST_ cheers")))
        assert "drink" in sent[-1][2] and "TEST_ cheers" in sent[-1][2], sent


# ---------- Party post stats ----------
class TestPartyPostStats:
    def test_access(self, S):
        assert requests.get(f"{API}/host/party-post-stats", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/host/party-post-stats", timeout=T).status_code in (401, 403)
        r = requests.get(f"{API}/host/party-post-stats", headers=h(S["admin"]), timeout=T)
        assert r.status_code == 200 and isinstance(r.json(), list)

    def test_counts(self, S):
        host, vid, vname = mk_host_venue()
        now = NOW()
        e = mk_event(vid, vname, now + timedelta(days=2), owner=host["user"]["id"], tickets_sold=7)
        DB.venue_follows.insert_one({"venue_id": vid, "user_id": "TEST_f1", "created_at": now - timedelta(days=5)})
        u = mk_update(vid, now - timedelta(days=1), event_id=e["id"], auto=True, likes=["a", "b"],
                      replies=[{"id": "r1", "user_id": "a", "name": "A", "text": "x", "created_at": now},
                               {"id": "r2", "user_id": "b", "name": "B", "text": "y", "created_at": now, "deleted": True}])
        mk_ticket(e["id"], "TEST_f1", now - timedelta(hours=12), qty=2)  # follower, after post
        mk_ticket(e["id"], "TEST_nf", now - timedelta(hours=2))  # non-follower, after post
        mk_ticket(e["id"], "TEST_early", now - timedelta(days=2), qty=3)  # before post
        mk_ticket(e["id"], "TEST_c", now - timedelta(hours=1), status="cancelled")
        mk_ticket(e["id"], "TEST_r", now - timedelta(hours=1), status="refunded")
        # past party: tickets after date+6h excluded
        past = mk_event(vid, vname, now - timedelta(days=3), owner=host["user"]["id"], tickets_sold=4)
        u2 = mk_update(vid, now - timedelta(days=4), event_id=past["id"])
        mk_ticket(past["id"], "TEST_door", past["date"] + timedelta(hours=5))
        mk_ticket(past["id"], "TEST_late", past["date"] + timedelta(hours=7))
        # excluded posts
        old = mk_update(vid, now - timedelta(days=61), event_id=past["id"])
        gone = mk_update(vid, now - timedelta(hours=3), event_id=e["id"], deleted=True)
        sched = mk_update(vid, now + timedelta(days=1), event_id=e["id"], scheduled=True)
        plain = mk_update(vid, now - timedelta(hours=3))
        r = requests.get(f"{API}/host/party-post-stats", headers=h(host), timeout=T)
        assert r.status_code == 200, r.text
        d = {x["update_id"]: x for x in r.json()}
        assert set(d) == {u["id"], u2["id"]}, d.keys()
        for x in (old, gone, sched, plain):
            assert x["id"] not in d
        a = d[u["id"]]
        assert (a["tickets_after"], a["buyers"], a["from_followers"], a["event_tickets"]) == (3, 2, 2, 7), a
        assert a["likes"] == 2 and a["replies"] == 1 and a["auto"] is True and a["event_id"] == e["id"] and a["title"] == e["title"]
        b = d[u2["id"]]
        assert b["tickets_after"] == 1 and b["buyers"] == 1 and b["from_followers"] == 0 and b["auto"] is False
        assert r.json()[0]["update_id"] == u["id"]  # newest first
        # other host can't see them
        other, _, _ = mk_host_venue()
        assert u["id"] not in {x["update_id"] for x in requests.get(f"{API}/host/party-post-stats", headers=h(other), timeout=T).json()}


# ---------- Welcome message ----------
class TestWelcome:
    def test_info_field(self, S):
        host, vid, _ = mk_host_venue()
        url = f"{API}/host/venues/{vid}/info"
        r = requests.put(url, json={"welcome_message": "TEST_ Welcome to the family!"}, headers=h(host), timeout=T)
        assert r.status_code == 200 and r.json()["welcome_message"] == "TEST_ Welcome to the family!", r.text
        assert requests.put(url, json={"welcome_message": "x" * 201}, headers=h(host), timeout=T).status_code == 422
        assert requests.put(url, json={"welcome_message": "x" * 200}, headers=h(host), timeout=T).status_code == 200
        r = requests.put(url, json={"welcome_message": ""}, headers=h(host), timeout=T)
        assert r.status_code == 200 and not r.json().get("welcome_message")
        other, _, _ = mk_host_venue()
        assert requests.put(url, json={"welcome_message": "hi"}, headers=h(other), timeout=T).status_code == 403

    def test_first_follow_only(self, S, monkeypatch):
        s = social()
        sent = []
        monkeypatch.setattr(s, "notify", lambda ids, title, msg, *a, **k: sent.append((ids, title, msg)))
        host, vid, vname = mk_host_venue()
        DB.venues.update_one({"id": vid}, {"$set": {"welcome_message": "TEST_ Drinks on us at the bar"}})
        g = register("TEST_ I45 newfan")
        gu = DB.users.find_one({"id": g["user"]["id"]}, {"_id": 0})
        st = run(s.follow(vid, gu))
        assert st["following"] is True and st["followers"] == 1
        assert sent == [([gu["id"]], f"Welcome to {vname} 👋", "TEST_ Drinks on us at the bar")], sent
        assert DB.venue_welcomes.count_documents({"venue_id": vid, "user_id": gu["id"]}) == 1
        run(s.follow(vid, gu))  # repeated follow
        assert len(sent) == 1
        assert requests.delete(f"{API}/venues/{vid}/follow", headers=h(g), timeout=T).status_code == 200
        st = run(s.follow(vid, gu))  # unfollow + refollow
        assert st["following"] is True and len(sent) == 1, sent
        # default message when none set
        DB.venues.update_one({"id": vid}, {"$set": {"welcome_message": ""}})
        g2 = register("TEST_ I45 newfan2")
        g2u = DB.users.find_one({"id": g2["user"]["id"]}, {"_id": 0})
        run(s.follow(vid, g2u))
        assert len(sent) == 2 and sent[1][2] == s.WELCOME_DEFAULT

    def test_http_follow_flow(self, S):
        host, vid, _ = mk_host_venue()
        g = register("TEST_ I45 httpfan")
        url = f"{API}/venues/{vid}/follow"
        r = requests.post(url, headers=h(g), timeout=T)
        assert r.status_code == 200 and r.json()["following"] is True
        assert requests.post(url, headers=h(g), timeout=T).json()["followers"] == 1
        assert DB.venue_welcomes.count_documents({"venue_id": vid, "user_id": g["user"]["id"]}) == 1
        assert requests.post(f"{API}/venues/nope-{uid()}/follow", headers=h(g), timeout=T).status_code == 404
