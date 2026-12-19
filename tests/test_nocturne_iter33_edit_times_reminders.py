"""Iteration 33: retest of edit-event time fixes (date-only shift) and no-bank payout reminders (last_reminder_at)."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import run

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
T = 90
C = {"users": [], "events": [], "ledger": [], "tickets": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
P = lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")).astimezone(timezone.utc)  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(role="guest"):
    email = f"test_i33_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": role, "full_name": "TEST_ I33",
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return r.json()


@pytest.fixture(scope="module")
def S():
    s = {"venue": login("venue@nocturne.app", "VenuePass123!")}
    yield s
    DB.promoter_ledger.delete_many({"id": {"$in": C["ledger"]}})
    DB.withdrawals.delete_many({"user_id": {"$in": C["users"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def _ev(S, minute=30):
    v = DB.venues.find_one({"owner_id": S["venue"]["user"]["id"], "category": {"$ne": "Private Security"},
                            "id": {"$not": {"$regex": "^TEST_"}}}, {"_id": 0})
    start = (NOW() + timedelta(days=10)).replace(hour=22, minute=minute, second=0, microsecond=0)
    body = {"title": "TEST_ I33 Night", "venue_id": v["id"], "date": start.isoformat(), "price": 10,
            "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ desc", "tags": [],
            "doors_at": (start - timedelta(hours=1)).isoformat(), "ends_at": (start + timedelta(hours=5)).isoformat()}
    r = requests.post(f"{API}/events", json=body, headers=h(S["venue"]), timeout=T)
    assert r.status_code in (200, 201), r.text
    C["events"].append(r.json()["id"])
    return r.json()["id"], start


# ---------- Edit event: date-only moves carry doors/ends ----------
class TestEditShift:
    def test_date_only_shift_by_day(self, S):
        eid, start = _ev(S)
        ns = start + timedelta(days=1)
        r = requests.put(f"{API}/host/events/{eid}", json={"date": ns.isoformat()}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        d = requests.get(f"{API}/events/{eid}", timeout=T).json()
        assert P(d["date"]) == ns
        assert P(d["doors_at"]) == ns - timedelta(hours=1)
        assert P(d["ends_at"]) == ns + timedelta(hours=5)

    def test_date_only_shift_back_hours(self, S):
        eid, start = _ev(S)
        ns = start - timedelta(hours=3, minutes=30)
        r = requests.put(f"{API}/host/events/{eid}", json={"date": ns.isoformat()}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        d = r.json()
        assert P(d["date"]) == ns and P(d["doors_at"]) == ns - timedelta(hours=1) and P(d["ends_at"]) == ns + timedelta(hours=5)

    def test_price_only_keeps_minutes(self, S):
        eid, start = _ev(S, minute=30)
        r = requests.put(f"{API}/host/events/{eid}", json={"price": 33}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        d = requests.get(f"{API}/events/{eid}", timeout=T).json()
        assert d["price"] == 33 and P(d["date"]) == start and P(d["doors_at"]) == start - timedelta(hours=1)

    def test_doors_only_with_existing_start(self, S):
        eid, start = _ev(S)
        r = requests.put(f"{API}/host/events/{eid}", json={"doors_at": (start - timedelta(hours=2)).isoformat()}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        d = r.json()
        assert P(d["date"]) == start and P(d["doors_at"]) == start - timedelta(hours=2) and P(d["ends_at"]) == start + timedelta(hours=5)


# ---------- Payout reminders tracked in last_reminder_at ----------
class _UsersProxy:
    def __init__(self, real):
        self.real = real

    def find(self, filt, *a, **k):
        return self.real.find({**filt, "email": {"$regex": "^test_i33_"}}, *a, **k)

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
    from routes import notify, payouts
    from services import emailer
    real, real_bg, real_send = payouts.db, notify.background, emailer.send_email
    sent = []

    async def fake_send(**kw):
        sent.append(kw)

    def fake_bg(coro):
        import asyncio
        asyncio.get_event_loop().create_task(coro)

    payouts.db = _DbProxy(real)
    emailer.send_email = fake_send
    notify.background = fake_bg
    payouts.SENT = sent
    yield payouts
    payouts.db, notify.background, emailer.send_email = real, real_bg, real_send


def _flush():
    import asyncio
    run(asyncio.sleep(0.05))


class TestReminder:
    MON = datetime(2027, 3, 1, 1, tzinfo=timezone.utc)

    def test_reminder_sets_last_reminder_not_payout(self, S, payouts_mod):
        payouts_mod.SENT.clear()
        u = register("promoter")
        uid = u["user"]["id"]
        old = self.MON - timedelta(days=30)
        DB.users.update_one({"id": uid}, {"$set": {"wallet_balance": 33.0, "stripe_payouts_enabled": False, "last_payout_at": old}})
        lid = str(uuid.uuid4())
        C["ledger"].append(lid)
        DB.promoter_ledger.insert_one({"id": lid, "promoter_id": uid, "kind": "ladies", "amount": 17.0, "created_at": self.MON - timedelta(days=3)})
        assert run(payouts_mod.run_payouts(self.MON)) == 0
        _flush()
        usr = DB.users.find_one({"id": uid})
        assert usr["last_reminder_at"].replace(tzinfo=timezone.utc) == self.MON
        assert usr["last_payout_at"].replace(tzinfo=timezone.utc) == old
        assert usr["wallet_balance"] == 33.0
        mail = [m for m in payouts_mod.SENT if m["to"] == u["user"]["email"]]
        assert len(mail) == 1 and "$17.00" in mail[0]["html"]
        # bank connected next Monday -> payout runs; statement still includes the pre-reminder earnings
        DB.users.update_one({"id": uid}, {"$set": {"stripe_payouts_enabled": True}})
        payouts_mod.SENT.clear()
        assert run(payouts_mod.run_payouts(self.MON + timedelta(days=7))) == 1
        _flush()
        mail = [m for m in payouts_mod.SENT if m["to"] == u["user"]["email"]]
        assert len(mail) == 1 and mail[0]["subject"].startswith("Payout sent") and "$17.00" in mail[0]["html"]
        usr = DB.users.find_one({"id": uid})
        assert usr["last_payout_at"].replace(tzinfo=timezone.utc) == self.MON + timedelta(days=7)

    def test_payouts_api_next_payout_unaffected(self, S, payouts_mod):
        u = register("promoter")
        uid = u["user"]["id"]
        DB.users.update_one({"id": uid}, {"$set": {"last_reminder_at": NOW(), "wallet_balance": 20.0}})
        r = requests.get(f"{API}/promoter/payouts", headers=h(u), timeout=T)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["bank_connected"] is False and d["balance"] == 20.0
        # last_payout_at is unset, so next payout is the coming Monday (within 7 days)
        assert P(d["next_payout"]) - NOW() <= timedelta(days=7)
