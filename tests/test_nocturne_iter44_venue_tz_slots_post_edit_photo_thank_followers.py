"""Iteration 44: venue-time schedule slots, scheduled publish_label, party-post photo, thank-new-followers drinks."""
import os
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import requests
from conftest import admin_password
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
LA = ZoneInfo("America/Los_Angeles")
T = 90
C = {"users": [], "events": [], "tickets": [], "updates": [], "venues": [], "follows": [], "rewards": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731
FULL = "%a, %b %-d, %-I:%M %p"


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def pdt(s):
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def register(name, host=False):
    email = f"test_i44_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": name, "city": "Miami"}, timeout=T)
    assert r.status_code in (200, 201), r.text
    j = r.json()
    C["users"].append(j["user"]["id"])
    if host:
        DB.users.update_one({"id": j["user"]["id"]}, {"$set": {"role": "venue_owner"}})
        j = login(email, "TestPass123!")
    return j


@pytest.fixture(scope="module")
def S():
    venue, guest, admin = login("venue@nocturne.app", "VenuePass123!"), login("guest@nocturne.app", "GuestPass123!"), login("admin@nocturne.app", admin_password())
    v = DB.venues.find_one({"owner_id": venue["user"]["id"], "name": "Club Noire"}, {"_id": 0})
    yield {"venue": venue, "guest": guest, "admin": admin, "venue_id": v["id"], "venue_name": v["name"]}
    DB.venue_updates.delete_many({"id": {"$in": C["updates"]}})
    DB.venue_updates.delete_many({"event_id": {"$in": C["events"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.regular_rewards.delete_many({"user_id": {"$in": C["users"]}})
    DB.venue_follows.delete_many({"venue_id": {"$in": C["venues"]}})
    DB.venues.delete_many({"id": {"$in": C["venues"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}, "email": {"$regex": "^test_i44_"}})


def mk_event(venue_id, venue_name, date, owner="x", **kw):
    e = {"id": uid(), "title": f"TEST_ I44 {uuid.uuid4().hex[:4]}", "venue_id": venue_id, "venue_name": venue_name,
         "city": "Miami", "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW(), "created_by": owner, "status": "published", **kw}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    return e


def mk_host_venue():
    j = register("TEST_ I44 Host", host=True)
    vid = uid()
    DB.venues.insert_one({"id": vid, "name": f"TEST_ I44 Venue {vid[:4]}", "owner_id": j["user"]["id"], "city": "Miami"})
    C["venues"].append(vid)
    return j, vid, f"TEST_ I44 Venue {vid[:4]}"


# ---------- Schedule slots in venue time ----------
class TestScheduleSlots:
    def test_access(self, S):
        url = f"{API}/host/venues/{S['venue_id']}/schedule-slots"
        assert requests.get(url, headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(url, timeout=T).status_code in (401, 403)
        assert requests.get(url, headers=h(S["admin"]), timeout=T).status_code == 200

    def test_slots_shape_and_venue_time(self, S):
        r = requests.get(f"{API}/host/venues/{S['venue_id']}/schedule-slots", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        slots = r.json()
        assert [s["key"] for s in slots] == ["now", "3h", "d1", "d2", "d3", "d4", "d5", "d6"]
        assert slots[0]["at"] is None and slots[0]["label"] == "Now"
        in3 = pdt(slots[1]["at"])
        assert abs((in3 - NOW()).total_seconds() - 3 * 3600) < 120
        assert slots[1]["full"] == in3.astimezone(LA).strftime(FULL)
        today = NOW().astimezone(LA).date()
        for i, s in enumerate(slots[2:], start=1):
            loc = pdt(s["at"]).astimezone(LA)
            assert (loc.hour, loc.minute) == (15, 0), s
            assert loc.date() == today + timedelta(days=i), s
            assert s["label"] == ("Tomorrow 3 PM" if i == 1 else f"{loc.strftime('%a')} 3 PM")
            assert s["full"] == loc.strftime(FULL) and s["full"].endswith("3:00 PM")

    def test_scheduled_publish_label_in_venue_time(self, S):
        slots = requests.get(f"{API}/host/venues/{S['venue_id']}/schedule-slots", headers=h(S["venue"]), timeout=T).json()
        d2 = slots[3]
        r = requests.post(f"{API}/host/venues/{S['venue_id']}/updates", headers=h(S["venue"]), json={"text": "TEST_ I44 scheduled", "publish_at": d2["at"]}, timeout=T)
        C["updates"].append(r.json().get("id"))
        assert r.status_code in (200, 201), r.text
        sch = requests.get(f"{API}/host/venues/{S['venue_id']}/updates/scheduled", headers=h(S["venue"]), timeout=T).json()
        mine = [u for u in sch if u["id"] == r.json()["id"]]
        assert mine and mine[0]["publish_label"] == d2["full"]


# ---------- Party-post suggestion photo + edited text ----------
class TestPartyPostPhoto:
    def test_image_url_https_only(self, S):
        d = NOW() + timedelta(days=3)
        e1 = mk_event(S["venue_id"], S["venue_name"], d, image_url="https://images.unsplash.com/photo-i44")
        e2 = mk_event(S["venue_id"], S["venue_name"], d, image_url="http://insecure.example/x.jpg")
        e3 = mk_event(S["venue_id"], S["venue_name"], d, image_url=None)
        r = requests.get(f"{API}/host/update-suggestions", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200
        sg = {s["event_id"]: s for s in r.json()}
        assert sg[e1["id"]]["image_url"] == "https://images.unsplash.com/photo-i44"
        assert sg[e2["id"]]["image_url"] is None
        assert sg[e3["id"]]["image_url"] is None

    def test_post_edited_text_with_photo(self, S):
        e = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(days=4), image_url="https://images.unsplash.com/photo-i44b")
        s = {x["event_id"]: x for x in requests.get(f"{API}/host/update-suggestions", headers=h(S["venue"]), timeout=T).json()}[e["id"]]
        body = {"text": "TEST_ I44 edited post", "event_id": e["id"], "publish_at": s["publish_at"], "image_url": s["image_url"]}
        r = requests.post(f"{API}/host/venues/{S['venue_id']}/updates", headers=h(S["venue"]), json=body, timeout=T)
        C["updates"].append(r.json().get("id"))
        assert r.status_code in (200, 201), r.text
        doc = DB.venue_updates.find_one({"id": r.json()["id"]}, {"_id": 0})
        assert doc["event_id"] == e["id"] and doc["text"] == "TEST_ I44 edited post" and doc["image_url"] == s["image_url"]
        sg = {x["event_id"] for x in requests.get(f"{API}/host/update-suggestions", headers=h(S["venue"]), timeout=T).json()}
        assert e["id"] not in sg


# ---------- Thank new followers ----------
@pytest.fixture(scope="module")
def TH(S):
    host, vid, vname = mk_host_venue()
    hid = host["user"]["id"]
    p0 = mk_event(vid, vname, NOW() - timedelta(days=5), owner=hid)
    p1 = mk_event(vid, vname, NOW() - timedelta(days=2), owner=hid)
    fut_far = mk_event(vid, vname, NOW() + timedelta(days=2), owner=hid)
    fut_soon = mk_event(vid, vname, NOW() + timedelta(hours=6), owner=hid)
    users = {k: register(f"TEST_ I44 {k}") for k in ("a", "b", "c", "d", "e")}
    tk = lambda e, u: (C["tickets"].append(t := uid()), DB.tickets.insert_one(  # noqa: E731
        {"id": t, "event_id": e["id"], "user_id": u["user"]["id"], "quantity": 1, "status": "confirmed", "checked_in": True, "total_paid": 0, "created_at": NOW()}))
    tk(p1, users["a"])
    tk(p0, users["e"])
    fol = lambda u, at: DB.venue_follows.insert_one({"venue_id": vid, "user_id": u["user"]["id"], "created_at": at})  # noqa: E731
    fol(users["a"], NOW() - timedelta(days=1))  # ticket holder -> p1
    fol(users["b"], NOW() - timedelta(days=1))  # nearest party -> p1
    fol(users["c"], NOW() - timedelta(days=1))  # p1 but already has a reward
    fol(users["d"], NOW() - timedelta(days=10))  # before both parties -> none
    fol(users["e"], NOW() - timedelta(days=1))  # held p0 ticket within 7 days -> p0
    DB.regular_rewards.insert_one({"venue_id": vid, "user_id": users["c"]["user"]["id"], "perk": "shot", "used": False, "created_at": NOW(),
                                   "expires_at": NOW() + timedelta(days=30), "event_id": p0["id"]})
    return {"host": host, "vid": vid, "p0": p0, "p1": p1, "far": fut_far, "soon": fut_soon, "users": users, "other": register("TEST_ I44 Other", host=True)}


class TestThankFollowers:
    def test_access(self, S, TH):
        url = f"{API}/host/events/{TH['p1']['id']}/thank-followers"
        assert requests.post(url, headers=h(TH["other"]), timeout=T).status_code in (403, 404)
        assert requests.post(url, headers=h(S["guest"]), timeout=T).status_code in (403, 404)
        assert requests.post(url, timeout=T).status_code in (401, 403)
        assert requests.post(f"{API}/host/events/nope-{uid()}/thank-followers", headers=h(TH["host"]), timeout=T).status_code == 404

    def test_future_party_400(self, TH):
        r = requests.post(f"{API}/host/events/{TH['far']['id']}/thank-followers", headers=h(TH["host"]), timeout=T)
        assert r.status_code == 400, r.text
        r = requests.post(f"{API}/host/events/{TH['soon']['id']}/thank-followers", headers=h(TH["host"]), timeout=T)
        assert r.status_code == 200 and r.json() == {"thanked": 0, "drinks": 0, "already_had_reward": 0}, r.text

    def test_insights_unthanked_before(self, TH):
        r = requests.get(f"{API}/host/follower-insights", headers=h(TH["host"]), timeout=T)
        assert r.status_code == 200
        p = {x["event_id"]: x for x in r.json()["parties"]}
        assert p[TH["p1"]["id"]]["followers"] == 3 and p[TH["p1"]["id"]]["unthanked"] == 3
        assert p[TH["p0"]["id"]]["unthanked"] == 1
        assert r.json()["other"] == 1  # d followed before both parties -> unattributed

    def test_thank_p1(self, TH):
        r = requests.post(f"{API}/host/events/{TH['p1']['id']}/thank-followers", headers=h(TH["host"]), timeout=T)
        assert r.status_code == 200, r.text
        assert r.json() == {"thanked": 3, "drinks": 2, "already_had_reward": 1}
        U = TH["users"]
        for k in ("a", "b", "c"):
            f = DB.venue_follows.find_one({"venue_id": TH["vid"], "user_id": U[k]["user"]["id"]})
            assert f.get("thanked") is True and f.get("thanked_event") == TH["p1"]["id"]
        for k in ("d", "e"):
            assert not DB.venue_follows.find_one({"venue_id": TH["vid"], "user_id": U[k]["user"]["id"]}).get("thanked")
        for k in ("a", "b"):
            rw = DB.regular_rewards.find_one({"venue_id": TH["vid"], "user_id": U[k]["user"]["id"], "used": False})
            assert rw["kind"] == "follow_thanks" and rw["perk"] == "drink" and rw["note"] == "Thanks for following us!"
            assert abs((rw["expires_at"] - NOW()).total_seconds() - 60 * 86400) < 600
        c = list(DB.regular_rewards.find({"venue_id": TH["vid"], "user_id": U["c"]["user"]["id"]}))
        assert len(c) == 1 and c[0]["perk"] == "shot"

    def test_second_call_zero(self, TH):
        r = requests.post(f"{API}/host/events/{TH['p1']['id']}/thank-followers", headers=h(TH["host"]), timeout=T)
        assert r.status_code == 200 and r.json()["thanked"] == 0 and r.json()["drinks"] == 0

    def test_insights_after_and_p0(self, TH):
        p = {x["event_id"]: x for x in requests.get(f"{API}/host/follower-insights", headers=h(TH["host"]), timeout=T).json()["parties"]}
        assert p[TH["p1"]["id"]]["unthanked"] == 0 and p[TH["p1"]["id"]]["followers"] == 3
        r = requests.post(f"{API}/host/events/{TH['p0']['id']}/thank-followers", headers=h(TH["host"]), timeout=T)
        assert r.status_code == 200 and r.json() == {"thanked": 1, "drinks": 1, "already_had_reward": 0}, r.text

    def test_admin_can_thank(self, S, TH):
        r = requests.post(f"{API}/host/events/{TH['p1']['id']}/thank-followers", headers=h(S["admin"]), timeout=T)
        assert r.status_code == 200 and r.json()["thanked"] == 0

    def test_guest_wallet_shows_drink_note(self, TH):
        w = requests.get(f"{API}/me/wallet", headers=h(TH["users"]["a"]), timeout=T)
        assert w.status_code == 200, w.text
        items = [x for x in w.json() if x.get("venue_id") == TH["vid"]] if isinstance(w.json(), list) else \
            [x for x in w.json().get("items", w.json().get("rewards", [])) if x.get("venue_id") == TH["vid"]]
        assert items and items[0]["perk"] == "drink" and items[0]["note"] == "Thanks for following us!"
