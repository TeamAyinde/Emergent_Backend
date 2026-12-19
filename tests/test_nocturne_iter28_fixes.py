"""Iteration 28: retest of iteration-27 fixes — check-in authz + ladies payout guard, legacy venue category, invite dedupe count."""
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
PW = "TestPass123!"
C = {"users": [], "events": [], "tickets": [], "staff": []}


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(ladies=False, role="guest"):
    email = f"test_i28_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={
        "email": email, "password": PW, "role": role, "full_name": "TEST_ I28 User",
        "membership_tier": "member", "marketing_opt_in": False, "ladies": ladies})
    assert r.status_code == 201, r.text
    u = r.json()
    C["users"].append(u["user"]["id"])
    return u


@pytest.fixture(scope="module")
def S():
    s = {"promoter": login("promoter@nocturne.app", "PromoterPass123!"), "venue": login("venue@nocturne.app", "VenuePass123!"),
         "admin": login("admin@nocturne.app", "AdminPass123!")}
    pid = s["promoter"]["user"]["id"]
    s["w0"] = DB.users.find_one({"id": pid}).get("wallet_balance", 0)
    s["had_wallet"] = "wallet_balance" in DB.users.find_one({"id": pid})
    yield s
    if s["had_wallet"]:
        DB.users.update_one({"id": pid}, {"$set": {"wallet_balance": s["w0"]}})
    DB.promoter_ledger.delete_many({"ref": {"$in": C["tickets"]}})
    DB.venue_payables.delete_many({"record_id": {"$in": C["tickets"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.door_staff.delete_many({"id": {"$in": C["staff"]}})
    DB.invites.delete_many({"by": {"$in": C["users"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.points_ledger.delete_many({"user_id": {"$in": C["users"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def make_event(S):
    v = DB.venues.find_one({"owner_id": S["venue"]["user"]["id"], "name": "Club Noire"}, {"_id": 0})
    base = DB.events.find_one({"title": "Ladies Night: Free Before Midnight"}, {"_id": 0})
    eid = f"TEST_{uuid.uuid4().hex[:10]}"
    doc = {**base, "id": eid, "title": f"TEST_ I28 {eid}", "venue_id": v["id"], "venue_name": v["name"],
           "tags": ["Ladies Free Guest List"], "price": 40.0, "tickets_sold": 0, "capacity": 100,
           "date": datetime.now(timezone.utc) + timedelta(days=3), "tables": [], "has_tables": False,
           "approval_required": False, "created_by": None}
    doc.pop("checkins", None)
    DB.events.insert_one(doc)
    C["events"].append(eid)
    return eid, v


def lady_ticket(eid):
    lady = register(ladies=True)
    r = requests.post(f"{API}/events/{eid}/join", json={"quantity": 1, "promoter_code": "MARCO1"}, headers=h(lady))
    assert r.status_code == 200, r.text
    t = r.json()["ticket"]
    C["tickets"].append(t["id"])
    assert t["total_paid"] == 0
    return t


# FIX 1: check-in authz + payout guard
class TestCheckinGuard:
    def test_other_venue_owner_forbidden(self, S):
        eid, _ = make_event(S)
        t = lady_ticket(eid)
        other = register(role="venue_owner")
        r = requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(other))
        assert r.status_code == 403, r.text
        assert DB.tickets.find_one({"id": t["id"]})["checked_in"] is False

    def test_other_venue_owner_on_shift_staff_allowed_and_pays(self, S):
        eid, v = make_event(S)
        t = lady_ticket(eid)
        other = register(role="venue_owner")
        sid = f"TEST_{uuid.uuid4().hex[:8]}"
        DB.door_staff.insert_one({"id": sid, "venue_id": v["id"], "user_id": other["user"]["id"], "active": True, "every_night": True})
        C["staff"].append(sid)
        r = requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(other))
        assert r.status_code == 200, r.text
        time.sleep(2)
        assert DB.promoter_ledger.count_documents({"ref": t["id"], "kind": "ladies"}) == 1

    def test_promoter_self_checkin_no_payout(self, S):
        eid, _ = make_event(S)
        t = lady_ticket(eid)
        r = requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(S["promoter"]))
        time.sleep(2)
        assert DB.promoter_ledger.count_documents({"ref": t["id"]}) == 0, f"status {r.status_code}"
        assert DB.venue_payables.count_documents({"record_id": t["id"]}) == 0

    def test_guest_not_staff_forbidden(self, S):
        eid, _ = make_event(S)
        t = lady_ticket(eid)
        g = register()
        assert requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(g)).status_code == 403

    def test_venue_owner_checkin_pays_once(self, S):
        eid, v = make_event(S)
        t = lady_ticket(eid)
        pid = S["promoter"]["user"]["id"]
        w0 = DB.users.find_one({"id": pid}).get("wallet_balance", 0)
        assert requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(S["venue"])).status_code == 200
        time.sleep(2)
        led = list(DB.promoter_ledger.find({"ref": t["id"]}))
        fee = v.get("ladies_fee") or 15.0
        assert len(led) == 1 and led[0]["amount"] == fee
        assert round(DB.users.find_one({"id": pid}).get("wallet_balance", 0) - w0, 2) == fee
        assert requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(S["venue"])).status_code == 400
        time.sleep(1)
        assert DB.promoter_ledger.count_documents({"ref": t["id"]}) == 1

    def test_admin_checkin_pays(self, S):
        eid, _ = make_event(S)
        t = lady_ticket(eid)
        assert requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(S["admin"])).status_code == 200
        time.sleep(2)
        assert DB.promoter_ledger.count_documents({"ref": t["id"]}) == 1


# FIX 2: legacy category saves
class TestVenueLegacyCategory:
    @pytest.mark.parametrize("name", ["Harbor House", "The Ember Room"])
    def test_legacy_category_save(self, S, name):
        v = DB.venues.find_one({"owner_id": S["venue"]["user"]["id"], "name": name}, {"_id": 0})
        snap = {k: v.get(k) for k in ("category", "happy_hours")}
        try:
            r = requests.put(f"{API}/host/venues/{v['id']}/info", json={"category": v["category"], "happy_hours": "TEST_ 5-7pm"}, headers=h(S["venue"]))
            assert r.status_code == 200, r.text
            d = DB.venues.find_one({"id": v["id"]})
            assert d["category"] == v["category"] and d["happy_hours"] == "TEST_ 5-7pm"
            r = requests.put(f"{API}/host/venues/{v['id']}/info", json={"category": "TEST_Bogus"}, headers=h(S["venue"]))
            assert r.status_code == 400
        finally:
            DB.venues.update_one({"id": v["id"]}, {"$set": {"category": snap["category"]}})
            if snap["happy_hours"] is None:
                DB.venues.update_one({"id": v["id"]}, {"$unset": {"happy_hours": ""}})
            else:
                DB.venues.update_one({"id": v["id"]}, {"$set": {"happy_hours": snap["happy_hours"]}})


# MINOR: invite dedupe count + seed section event dates
class TestMinor:
    def test_invite_sent_deduped(self, S):
        eid, _ = make_event(S)
        u = register()
        import sys
        sys.path.insert(0, os.path.dirname(__file__))
        r = requests.post(f"{API}/events/{eid}/invite", json={"emails": ["test_a@example.com", "TEST_A@example.com", "test_b@example.com"]}, headers=h(u))
        assert r.status_code == 200, r.text
        assert r.json()["sent"] == 2
        assert DB.invites.count_documents({"by": u["user"]["id"]}) == 2

    def test_section_events_upcoming(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for title in ["Ladies Night: Free Before Midnight"]:
            e = DB.events.find_one({"title": title, "created_by": None})
            assert e and e["date"] > now - timedelta(hours=12)
