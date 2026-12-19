"""Iter48: Restaurants board (A health grade + good reviews), Fine Cuisine & Luxe Eateries partners, smoke regression."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
T = 90
SEED_RESTAURANTS = {"Nobu Malibu", "Bestia", "Mastro's Steakhouse", "Catch LA"}
C = {"venues": [], "bookings": [], "feedback": []}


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


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    for vid in C["venues"]:
        DB.venues.delete_one({"id": vid, "name": {"$regex": "^TEST_"}})
    for bid in C["bookings"]:
        DB.partner_bookings.delete_one({"id": bid})
    for fid in C["feedback"]:
        DB.feedback.delete_one({"id": fid})


def restaurants():
    r = requests.get(f"{API}/venues", params={"section": "restaurants"}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


# ---------- Restaurants board ----------
class TestRestaurantsBoard:
    def test_restaurants_section_filters(self):
        data = restaurants()
        names = {v["name"] for v in data}
        assert SEED_RESTAURANTS <= names, names
        for v in data:
            assert v["health_grade"] == "A"
            assert any(w in v["category"].lower() for w in ["restaurant", "eatery", "bistro", "grill", "steakhouse", "trattoria", "brasserie", "dining", "sushi", "kitchen"])
            eff = v["guest_rating"] if v["guest_rating_count"] else v["rating"]
            assert eff >= 4.0
        nobu = next(v for v in data if v["name"] == "Nobu Malibu")
        assert nobu["cuisine"] == "Japanese" and nobu["category"] == "Restaurant"

    def test_all_venues_still_include_restaurants_and_clubs(self):
        r = requests.get(f"{API}/venues", timeout=T)
        assert r.status_code == 200
        names = {v["name"] for v in r.json()}
        assert SEED_RESTAURANTS <= names
        assert len(names) > len(SEED_RESTAURANTS) + 3  # nightlife venues still there
        assert "Club Noire" in names

    def test_unknown_section_returns_all(self):
        r = requests.get(f"{API}/venues", params={"section": "bogus"}, timeout=T)
        assert r.status_code == 200 and len(r.json()) == len(requests.get(f"{API}/venues", timeout=T).json())

    def test_grade_toggle_moves_test_venue(self, host):
        r = requests.post(f"{API}/host/venues", headers=h(host), json={
            "name": f"TEST_Bistro_{uuid.uuid4().hex[:6]}", "city": "Los Angeles", "category": "Restaurant",
            "image_url": "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"}, timeout=T)
        assert r.status_code == 201, r.text
        vid = r.json()["id"]
        C["venues"].append(vid)
        assert vid not in {v["id"] for v in restaurants()}  # no grade yet
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "A", "cuisine": "French"}, timeout=T)
        assert r.status_code == 200, r.text
        assert r.json()["health_grade"] == "A" and r.json()["cuisine"] == "French"
        got = requests.get(f"{API}/venues/{vid}", timeout=T).json()
        assert got["health_grade"] == "A" and got["cuisine"] == "French"
        # host-run restaurants need a first good guest review before they appear (no self-promoted 5.0 at the top)
        assert vid not in {v["id"] for v in restaurants()}
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "B"}, timeout=T)
        assert r.status_code == 200 and r.json()["health_grade"] == "B"
        assert vid not in {v["id"] for v in restaurants()}
        requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "C"}, timeout=T)
        assert vid not in {v["id"] for v in restaurants()}
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": ""}, timeout=T)
        assert r.status_code == 200 and r.json()["health_grade"] == ""
        requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "A"}, timeout=T)
        assert vid not in {v["id"] for v in restaurants()}  # still awaiting its first review
        # category switched to Nightclub -> off the board even with A
        requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"category": "Nightclub"}, timeout=T)
        assert vid not in {v["id"] for v in restaurants()}
        requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"category": "Restaurant"}, timeout=T)
        C["vid"] = vid

    def test_low_guest_reviews_drop_off(self):
        vid = C.get("vid")
        if not vid:
            pytest.skip("no test venue")
        assert vid not in {v["id"] for v in restaurants()}  # unreviewed host venue waits for a review
        DB.venues.update_one({"id": vid}, {"$set": {"grade_verified": True}})  # admin grade check (iter49)
        for _ in range(3):  # guest rating counts from 3 reviews; good ones put it on the board
            good = f"TEST_{uuid.uuid4()}"
            DB.feedback.insert_one({"id": good, "venue_id": vid, "rating": 5, "user_id": f"TEST_{uuid.uuid4()}",
                                    "event_id": f"TEST_{uuid.uuid4()}", "created_at": datetime.now(timezone.utc)})
            C["feedback"].append(good)
        assert vid in {v["id"] for v in restaurants()}
        for _ in range(6):  # low reviews -> average drops below 4.0
            fid = f"TEST_{uuid.uuid4()}"
            DB.feedback.insert_one({"id": fid, "venue_id": vid, "rating": 3, "user_id": f"TEST_{uuid.uuid4()}",
                                    "event_id": f"TEST_{uuid.uuid4()}", "created_at": datetime.now(timezone.utc)})
            C["feedback"].append(fid)
        assert vid not in {v["id"] for v in restaurants()}

    def test_invalid_grade_rejected(self, host):
        vid = C.get("vid")
        if not vid:
            pytest.skip("no test venue")
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "Z"}, timeout=T)
        assert r.status_code == 422
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"cuisine": "x" * 61}, timeout=T)
        assert r.status_code == 422

    def test_guest_cannot_set_grade(self, guest):
        vid = C.get("vid")
        if not vid:
            pytest.skip("no test venue")
        r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(guest), json={"health_grade": "A"}, timeout=T)
        assert r.status_code in (401, 403)


# ---------- Fine Cuisine & Luxe Eateries ----------
class TestFineDining:
    def test_fine_dining_list(self):
        r = requests.get(f"{API}/partners", params={"category": "fine_dining"}, timeout=T)
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 12, len(data)
        for p in data:
            assert p["category"] == "fine_dining"
            assert p["kind"] in {"fine_dining", "bakery", "desserts", "patisserie"}
            assert p["country"] and p["accolade"] and p["price_unit"] == "seat"
        ratings = [p["rating"] for p in data]
        assert ratings == sorted(ratings, reverse=True)
        kinds = {p["kind"] for p in data}
        assert kinds == {"fine_dining", "bakery", "desserts", "patisserie"}

    @pytest.mark.parametrize("kind,n", [("fine_dining", 6), ("bakery", 2), ("desserts", 2), ("patisserie", 2)])
    def test_kind_filter(self, kind, n):
        r = requests.get(f"{API}/partners", params={"category": "fine_dining", "kind": kind}, timeout=T)
        assert r.status_code == 200
        assert len(r.json()) == n and all(p["kind"] == kind for p in r.json())

    @pytest.mark.parametrize("q,expect", [("Paris", {"Guy Savoy", "Ladurée Champs-Élysées", "Pierre Hermé", "Dalloyau"}),
                                          ("Japan", {"Sukiyabashi Jiro"}),
                                          ("New York", {"Le Bernardin", "Dominique Ansel Bakery"}),
                                          ("tartine", {"Tartine Bakery"})])
    def test_where_search(self, q, expect):
        r = requests.get(f"{API}/partners", params={"category": "fine_dining", "q": q}, timeout=T)
        assert r.status_code == 200
        assert {p["name"] for p in r.json()} == expect

    def test_kind_and_q_combined(self):
        r = requests.get(f"{API}/partners", params={"category": "fine_dining", "kind": "patisserie", "q": "france"}, timeout=T)
        assert {p["name"] for p in r.json()} == {"Ladurée Champs-Élysées", "Pierre Hermé"}

    def test_invalid_kind_and_regex_safe(self):
        assert requests.get(f"{API}/partners", params={"category": "fine_dining", "kind": "pizza"}, timeout=T).status_code == 400
        r = requests.get(f"{API}/partners", params={"category": "fine_dining", "q": ".*("}, timeout=T)
        assert r.status_code == 200 and r.json() == []

    def test_other_luxe_categories_unaffected(self):
        r = requests.get(f"{API}/partners", params={"category": "yacht"}, timeout=T)
        assert r.status_code == 200 and len(r.json()) >= 1 and all(p["category"] == "yacht" for p in r.json())
        allp = requests.get(f"{API}/partners", timeout=T).json()
        assert any(p["category"] == "fine_dining" for p in allp) and any(p["category"] != "fine_dining" for p in allp)

    def test_book_laduree_as_guest(self, guest):
        p = requests.get(f"{API}/partners", params={"category": "fine_dining", "q": "Ladurée"}, timeout=T).json()[0]
        assert p["min_level"] == "bronze"
        date = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
        r = requests.post(f"{API}/partner-bookings", headers=h(guest), json={
            "partner_id": p["id"], "date": date, "units": 2, "guests": 2, "notes": "TEST_ booking"}, timeout=T)
        assert r.status_code == 201, r.text
        b = r.json()
        C["bookings"].append(b["id"])
        assert b["category"] == "fine_dining" and b["price_unit"] == "seat" and b["status"] == "requested"
        assert b["base_price"] == round(p["base_price"] * 2, 2) and b["total"] >= b["base_price"]
        mine = requests.get(f"{API}/partner-bookings/mine", headers=h(guest), timeout=T).json()
        assert any(x["id"] == b["id"] for x in mine)

    def test_gold_eatery_level_gate(self, guest):
        me = requests.get(f"{API}/auth/me", headers=h(guest), timeout=T).json()
        p = requests.get(f"{API}/partners", params={"category": "fine_dining", "q": "Guy Savoy"}, timeout=T).json()[0]
        date = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
        r = requests.post(f"{API}/partner-bookings", headers=h(guest), json={"partner_id": p["id"], "date": date, "units": 1, "guests": 1}, timeout=T)
        if r.status_code == 201:
            C["bookings"].append(r.json()["id"])
        if (me.get("level") or me.get("membership_level") or "bronze") in ("bronze", "silver"):
            assert r.status_code == 403, r.status_code


# ---------- Smoke regression ----------
class TestSmoke:
    def test_feed_wallet_host(self, guest, host):
        assert requests.get(f"{API}/events", headers=h(guest), timeout=T).status_code == 200
        assert requests.get(f"{API}/host/venues", headers=h(host), timeout=T).status_code == 200
        assert requests.get(f"{API}/host/events", headers=h(host), timeout=T).status_code == 200
