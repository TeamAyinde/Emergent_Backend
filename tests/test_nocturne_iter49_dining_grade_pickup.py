"""Iter49: Grade check (admin), dinner reservations + dinner-then-club, pastry pickup slots."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import admin_password

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
T = 90
SEED_RESTAURANTS = {"Nobu Malibu", "Bestia", "Mastro's Steakhouse", "Catch LA"}
C = {"venues": [], "feedback": [], "dinners": [], "pickups": [], "users": []}
TODAY = datetime.now(timezone.utc).date()
D1 = (TODAY + timedelta(days=3)).isoformat()
D2 = (TODAY + timedelta(days=4)).isoformat()


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


@pytest.fixture(scope="module")
def guest():
    return login("guest@nocturne.app", "GuestPass123!")


@pytest.fixture(scope="module")
def host():
    return login("venue@nocturne.app", "VenuePass123!")


@pytest.fixture(scope="module")
def admin():
    return login("admin@nocturne.app", admin_password())


@pytest.fixture(scope="module")
def host2():
    em = f"test_owner_{uuid.uuid4().hex[:8]}@example.com"
    r = requests.post(f"{API}/auth/register", json={"email": em, "password": "TestPass123!", "full_name": "TEST_Owner2",
                                                    "role": "venue_owner"}, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return r.json()


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    for vid in C["venues"]:
        DB.venues.delete_one({"id": vid, "name": {"$regex": "^TEST_"}})
    for fid in C["feedback"]:
        DB.feedback.delete_one({"id": fid})
    for did in C["dinners"]:
        d = DB.dinners.find_one({"id": did})
        if d and d.get("status") in ("requested", "confirmed"):  # iter51: release the per-slot table counter
            DB.dinner_slots.update_one({"_id": f"{d['venue_id']}|{d['date']}|{d['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
        DB.dinners.delete_one({"id": did})
        if d and not DB.dinners.find_one({"venue_id": d["venue_id"], "date": d["date"], "time": d["time"]}):
            DB.dinner_slots.delete_one({"_id": f"{d['venue_id']}|{d['date']}|{d['time']}", "n": 0})
    for pid in C["pickups"]:
        o = DB.pickups.find_one({"id": pid})
        if o and o["status"] != "cancelled":  # give the slot counter back so test orders don't leak capacity
            DB.pickup_slots.update_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
        DB.pickups.delete_one({"id": pid})
    for uid in C["users"]:
        DB.users.delete_one({"id": uid, "full_name": {"$regex": "^TEST_"}})


def restaurants():
    r = requests.get(f"{API}/venues", params={"section": "restaurants"}, timeout=T)
    assert r.status_code == 200, r.text
    return {v["id"] for v in r.json()}, {v["name"] for v in r.json()}


def seed_venue(owner, name="TEST_Grade", category="Restaurant"):
    r = requests.post(f"{API}/host/venues", headers=h(owner), json={
        "name": f"{name}_{uuid.uuid4().hex[:6]}", "city": "Los Angeles", "category": category,
        "image_url": "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"}, timeout=T)
    assert r.status_code == 201, r.text
    C["venues"].append(r.json()["id"])
    return r.json()["id"]


def good_reviews(vid, n=3, rating=5):
    for _ in range(n):
        fid = f"TEST_{uuid.uuid4()}"
        DB.feedback.insert_one({"id": fid, "venue_id": vid, "rating": rating, "user_id": f"TEST_{uuid.uuid4()}",
                                "event_id": f"TEST_{uuid.uuid4()}", "created_at": datetime.now(timezone.utc)})
        C["feedback"].append(fid)


def venue_by_name(name):
    return DB.venues.find_one({"name": name}, {"_id": 0})


# ---------- Grade check ----------
class TestGradeCheck:
    def test_seeded_restaurants_on_board(self):
        _, names = restaurants()
        assert SEED_RESTAURANTS <= names, names

    def test_owner_grade_waits_then_approve(self, host, admin, guest):
        vid = seed_venue(host)
        good_reviews(vid)
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "A"}, timeout=T)
        assert r.status_code == 200 and r.json()["grade_verified"] is False and r.json()["health_grade"] == "A"
        assert vid not in restaurants()[0]
        assert requests.get(f"{API}/admin/grade-checks", headers=h(guest), timeout=T).status_code == 403
        assert requests.get(f"{API}/admin/grade-checks", headers=h(host), timeout=T).status_code == 403
        r = requests.get(f"{API}/admin/grade-checks", headers=h(admin), timeout=T)
        assert r.status_code == 200 and vid in {v["id"] for v in r.json()}
        assert requests.post(f"{API}/admin/venues/{vid}/grade", headers=h(host), json={"approve": True}, timeout=T).status_code == 403
        r = requests.post(f"{API}/admin/venues/{vid}/grade", headers=h(admin), json={"approve": True}, timeout=T)
        assert r.status_code == 200 and r.json()["grade_verified"] is True
        assert DB.venues.find_one({"id": vid})["grade_verified"] is True
        assert vid in restaurants()[0]
        assert vid not in {v["id"] for v in requests.get(f"{API}/admin/grade-checks", headers=h(admin), timeout=T).json()}
        # re-posting the same verified grade keeps it verified; changing it re-queues
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "A", "cuisine": "Thai"}, timeout=T)
        assert r.json()["grade_verified"] is True
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "B"}, timeout=T)
        assert r.json()["grade_verified"] is False
        requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "A"}, timeout=T)
        assert vid not in restaurants()[0]
        C["grade_vid"] = vid

    def test_reject_clears_grade(self, admin):
        vid = C.get("grade_vid") or pytest.skip("no venue")
        r = requests.post(f"{API}/admin/venues/{vid}/grade", headers=h(admin), json={"approve": False}, timeout=T)
        assert r.status_code == 200 and r.json()["grade_verified"] is False
        v = DB.venues.find_one({"id": vid})
        assert v["health_grade"] == "" and v["grade_verified"] is False
        assert vid not in restaurants()[0]
        # no grade -> 404 on decide
        assert requests.post(f"{API}/admin/venues/{vid}/grade", headers=h(admin), json={"approve": True}, timeout=T).status_code == 404

    def test_approved_but_few_reviews_off_board(self, host, admin):
        vid = seed_venue(host)
        requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "A"}, timeout=T)
        requests.post(f"{API}/admin/venues/{vid}/grade", headers=h(admin), json={"approve": True}, timeout=T)
        assert vid not in restaurants()[0]  # needs 3+ reviews
        good_reviews(vid, 3, rating=3)
        assert vid not in restaurants()[0]  # avg < 4

    def test_admin_grade_no_check(self, host, admin):
        vid = seed_venue(host)
        good_reviews(vid)
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(admin), json={"health_grade": "A"}, timeout=T)
        assert r.status_code == 200 and r.json().get("grade_verified") is not False
        assert vid in restaurants()[0]


# ---------- Dinner ----------
def bestia():
    return venue_by_name("Bestia")


def party_event():
    now = datetime.now(timezone.utc)
    ev = DB.events.find_one({"date": {"$gte": now + timedelta(days=1), "$lt": now + timedelta(days=55)},
                             "status": {"$nin": ["cancelled", "draft"]}, "tables.0": {"$exists": True}}, {"_id": 0})
    return ev


class TestDinner:
    def test_non_restaurant_400(self, guest):
        club = venue_by_name("Club Noire")
        r = requests.post(f"{API}/venues/{club['id']}/dinner", headers=h(guest), json={"date": D1, "time": "19:30", "party": 2}, timeout=T)
        assert r.status_code == 400, r.text

    @pytest.mark.parametrize("party", [1, 13])
    def test_party_bounds_422(self, guest, party):
        r = requests.post(f"{API}/venues/{bestia()['id']}/dinner", headers=h(guest), json={"date": D1, "time": "19:30", "party": party}, timeout=T)
        assert r.status_code == 422

    @pytest.mark.parametrize("d,t", [("2026-13-01", "19:30"), ("not-a-date", "19:30"), ((TODAY + timedelta(days=61)).isoformat(), "19:30"),
                                     ((TODAY - timedelta(days=2)).isoformat(), "19:30"), (D1, "25:00"), (D1, "7pm")])
    def test_bad_date_time_400(self, guest, d, t):
        r = requests.post(f"{API}/venues/{bestia()['id']}/dinner", headers=h(guest), json={"date": d, "time": t, "party": 2}, timeout=T)
        assert r.status_code == 400, (d, t, r.status_code, r.text)

    def test_no_auth_401(self):
        r = requests.post(f"{API}/venues/{bestia()['id']}/dinner", json={"date": D1, "time": "19:30", "party": 2}, timeout=T)
        assert r.status_code == 401

    def test_curated_confirmed_dup_and_club(self, guest):
        ev = party_event()
        body = {"date": D1, "time": "19:30", "party": 4, "note": "TEST_ anniversary"}
        if ev:
            body["event_id"] = ev["id"]
        r = requests.post(f"{API}/venues/{bestia()['id']}/dinner", headers=h(guest), json=body, timeout=T)
        assert r.status_code == 201, r.text
        d = r.json()
        C["dinners"].append(d["id"])
        assert d["status"] == "confirmed" and d["party"] == 4 and d["venue_name"] == "Bestia" and d["note"] == "TEST_ anniversary"
        if ev:
            assert d["event_id"] == ev["id"] and d["event_title"] == ev["title"]
        mine = requests.get(f"{API}/me/dinners", headers=h(guest), timeout=T).json()
        assert d["id"] in {x["id"] for x in mine}
        r = requests.post(f"{API}/venues/{bestia()['id']}/dinner", headers=h(guest), json={"date": D1, "time": "21:00", "party": 2}, timeout=T)
        assert r.status_code == 400
        # cancel -> can rebook
        assert requests.post(f"{API}/me/dinners/{d['id']}/cancel", headers=h(guest), timeout=T).json()["ok"] is True
        assert requests.post(f"{API}/me/dinners/{d['id']}/cancel", headers=h(guest), timeout=T).status_code == 404
        r = requests.post(f"{API}/venues/{bestia()['id']}/dinner", headers=h(guest), json={"date": D1, "time": "21:00", "party": 2}, timeout=T)
        assert r.status_code == 201
        C["dinners"].append(r.json()["id"])

    def test_bad_event_404(self, guest):
        key = f"{bestia()['id']}|{D2}|19:30"
        n0 = (DB.dinner_slots.find_one({"_id": key}) or {}).get("n")
        r = requests.post(f"{API}/venues/{bestia()['id']}/dinner", headers=h(guest),
                          json={"date": D2, "time": "19:30", "party": 2, "event_id": "nope"}, timeout=T)
        # iter51: repair a leaked slot counter on seeded Bestia (app bug asserted in iter51 TestDinnerSettings)
        if n0 is None:
            DB.dinner_slots.delete_one({"_id": key, "n": {"$lte": 1}})
        else:
            DB.dinner_slots.update_one({"_id": key}, {"$set": {"n": n0}})
        assert r.status_code == 404

    def test_owned_requested_flow(self, guest, host, host2, admin):
        vid = seed_venue(host, "TEST_Dinner")
        r = requests.post(f"{API}/venues/{vid}/dinner", headers=h(guest), json={"date": D2, "time": "20:00", "party": 6}, timeout=T)
        assert r.status_code == 201 and r.json()["status"] == "requested"
        did = r.json()["id"]
        C["dinners"].append(did)
        assert did in {x["id"] for x in requests.get(f"{API}/host/dinners", headers=h(host), timeout=T).json()}
        assert did not in {x["id"] for x in requests.get(f"{API}/host/dinners", headers=h(host2), timeout=T).json()}
        assert requests.get(f"{API}/host/dinners", headers=h(guest), timeout=T).status_code == 403
        assert requests.post(f"{API}/host/dinners/{did}/status", headers=h(host2), json={"status": "confirmed"}, timeout=T).status_code == 404
        assert requests.post(f"{API}/host/dinners/{did}/status", headers=h(host), json={"status": "maybe"}, timeout=T).status_code == 422
        r = requests.post(f"{API}/host/dinners/{did}/status", headers=h(host), json={"status": "confirmed"}, timeout=T)
        assert r.status_code == 200 and r.json()["status"] == "confirmed"
        assert DB.dinners.find_one({"id": did})["status"] == "confirmed"
        # already decided -> 404
        assert requests.post(f"{API}/host/dinners/{did}/status", headers=h(host), json={"status": "declined"}, timeout=T).status_code == 404
        # second request -> declined
        requests.post(f"{API}/me/dinners/{did}/cancel", headers=h(guest), timeout=T)
        r = requests.post(f"{API}/venues/{vid}/dinner", headers=h(guest), json={"date": D2, "time": "20:30", "party": 2}, timeout=T)
        did2 = r.json()["id"]
        C["dinners"].append(did2)
        r = requests.post(f"{API}/host/dinners/{did2}/status", headers=h(host), json={"status": "declined"}, timeout=T)
        assert r.status_code == 200 and DB.dinners.find_one({"id": did2})["status"] == "declined"

    def test_dinner_club_parties(self):
        ev = party_event()
        if not ev:
            pytest.skip("no upcoming event with tables")
        d = ev["date"] if ev["date"].tzinfo else ev["date"].replace(tzinfo=timezone.utc)
        day = (d - timedelta(hours=12)).date().isoformat()
        r = requests.get(f"{API}/dinner-club/parties", params={"date": day}, timeout=T)
        assert r.status_code == 200, r.text
        rows = {e["id"]: e for e in r.json()}
        assert ev["id"] in rows and rows[ev["id"]]["has_tables"] is True and rows[ev["id"]]["title"] == ev["title"]
        assert requests.get(f"{API}/dinner-club/parties", params={"date": "bad"}, timeout=T).status_code == 400


# ---------- Pastry pickup ----------
def partner(name):
    return DB.partners.find_one({"name": name}, {"_id": 0})


class TestPickup:
    def test_slots(self):
        p = partner("Pierre Hermé")
        r = requests.get(f"{API}/partners/{p['id']}/pickup-slots", params={"date": D1}, timeout=T)
        assert r.status_code == 200
        s = r.json()
        assert len(s) == 22 and s[0]["time"] == "08:00" and s[-1]["time"] == "18:30" and all(x["left"] <= 6 for x in s)

    def test_fine_dining_404(self):
        p = partner("Le Bernardin")
        assert requests.get(f"{API}/partners/{p['id']}/pickup-slots", params={"date": D1}, timeout=T).status_code == 404
        assert requests.get(f"{API}/partners/nope/pickup-slots", params={"date": D1}, timeout=T).status_code == 404

    def test_order_cap_cancel_admin(self, guest, admin):
        p = partner("Tartine Bakery")
        base = requests.get(f"{API}/partners/{p['id']}/pickup-slots", params={"date": D2}, timeout=T).json()
        left = {x["time"]: x["left"] for x in base}["10:30"]
        ids = []
        for _ in range(left):
            r = requests.post(f"{API}/partners/{p['id']}/pickup", headers=h(guest), json={"date": D2, "time": "10:30", "lines": [{"item_id": "m0", "qty": 2}]}, timeout=T)
            assert r.status_code == 201, r.text
            assert len(r.json()["code"]) == 6 and r.json()["status"] == "pending_payment" and "_id" not in r.json()
            ids.append(r.json()["id"])
            C["pickups"].append(r.json()["id"])
        slots = {x["time"]: x["left"] for x in requests.get(f"{API}/partners/{p['id']}/pickup-slots", params={"date": D2}, timeout=T).json()}
        assert slots["10:30"] == 0
        r = requests.post(f"{API}/partners/{p['id']}/pickup", headers=h(guest), json={"date": D2, "time": "10:30", "lines": [{"item_id": "m0", "qty": 1}]}, timeout=T)
        assert r.status_code == 409
        assert requests.post(f"{API}/partners/{p['id']}/pickup", headers=h(guest), json={"date": D2, "time": "10:15", "lines": [{"item_id": "m0", "qty": 1}]}, timeout=T).status_code == 400
        # menu shops need menu lines now (free text only for shops without a menu)
        assert requests.post(f"{API}/partners/{p['id']}/pickup", headers=h(guest), json={"date": D2, "time": "10:00", "items": "TEST_ free"}, timeout=T).status_code == 400
        assert requests.post(f"{API}/partners/{p['id']}/pickup", json={"date": D2, "time": "10:00", "items": "xx"}, timeout=T).status_code == 401
        mine = {x["id"]: x for x in requests.get(f"{API}/me/pickups", headers=h(guest), timeout=T).json()}
        assert set(ids) <= set(mine)
        # cancel frees a slot
        assert requests.post(f"{API}/me/pickups/{ids[0]}/cancel", headers=h(guest), timeout=T).json() == {"ok": True}
        assert requests.post(f"{API}/me/pickups/{ids[0]}/cancel", headers=h(guest), timeout=T).status_code == 404
        slots = {x["time"]: x["left"] for x in requests.get(f"{API}/partners/{p['id']}/pickup-slots", params={"date": D2}, timeout=T).json()}
        assert slots["10:30"] == 1
        # simulate the Stripe payment for ids[1] (paid orders are the ones shops/admin see)
        DB.pickups.update_one({"id": ids[1]}, {"$set": {"status": "requested", "paid": True}})
        # admin
        assert requests.get(f"{API}/admin/pickups", headers=h(guest), timeout=T).status_code == 403
        rows = {x["id"] for x in requests.get(f"{API}/admin/pickups", headers=h(admin), timeout=T).json()}
        assert ids[1] in rows and ids[0] not in rows
        assert requests.post(f"{API}/admin/pickups/{ids[1]}/status", headers=h(guest), json={"status": "ready"}, timeout=T).status_code == 403
        r = requests.post(f"{API}/admin/pickups/{ids[1]}/status", headers=h(admin), json={"status": "ready"}, timeout=T)
        assert r.status_code == 200 and DB.pickups.find_one({"id": ids[1]})["status"] == "ready"
        r = requests.post(f"{API}/admin/pickups/{ids[1]}/status", headers=h(admin), json={"status": "picked_up"}, timeout=T)
        assert r.status_code == 200 and DB.pickups.find_one({"id": ids[1]})["status"] == "picked_up"
        assert requests.post(f"{API}/admin/pickups/{ids[1]}/status", headers=h(admin), json={"status": "bogus"}, timeout=T).status_code == 422
        assert requests.post(f"{API}/admin/pickups/nope/status", headers=h(admin), json={"status": "ready"}, timeout=T).status_code == 404
        # picked_up can't be cancelled by the guest
        assert requests.post(f"{API}/me/pickups/{ids[1]}/cancel", headers=h(guest), timeout=T).status_code == 404


# ---------- Smoke ----------
class TestSmoke:
    def test_core(self, guest):
        assert requests.get(f"{API}/venues", timeout=T).status_code == 200
        assert requests.get(f"{API}/events", timeout=T).status_code == 200
        assert requests.get(f"{API}/auth/me", headers=h(guest), timeout=T).json()["email"] == "guest@nocturne.app"
