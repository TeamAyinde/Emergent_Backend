"""Iteration 31: promoter payouts (history + schedule + run_payouts), security balance, event doors/end times, door guest card."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import run, simulate_paid

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
PW = "TestPass123!"
T = 90
C = {"users": [], "sec": [], "sessions": [], "events": [], "tickets": [], "withdrawals": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(role="guest"):
    email = f"test_i31_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": PW, "role": role, "full_name": "TEST_ I31",
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return r.json()


@pytest.fixture(scope="module")
def S():
    s = {k: login(f"{k}@nocturne.app", pw) for k, pw in
         (("guest", "GuestPass123!"), ("promoter", "PromoterPass123!"), ("venue", "VenuePass123!"), ("admin", "AdminPass123!"))}
    p = DB.users.find_one({"email": "promoter@nocturne.app"}, {"_id": 0, "payout_schedule": 1, "last_payout_at": 1, "wallet_balance": 1})
    yield s
    # restore seed promoter payout fields
    restore = {k: p[k] for k in ("payout_schedule", "last_payout_at", "wallet_balance") if k in p}
    unset = {k: "" for k in ("payout_schedule", "last_payout_at") if k not in p}
    DB.users.update_one({"email": "promoter@nocturne.app"}, {"$set": restore, **({"$unset": unset} if unset else {})})
    DB.withdrawals.delete_many({"user_id": {"$in": C["users"]}})
    DB.payment_transactions.delete_many({"session_id": {"$in": C["sessions"]}})
    DB.venue_payables.delete_many({"record_id": {"$in": C["sec"] + [f"{r}:balance" for r in C["sec"]]}})
    DB.security_requests.delete_many({"id": {"$in": C["sec"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


# ---------- Promoter payouts API ----------
class TestPayoutsApi:
    def test_payouts_shape(self, S):
        r = requests.get(f"{API}/promoter/payouts", headers=h(S["promoter"]), timeout=T)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["schedule"] in ("weekly", "biweekly")
        assert datetime.fromisoformat(d["next_payout"].replace("Z", "+00:00")).weekday() == 0
        assert isinstance(d["balance"], (int, float)) and isinstance(d["bank_connected"], bool)
        assert isinstance(d["months"], list) and isinstance(d["payouts"], list)
        for m in d["months"]:
            assert {"month", "ladies", "tickets", "tables", "total", "paid_out"} <= set(m)
            assert abs(m["total"] - (m["ladies_earnings"] + m["ticket_earnings"] + m["table_earnings"])) < 0.02

    def test_payouts_role_gate(self, S):
        assert requests.get(f"{API}/promoter/payouts", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/promoter/payouts", headers=h(S["venue"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/promoter/payouts", headers=h(S["admin"]), timeout=T).status_code == 200
        assert requests.get(f"{API}/promoter/payouts", timeout=T).status_code == 401

    def test_set_schedule_persists(self, S):
        r = requests.put(f"{API}/promoter/payout-schedule", json={"schedule": "biweekly"}, headers=h(S["promoter"]), timeout=T)
        assert r.status_code == 200 and r.json()["schedule"] == "biweekly"
        assert requests.get(f"{API}/promoter/payouts", headers=h(S["promoter"]), timeout=T).json()["schedule"] == "biweekly"
        assert requests.put(f"{API}/promoter/payout-schedule", json={"schedule": "daily"}, headers=h(S["promoter"]), timeout=T).status_code == 422
        assert requests.put(f"{API}/promoter/payout-schedule", json={"schedule": "weekly"}, headers=h(S["guest"]), timeout=T).status_code == 403
        requests.put(f"{API}/promoter/payout-schedule", json={"schedule": "weekly"}, headers=h(S["promoter"]), timeout=T)

    def test_month_history_counts(self, S):
        u = register("promoter")
        uid = u["user"]["id"]
        when = datetime(2026, 10, 10, 12, tzinfo=timezone.utc)
        DB.promoter_ledger.insert_many([{"id": f"TEST_{uuid.uuid4().hex}", "promoter_id": uid, "kind": "ladies", "amount": 5.0, "created_at": when},
                                        {"id": f"TEST_{uuid.uuid4().hex}", "promoter_id": uid, "kind": "table", "amount": 20.0, "created_at": when}])
        tid = str(uuid.uuid4())
        C["tickets"].append(tid)
        DB.tickets.insert_one({"id": tid, "event_id": "TEST_none", "user_id": uid, "promoter_id": uid, "quantity": 3,
                               "promoter_earning": 7.5, "created_at": when})
        wid = str(uuid.uuid4())
        DB.withdrawals.insert_one({"id": wid, "user_id": uid, "user_name": "x", "amount": 10, "fee": 2, "net": 8.0, "status": "paid",
                                   "scheduled": True, "created_at": when})
        try:
            d = requests.get(f"{API}/promoter/payouts", headers=h(u), timeout=T).json()
            m = next(x for x in d["months"] if x["month"] == "2026-10")
            assert (m["ladies"], m["tables"], m["tickets"]) == (1, 1, 3)
            assert m["total"] == 32.5 and m["paid_out"] == 8.0
            assert d["payouts"][0]["id"] == wid and d["payouts"][0]["scheduled"] is True
        finally:
            DB.promoter_ledger.delete_many({"promoter_id": uid})


# ---------- run_payouts (in-process, scoped to TEST_ users only) ----------
class _UsersProxy:
    def __init__(self, real):
        self.real = real

    def find(self, filt, *a, **k):
        return self.real.find({**filt, "email": {"$regex": "^test_i31_"}}, *a, **k)

    def __getattr__(self, n):
        return getattr(self.real, n)


class _DbProxy:
    def __init__(self, real):
        self.real, self.users = real, _UsersProxy(real.users)

    def __getattr__(self, n):
        return getattr(self.real, n)


@pytest.fixture(scope="module")
def payouts_mod():
    sys.path.insert(0, "/app/backend")
    import server  # noqa: F401
    from routes import payouts
    real = payouts.db
    payouts.db = _DbProxy(real)
    yield payouts
    payouts.db = real


class TestRunPayouts:
    def test_monday_pays_and_gap(self, S, payouts_mod):
        u = register("promoter")
        uid = u["user"]["id"]
        DB.users.update_one({"id": uid}, {"$set": {"wallet_balance": 50.0, "stripe_payouts_enabled": True}})
        mon = datetime(2027, 1, 4, 1, tzinfo=timezone.utc)
        assert mon.weekday() == 0
        assert run(payouts_mod.run_payouts(mon - timedelta(days=1))) == 0  # Sunday: nothing
        assert run(payouts_mod.run_payouts(mon)) == 1
        w = list(DB.withdrawals.find({"user_id": uid}, {"_id": 0}))
        assert len(w) == 1 and w[0]["scheduled"] is True and w[0]["amount"] == 50.0
        usr = DB.users.find_one({"id": uid})
        assert usr["wallet_balance"] == 0
        DB.users.update_one({"id": uid}, {"$set": {"wallet_balance": 20.0}})
        assert run(payouts_mod.run_payouts(mon)) == 0  # same day again
        assert run(payouts_mod.run_payouts(mon + timedelta(days=7))) == 1  # next Monday weekly
        # manual withdraw path still works
        DB.users.update_one({"id": uid}, {"$set": {"wallet_balance": 10.0}})
        r = requests.post(f"{API}/promoter/withdraw", json={"amount": 10}, headers=h(u), timeout=T)
        assert r.status_code == 200, r.text
        assert r.json()["withdrawn"] == 10.0
        mw = DB.withdrawals.find_one({"id": r.json()["id"]})
        assert mw["scheduled"] is False
        assert requests.post(f"{API}/promoter/withdraw", json={"amount": 10}, headers=h(u), timeout=T).status_code == 400

    def test_biweekly_and_min(self, S, payouts_mod):
        u = register("promoter")
        uid = u["user"]["id"]
        mon = datetime(2027, 2, 1, 1, tzinfo=timezone.utc)
        DB.users.update_one({"id": uid}, {"$set": {"wallet_balance": 30.0, "payout_schedule": "biweekly", "last_payout_at": mon, "stripe_payouts_enabled": True}})
        assert run(payouts_mod.run_payouts(mon + timedelta(days=7))) == 0  # only 1 week
        assert run(payouts_mod.run_payouts(mon + timedelta(days=14))) == 1
        low = register("promoter")
        DB.users.update_one({"id": low["user"]["id"]}, {"$set": {"wallet_balance": 2.5, "stripe_payouts_enabled": True}})
        assert run(payouts_mod.run_payouts(mon + timedelta(days=21))) == 0  # below $3 minimum
        assert DB.users.find_one({"id": low["user"]["id"]})["wallet_balance"] == 2.5

    def test_next_payout_logic(self, payouts_mod):
        tue = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
        n = payouts_mod.next_payout("weekly", None, tue)
        assert n.date().isoformat() == "2026-12-21"
        n2 = payouts_mod.next_payout("biweekly", datetime(2026, 12, 14, 1, tzinfo=timezone.utc), tue)
        assert n2.date().isoformat() == "2026-12-28"


# ---------- Security balance ----------
def _sec_paid_deposit(S, u, price=1000):
    prov = DB.venues.find_one({"category": "Private Security", "owner_id": S["venue"]["user"]["id"]}, {"_id": 0})
    body = {"provider_id": prov["id"], "date": (NOW() + timedelta(days=5)).isoformat(), "location": "TEST_ 31 Main St", "guards": 2, "hours": 4}
    rid = requests.post(f"{API}/security/requests", json=body, headers=h(u), timeout=T).json()["id"]
    C["sec"].append(rid)
    requests.put(f"{API}/security/requests/{rid}/quote", json={"price": price}, headers=h(S["venue"]), timeout=T)
    requests.put(f"{API}/security/requests/{rid}/accept", headers=h(u), timeout=T)
    return rid, prov


def _checkout(u, rid):
    return requests.post(f"{API}/payments/checkout", json={"kind": "security", "request_id": rid, "origin_url": BASE_URL}, headers=h(u), timeout=T)


class TestSecurityBalance:
    def test_complete_and_pay_balance(self, S):
        u, stranger = register(), register()
        rid, prov = _sec_paid_deposit(S, u)
        # complete before deposit paid -> 400
        assert requests.put(f"{API}/security/requests/{rid}/complete", headers=h(S["venue"]), timeout=T).status_code == 400
        d = _checkout(u, rid).json()
        C["sessions"].append(d["session_id"])
        simulate_paid(d["session_id"])
        assert requests.put(f"{API}/security/requests/{rid}/complete", headers=h(stranger), timeout=T).status_code in (403, 404)
        assert requests.put(f"{API}/security/requests/{rid}/complete", headers=h(S["promoter"]), timeout=T).status_code in (403, 404)
        r = requests.put(f"{API}/security/requests/{rid}/complete", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "completed" and r.json()["balance_due"] == 750.0
        assert requests.put(f"{API}/security/requests/{rid}/complete", headers=h(S["venue"]), timeout=T).status_code == 400
        assert _checkout(stranger, rid).status_code == 404
        b = _checkout(u, rid)
        assert b.status_code == 200, b.text
        bd = b.json()
        C["sessions"].append(bd["session_id"])
        assert bd["amount"] == 750.0 and "stripe.com" in (bd.get("url") or "")
        simulate_paid(bd["session_id"])
        sr = DB.security_requests.find_one({"id": rid}, {"_id": 0})
        assert sr["status"] == "paid" and sr["balance"]["amount"] == 750.0 and sr["deposit"]["amount"] == 250.0
        pay = list(DB.venue_payables.find({"record_id": f"{rid}:balance"}, {"_id": 0}))
        assert len(pay) == 1 and pay[0]["amount"] == 675.0 and pay[0]["venue_id"] == prov["id"]
        simulate_paid(bd["session_id"])  # idempotent
        assert DB.venue_payables.count_documents({"record_id": f"{rid}:balance"}) == 1
        assert DB.venue_payables.count_documents({"record_id": rid}) == 1
        r3 = _checkout(u, rid)
        assert r3.status_code == 400
        listed = next(x for x in requests.get(f"{API}/security/requests", headers=h(u), timeout=T).json() if x["id"] == rid)
        assert listed["status"] == "paid"

    def test_complete_unknown(self, S):
        assert requests.put(f"{API}/security/requests/nope-{uuid.uuid4()}/complete", headers=h(S["venue"]), timeout=T).status_code == 404


# ---------- Event doors / end times ----------
def _venue(S):
    return DB.venues.find_one({"owner_id": S["venue"]["user"]["id"], "category": {"$ne": "Private Security"},
                               "id": {"$not": {"$regex": "^TEST_"}}}, {"_id": 0})


def _ev(S, **kw):
    start = (NOW() + timedelta(days=10)).replace(hour=22, minute=0, second=0, microsecond=0)
    body = {"title": "TEST_ I31 Night", "venue_id": _venue(S)["id"], "date": start.isoformat(), "price": 0,
            "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ desc", "tags": []}
    body.update({k: (v(start).isoformat() if callable(v) else v) for k, v in kw.items()})
    r = requests.post(f"{API}/events", json=body, headers=h(S["venue"]), timeout=T)
    if r.status_code in (200, 201):
        C["events"].append(r.json()["id"])
    return r, start


class TestEventTimes:
    def test_valid_times_roundtrip(self, S):
        r, start = _ev(S, doors_at=lambda s: s - timedelta(hours=1), ends_at=lambda s: s + timedelta(hours=5))
        assert r.status_code in (200, 201), r.text
        eid = r.json()["id"]
        d = requests.get(f"{API}/events/{eid}", timeout=T).json()
        p = lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")).replace(tzinfo=timezone.utc)  # noqa: E731
        assert p(d["doors_at"]) == start - timedelta(hours=1) and p(d["ends_at"]) == start + timedelta(hours=5)
        lst = requests.get(f"{API}/events", timeout=T).json()
        e = next((x for x in lst if x["id"] == eid), None)
        assert e is None or e.get("doors_at")

    def test_invalid_times(self, S):
        assert _ev(S, doors_at=lambda s: s - timedelta(hours=7))[0].status_code == 400
        assert _ev(S, doors_at=lambda s: s + timedelta(minutes=30))[0].status_code == 400
        assert _ev(S, ends_at=lambda s: s)[0].status_code == 400
        assert _ev(S, ends_at=lambda s: s + timedelta(hours=25))[0].status_code == 400
        r, _ = _ev(S)  # times optional
        assert r.status_code in (200, 201) and r.json().get("doors_at") is None


# ---------- Door guest card fields ----------
class TestGuestSearchCard:
    def test_guest_fields(self, S):
        v = _venue(S)
        g = register()
        DB.users.update_one({"id": g["user"]["id"]}, {"$set": {"photo_url": "https://example.com/p.jpg", "bio": "TEST_ bio", "city": "Miami", "ladies": True}})
        eid = f"TEST_{uuid.uuid4().hex[:10]}"
        DB.events.insert_one({"id": eid, "title": "TEST_ I31 door", "venue_id": v["id"], "venue_name": v["name"], "city": "LA",
                              "date": NOW() + timedelta(hours=3), "price": 0, "tags": [], "tickets_sold": 0, "created_at": NOW(),
                              "min_level": "bronze", "capacity": 20, "plus_one_limit": 7, "tables": [], "created_by": S["venue"]["user"]["id"],
                              "image_url": "", "summary_sent": True})
        C["events"].append(eid)
        tid = str(uuid.uuid4())
        C["tickets"].append(tid)
        DB.tickets.insert_one({"id": tid, "event_id": eid, "user_id": g["user"]["id"], "quantity": 1, "checked_in": False,
                               "ladies_free": True, "created_at": NOW()})
        r = requests.get(f"{API}/host/events/{eid}/guests", params={"q": "test_i31"}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        hit = next(x for x in r.json() if x["ticket_id"] == tid)
        assert hit["photo_url"] == "https://example.com/p.jpg" and hit["bio"] == "TEST_ bio" and hit["city"] == "Miami"
        assert hit["ladies"] is True and hit["ladies_free"] is True
        assert requests.get(f"{API}/host/events/{eid}/guests", params={"q": "test_i31"}, headers=h(S["guest"]), timeout=T).status_code in (403, 404)
