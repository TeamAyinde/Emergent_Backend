"""Iter52: dinner deposits, waitlist for full slots, owner closed days, party-box delivered status."""
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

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
LA = ZoneInfo("America/Los_Angeles")
TODAY = datetime.now(LA).date()
DDEP = (TODAY + timedelta(days=8)).isoformat()    # deposit night
DWAIT = (TODAY + timedelta(days=9)).isoformat()   # waitlist night
DCW = TODAY + timedelta(days=10)                  # closed weekday
DCD = (TODAY + timedelta(days=11)).isoformat()    # closed date
IMG = "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"
C = {"dinners": [], "users": [], "venues": [], "pickups": []}
HELPER = os.path.join(os.path.dirname(__file__), "_dining_helper52.py")


def helper(*args):
    out = subprocess.run([sys.executable, HELPER, *args], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-800:]
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("JSON:")][-1]
    return json.loads(line[5:])


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(name):
    em = f"test_{uuid.uuid4().hex[:8]}@example.com"
    r = requests.post(f"{API}/auth/register", json={"email": em, "password": "TestPass123!", "full_name": name}, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return {**r.json(), "id": r.json()["user"]["id"]}


@pytest.fixture(scope="module")
def host():
    return login("venue@nocturne.app", "VenuePass123!")


@pytest.fixture(scope="module")
def guest():
    g = login("guest@nocturne.app", "GuestPass123!")
    return {**g, "id": g["user"]["id"]}


@pytest.fixture(scope="module")
def u1():
    return register("TEST_Wait52a")


@pytest.fixture(scope="module")
def u2():
    return register("TEST_Wait52b")


@pytest.fixture(scope="module")
def u3():
    return register("TEST_Wait52c")


@pytest.fixture(scope="module")
def venue(host):
    r = requests.post(f"{API}/host/venues", headers=h(host), json={"name": f"TEST_Dinner52_{uuid.uuid4().hex[:6]}", "city": "Los Angeles",
                                                                    "category": "Restaurant", "image_url": IMG}, timeout=T)
    assert r.status_code == 201, r.text
    C["venues"].append(r.json()["id"])
    return r.json()["id"]


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    for did in C["dinners"]:
        DB.dinners.delete_one({"id": did})
    for vid in C["venues"]:
        DB.dinner_slots.delete_many({"_id": {"$regex": f"^{vid}\\|"}})
        DB.dinner_waitlist.delete_many({"venue_id": vid})
        DB.venues.delete_one({"id": vid, "name": {"$regex": "^TEST_"}})
    for oid in C["pickups"]:
        DB.pickups.delete_one({"id": oid})
    DB.payment_transactions.delete_many({"session_id": {"$regex": "^cs_test_TEST52_"}})
    for uid in C["users"]:
        DB.users.delete_one({"id": uid, "full_name": {"$regex": "^TEST_"}})


def settings(host, vid, **kw):
    body = {"open": "17:00", "close": "22:00", "max_tables": 6, **kw}
    return requests.put(f"{API}/host/venues/{vid}/dinner-settings", headers=h(host), json=body, timeout=T)


def reserve(user, vid, date_, time="19:00", party=2):
    r = requests.post(f"{API}/venues/{vid}/dinner", headers=h(user), json={"date": date_, "time": time, "party": party}, timeout=T)
    if r.status_code == 201:
        C["dinners"].append(r.json()["id"])
    return r


def slot_n(vid, d, t):
    return (DB.dinner_slots.find_one({"_id": f"{vid}|{d}|{t}"}) or {}).get("n", 0)


# Owner settings: deposit + closed days validation and persistence
class TestSettings:
    def test_validation(self, host, venue):
        assert settings(host, venue, closed_weekdays=[7]).status_code == 400
        assert settings(host, venue, closed_dates=["2026-13-40"]).status_code == 400
        assert settings(host, venue, closed_dates=["tomorrow"]).status_code == 400
        assert settings(host, venue, deposit_party=13).status_code == 422
        assert settings(host, venue, deposit_amount=600).status_code == 422

    def test_deposit_party_one_rejected(self, host, venue):
        # spec: 0 = off, otherwise 2-12
        assert settings(host, venue, deposit_party=1, deposit_amount=20).status_code in (400, 422)

    def test_save_and_persist(self, host, venue):
        r = settings(host, venue, deposit_party=6, deposit_amount=25, closed_weekdays=[DCW.weekday(), DCW.weekday()], closed_dates=[DCD, DCD])
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["closed_weekdays"] == [DCW.weekday()] and j["closed_dates"] == [DCD] and j["deposit_party"] == 6 and j["deposit_amount"] == 25
        g = requests.get(f"{API}/venues/{venue}/dinner-slots", params={"date": DDEP}, timeout=T).json()
        assert g["closed"] is False and g["settings"]["deposit_party"] == 6 and len(g["slots"]) == 11

    def test_closed_weekday_and_date(self, venue, guest):
        for d in (DCW.isoformat(), DCD):
            g = requests.get(f"{API}/venues/{venue}/dinner-slots", params={"date": d}, timeout=T).json()
            assert g["closed"] is True and g["slots"] == []
            r = reserve(guest, venue, d)
            assert r.status_code == 400 and "closed" in r.text.lower()


# Deposits for big parties
class TestDeposit:
    def test_small_party_no_deposit(self, venue, u3):
        r = reserve(u3, venue, DDEP, "17:30", party=5)
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "requested" and not r.json()["deposit"]
        c = requests.post(f"{API}/payments/checkout", headers=h(u3), json={"kind": "dinner", "request_id": r.json()["id"], "origin_url": BASE_URL}, timeout=T)
        assert c.status_code == 400

    def test_big_party_pay_then_cancel_early_refund(self, venue, guest, host):
        r = reserve(guest, venue, DDEP, "19:00", party=6)
        assert r.status_code == 201, r.text
        j = r.json()
        assert j["status"] == "pending_deposit" and j["deposit"] == 25 and j["deposit_paid"] is False
        assert slot_n(venue, DDEP, "19:00") == 1
        c = requests.post(f"{API}/payments/checkout", headers=h(guest), json={"kind": "dinner", "request_id": j["id"], "origin_url": BASE_URL}, timeout=T)
        assert c.status_code == 200, c.text
        assert "stripe.com" in (c.json().get("url") or "")
        # not in host's list as needing action? the owner should not be notified until paid
        out = helper("pay", j["id"], "cs_test_TEST52_x")
        assert out["error"] is None, out
        assert any("deposit paid" in x["title"] for x in out["calls"])
        d = DB.dinners.find_one({"id": j["id"]})
        assert d["status"] == "requested" and d["deposit_paid"] is True
        again = helper("pay", j["id"], "cs_test_TEST52_y")
        assert again["error"] and "409" in again["error"]
        cx = requests.post(f"{API}/me/dinners/{j['id']}/cancel", headers=h(guest), timeout=T)
        assert cx.status_code == 200 and cx.json()["deposit_refund"] == "refund_pending"
        assert slot_n(venue, DDEP, "19:00") == 0
        mine = [x for x in requests.get(f"{API}/me/dinners", headers=h(guest), timeout=T).json() if x["id"] == j["id"]][0]
        assert mine["deposit_refund"] == "refund_pending" and mine["status"] == "cancelled"

    def test_late_cancel_kept(self, venue, guest, host):
        at = datetime.now(LA) + timedelta(hours=5)
        did = f"TEST52_{uuid.uuid4()}"
        hid = DB.venues.find_one({"id": venue})["owner_id"]
        DB.dinners.insert_one({"id": did, "venue_id": venue, "venue_name": "TEST_", "owner_id": hid, "user_id": guest["id"], "guest_name": "TEST_",
                               "date": at.date().isoformat(), "time": f"{at.hour:02d}:00", "party": 6, "status": "confirmed", "deposit": 25,
                               "deposit_paid": True, "payment_session": "cs_test_TEST52_late", "created_at": datetime.now(timezone.utc)})
        C["dinners"].append(did)
        cx = requests.post(f"{API}/me/dinners/{did}/cancel", headers=h(guest), timeout=T)
        assert cx.status_code == 200 and cx.json()["deposit_refund"] == "kept"

    def test_owner_decline_paid_refunds(self, venue, u1, host):
        r = reserve(u1, venue, DDEP, "20:00", party=8)
        assert r.status_code == 201 and r.json()["status"] == "pending_deposit"
        assert helper("pay", r.json()["id"], "cs_test_TEST52_dec")["error"] is None
        dec = requests.post(f"{API}/host/dinners/{r.json()['id']}/status", headers=h(host), json={"status": "declined"}, timeout=T)
        assert dec.status_code == 200
        d = DB.dinners.find_one({"id": r.json()["id"]})
        assert d["status"] == "declined" and d["deposit_refund"] == "refund_pending"
        assert slot_n(venue, DDEP, "20:00") == 0

    def test_unpaid_lapses_and_frees_slot(self, venue, u2):
        r = reserve(u2, venue, DDEP, "21:00", party=7)
        assert r.status_code == 201 and r.json()["status"] == "pending_deposit"
        assert slot_n(venue, DDEP, "21:00") == 1
        assert helper("release", "5")["result"] == 0  # not yet 30 minutes
        out = helper("release", "31")
        assert out["result"] >= 1
        d = DB.dinners.find_one({"id": r.json()["id"]})
        assert d["status"] == "cancelled" and d.get("lapsed") is True and "active_key" not in d
        assert slot_n(venue, DDEP, "21:00") == 0
        late = helper("pay", r.json()["id"], "cs_test_TEST52_late2")
        assert late["error"] and "409" in late["error"]


# Waitlist for full dinner times
class TestWaitlist:
    def test_full_slot_waitlist_and_notify(self, host, venue, guest, u1, u2, u3):
        assert settings(host, venue, max_tables=1, deposit_party=6, deposit_amount=25).status_code == 200
        first = reserve(guest, venue, DWAIT, "19:30", party=2)
        assert first.status_code == 201, first.text
        assert reserve(u1, venue, DWAIT, "19:30").status_code == 409
        s = requests.get(f"{API}/venues/{venue}/dinner-slots", params={"date": DWAIT}, timeout=T).json()
        assert [x["left"] for x in s["slots"] if x["time"] == "19:30"] == [0]
        w = lambda u: requests.post(f"{API}/venues/{venue}/dinner-waitlist", headers=h(u), json={"date": DWAIT, "time": "19:30", "party": 2}, timeout=T)
        a = w(u1)
        assert a.status_code == 201 and a.json()["position"] == 1
        assert w(u1).json()["position"] == 1  # idempotent
        assert w(u2).json()["position"] == 2
        assert w(u3).json()["position"] == 3
        assert DB.dinner_waitlist.count_documents({"venue_id": venue, "date": DWAIT, "user_id": u1["id"]}) == 1
        lv = requests.delete(f"{API}/venues/{venue}/dinner-waitlist", headers=h(u3), params={"date": DWAIT, "time": "19:30"}, timeout=T)
        assert lv.status_code == 200
        assert DB.dinner_waitlist.count_documents({"venue_id": venue, "user_id": u3["id"]}) == 0
        assert requests.post(f"{API}/venues/{venue}/dinner-waitlist", json={"date": DWAIT, "time": "19:30", "party": 2}, timeout=T).status_code == 401
        out = helper("cancel", first.json()["id"], guest["id"])
        assert out["error"] is None, out
        wl = [c for c in out["calls"] if c["key"] and c["key"].startswith("waitlist-")]
        assert len(wl) == 1 and wl[0]["ids"] == [u1["id"]]
        assert wl[0]["url"] == f"/venue/{venue}?dinner_date={DWAIT}&dinner_time=19:30"
        assert DB.dinner_waitlist.find_one({"venue_id": venue, "user_id": u1["id"]})["notified"] is True
        assert DB.dinner_waitlist.find_one({"venue_id": venue, "user_id": u2["id"]})["notified"] is False
        # waiter books the freed table
        assert reserve(u1, venue, DWAIT, "19:30").status_code == 201

    def test_lapse_and_decline_notify_next(self, host, venue, u2, u3, guest):
        # slot full again (u1 holds it). u3 joins; a big party at 20:30 lapses -> its waiter notified
        big = reserve(u3, venue, DWAIT, "20:30", party=6)
        assert big.status_code == 201 and big.json()["status"] == "pending_deposit"
        requests.post(f"{API}/venues/{venue}/dinner-waitlist", headers=h(u2), json={"date": DWAIT, "time": "20:30", "party": 2}, timeout=T)
        out = helper("release", "31")
        wl = [c for c in out["calls"] if c["key"] and c["key"].startswith("waitlist-")]
        assert [c["ids"] for c in wl] == [[u2["id"]]]
        # decline path: guest books 21:00, someone waits, owner declines -> waiter notified
        r = reserve(guest, venue, DWAIT, "21:00")
        assert r.status_code == 201
        requests.post(f"{API}/venues/{venue}/dinner-waitlist", headers=h(u3), json={"date": DWAIT, "time": "21:00", "party": 2}, timeout=T)
        hid = DB.venues.find_one({"id": venue})["owner_id"]
        out = helper("decline", r.json()["id"], hid)
        wl = [c for c in out["calls"] if c["key"] and c["key"].startswith("waitlist-")]
        assert [c["ids"] for c in wl] == [[u3["id"]]]


# Party box delivered to the table
class TestDelivered:
    def _pickup(self, guest, owner_id, box):
        oid = f"TEST52_{uuid.uuid4()}"
        DB.pickups.insert_one({"id": oid, "code": "TST52", "partner_id": "TEST52_partner", "partner_name": "TEST_ Shop", "user_id": guest["id"],
                               "guest_name": "TEST_", "date": DDEP, "time": "17:00", "items": "1× Box", "lines": [], "total": 40, "paid": True,
                               "owner_id": owner_id, "table_booking_id": "TEST52_tb" if box else None,
                               "table_note": "Party box for table T9 · TEST_ at TEST_ Club" if box else None, "status": "requested",
                               "created_at": datetime.now(timezone.utc)})
        C["pickups"].append(oid)
        return oid

    def test_delivered_rules(self, host, guest, venue):
        hid = DB.venues.find_one({"id": venue})["owner_id"]
        box, plain = self._pickup(guest, hid, True), self._pickup(guest, hid, False)
        r = requests.post(f"{API}/host/pickups/{box}/status", headers=h(host), json={"status": "delivered"}, timeout=T)
        assert r.status_code == 200 and r.json()["status"] == "delivered"
        assert DB.pickups.find_one({"id": box})["status"] == "delivered"
        r = requests.post(f"{API}/host/pickups/{plain}/status", headers=h(host), json={"status": "delivered"}, timeout=T)
        assert r.status_code == 400
        assert DB.pickups.find_one({"id": plain})["status"] == "requested"
        rows = {x["id"]: x for x in requests.get(f"{API}/host/pickups", headers=h(host), timeout=T).json()}
        assert rows[box]["status"] == "delivered"

    def test_delivered_push(self, guest):
        box = self._pickup(guest, None, True)
        out = helper("pickup_status", box, "delivered")
        assert out["error"] is None
        assert [c for c in out["calls"] if c["key"] == f"boxdelivered-{box}" and c["ids"] == [guest["id"]]]
