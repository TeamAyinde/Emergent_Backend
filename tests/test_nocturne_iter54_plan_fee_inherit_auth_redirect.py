"""Iteration 54: retest of iter53 bug fixes — event fee_pct/plan_rank inheritance (create/duplicate/repeat) + biz_active in auth."""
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
IMG = "https://images.unsplash.com/photo-1514525253161-7a46d19cd819?w=1200&q=80"
C = {"users": [], "venues": [], "events": []}


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(role="guest"):
    em = f"test_{uuid.uuid4().hex[:8]}@example.com"
    body = {"email": em, "password": "TestPass123!", "full_name": f"TEST_{role}"}
    if role == "venue_owner":
        body.update(role="venue_owner", membership_tier="venue")
    r = requests.post(f"{API}/auth/register", json=body, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return r.json()


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    if C["events"]:
        DB.events.delete_many({"id": {"$in": C["events"]}})
    if C["venues"]:
        DB.events.delete_many({"venue_id": {"$in": C["venues"]}, "description": "TEST event"})
        DB.venues.delete_many({"id": {"$in": C["venues"]}})
    if C["users"]:
        DB.users.delete_many({"id": {"$in": C["users"]}, "email": {"$regex": "^test_"}})


@pytest.fixture(scope="module")
def owner():
    return login("venue@nocturne.app", "VenuePass123!")


@pytest.fixture(scope="module")
def test_venue(owner):
    # own TEST venue (no followers) so no real users get "new party" pushes
    r = requests.post(f"{API}/host/venues", headers=h(owner), timeout=T,
                      json={"name": "TEST_Iter54Venue", "city": "Los Angeles", "category": "Nightclub", "image_url": IMG, "description": "TEST venue"})
    assert r.status_code == 201, r.text
    C["venues"].append(r.json()["id"])
    return r.json()


@pytest.fixture(scope="module")
def created_event(owner, test_venue):
    r = requests.post(f"{API}/events", headers=h(owner), timeout=T, json={
        "title": "TEST_Iter54Event", "venue_id": test_venue["id"],
        "date": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
        "price": 100.0, "image_url": IMG, "description": "TEST event"})
    assert r.status_code == 201, r.text
    C["events"].append(r.json()["id"])
    return r.json()


# ---------- Auth: biz_active ----------
class TestBizActive:
    def test_register_owner_biz_active_false(self):
        o = register("venue_owner")
        assert o["user"]["role"] == "venue_owner"
        assert o["user"]["biz_active"] is False
        me = requests.get(f"{API}/auth/me", headers=h(o), timeout=T).json()
        assert me["biz_active"] is False

    def test_demo_owner_biz_active_true(self, owner):
        assert owner["user"]["biz_active"] is True
        assert requests.get(f"{API}/auth/me", headers=h(owner), timeout=T).json()["biz_active"] is True

    def test_guest_biz_active_true(self):
        g = login("guest@nocturne.app", "GuestPass123!")
        assert g["user"]["role"] == "guest" and g["user"]["biz_active"] is True


# ---------- Bug 1: fee_pct / plan_rank inheritance ----------
class TestFeeInheritance:
    def test_venue_has_vip_plan(self, test_venue):
        v = DB.venues.find_one({"id": test_venue["id"]})
        assert v["plan_rank"] == 2 and v["fee_pct"] == 0.10, (v.get("plan_rank"), v.get("fee_pct"))

    def test_create_event_inherits(self, created_event):
        ev = DB.events.find_one({"id": created_event["id"]})
        assert ev["fee_pct"] == 0.10 and ev["plan_rank"] == 2
        assert created_event.get("plan_rank") == 2

    def test_duplicate_inherits(self, owner, created_event):
        r = requests.post(f"{API}/host/events/{created_event['id']}/duplicate", headers=h(owner), json={}, timeout=T)
        assert r.status_code == 201, r.text
        C["events"].append(r.json()["id"])
        d = DB.events.find_one({"id": r.json()["id"]})
        assert d["fee_pct"] == 0.10 and d["plan_rank"] == 2

    def test_repeat_inherits(self, owner, created_event):
        r = requests.post(f"{API}/host/events/{created_event['id']}/repeat", headers=h(owner), json={"weeks": 2}, timeout=T)
        assert r.status_code == 200, r.text
        ids = [e["id"] for e in r.json()["events"]]
        C["events"].extend(ids)
        assert r.json()["created"] >= 1
        for d in DB.events.find({"id": {"$in": ids}}):
            assert d["fee_pct"] == 0.10 and d["plan_rank"] == 2, d["id"]

    def test_duplicate_legacy_event_without_fee(self, owner, test_venue):
        """Source event missing fee_pct (legacy) — copy should still get the venue plan fee."""
        r = requests.post(f"{API}/events", headers=h(owner), timeout=T, json={
            "title": "TEST_Iter54Legacy", "venue_id": test_venue["id"],
            "date": (datetime.now(timezone.utc) + timedelta(days=20)).isoformat(),
            "price": 50.0, "image_url": IMG, "description": "TEST event"})
        assert r.status_code == 201
        C["events"].append(r.json()["id"])
        DB.events.update_one({"id": r.json()["id"]}, {"$unset": {"fee_pct": "", "plan_rank": ""}})
        r2 = requests.post(f"{API}/host/events/{r.json()['id']}/duplicate", headers=h(owner), json={}, timeout=T)
        assert r2.status_code == 201, r2.text
        C["events"].append(r2.json()["id"])
        d = DB.events.find_one({"id": r2.json()["id"]})
        assert d.get("fee_pct") == 0.10 and d.get("plan_rank") == 2, (d.get("fee_pct"), d.get("plan_rank"))

    def test_ticket_checkout_uses_10pct(self, created_event):
        g = register("guest")
        r = requests.post(f"{API}/payments/checkout", headers=h(g), timeout=T,
                          json={"kind": "ticket", "event_id": created_event["id"], "quantity": 1, "origin_url": BASE_URL})
        assert r.status_code == 200, r.text
        tx = DB.payment_transactions.find_one({"session_id": r.json()["session_id"]})
        DB.payment_transactions.delete_one({"session_id": r.json()["session_id"]})
        assert tx["total"] == 110.0, tx["total"]
