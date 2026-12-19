"""Iteration 32: security provider reviews, edit published events, door guest notes, payout statement/reminder emails."""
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
PW = "TestPass123!"
T = 90
C = {"users": [], "sec": [], "events": [], "tickets": [], "ledger": [], "venues": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
P = lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")).astimezone(timezone.utc)  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(role="guest"):
    email = f"test_i32_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": PW, "role": role, "full_name": "TEST_ I32",
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return r.json()


@pytest.fixture(scope="module")
def S():
    s = {k: login(f"{k}@nocturne.app", pw) for k, pw in
         (("guest", "GuestPass123!"), ("promoter", "PromoterPass123!"), ("venue", "VenuePass123!"), ("admin", "AdminPass123!"))}
    yield s
    DB.security_reviews.delete_many({"request_id": {"$in": C["sec"]}})
    DB.security_requests.delete_many({"id": {"$in": C["sec"]}})
    DB.guest_notes.delete_many({"user_id": {"$in": C["users"]}})
    DB.door_staff.delete_many({"user_id": {"$in": C["users"]}})
    DB.promoter_ledger.delete_many({"id": {"$in": C["ledger"]}})
    DB.withdrawals.delete_many({"user_id": {"$in": C["users"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def _venue(S):
    return DB.venues.find_one({"owner_id": S["venue"]["user"]["id"], "category": {"$ne": "Private Security"},
                               "id": {"$not": {"$regex": "^TEST_"}}}, {"_id": 0})


# ---------- Security provider reviews ----------
def _sec_request(S, u):
    prov = DB.venues.find_one({"category": "Private Security", "owner_id": S["venue"]["user"]["id"]}, {"_id": 0})
    body = {"provider_id": prov["id"], "date": (NOW() + timedelta(days=5)).isoformat(), "location": "TEST_ 32 Main St", "guards": 2, "hours": 4}
    r = requests.post(f"{API}/security/requests", json=body, headers=h(u), timeout=T)
    assert r.status_code in (200, 201), r.text
    rid = r.json()["id"]
    C["sec"].append(rid)
    return rid, prov


class TestSecurityReviews:
    def test_review_flow(self, S):
        u, other = register(), register()
        rid, prov = _sec_request(S, u)
        before = requests.get(f"{API}/venues/{prov['id']}/reviews", timeout=T).json()
        # not paid -> 400
        r = requests.post(f"{API}/security/requests/{rid}/review", json={"stars": 5}, headers=h(u), timeout=T)
        assert r.status_code == 400, r.text
        DB.security_requests.update_one({"id": rid}, {"$set": {"status": "paid"}})
        # other users -> 404 (incl. provider owner)
        assert requests.post(f"{API}/security/requests/{rid}/review", json={"stars": 5}, headers=h(other), timeout=T).status_code == 404
        assert requests.post(f"{API}/security/requests/{rid}/review", json={"stars": 5}, headers=h(S["venue"]), timeout=T).status_code == 404
        # validation
        for bad in ({"stars": 0}, {"stars": 6}, {"stars": 3, "comment": "x" * 501}):
            assert requests.post(f"{API}/security/requests/{rid}/review", json=bad, headers=h(u), timeout=T).status_code == 422
        r = requests.post(f"{API}/security/requests/{rid}/review", json={"stars": 4, "comment": "  TEST_ great team  "}, headers=h(u), timeout=T)
        assert r.status_code == 201, r.text
        assert r.json()["review"]["stars"] == 4 and r.json()["review"]["comment"] == "TEST_ great team"
        # second -> 400
        assert requests.post(f"{API}/security/requests/{rid}/review", json={"stars": 1}, headers=h(u), timeout=T).status_code == 400
        assert DB.security_reviews.count_documents({"request_id": rid}) == 1
        # listed on request
        listed = next(x for x in requests.get(f"{API}/security/requests", headers=h(u), timeout=T).json() if x["id"] == rid)
        assert listed["review"]["stars"] == 4
        # public reviews
        pub = requests.get(f"{API}/venues/{prov['id']}/reviews", timeout=T)
        assert pub.status_code == 200
        d = pub.json()
        assert d["count"] == before["count"] + 1
        mine = next(x for x in d["reviews"] if x["request_id"] == rid)
        assert "user_id" not in mine and mine["stars"] == 4 and mine["name"] == "TEST_"
        assert isinstance(d["average"], float) and 1 <= d["average"] <= 5

    def test_reviews_empty_and_unknown(self):
        d = requests.get(f"{API}/venues/nope-{uuid.uuid4()}/reviews", timeout=T).json()
        assert d == {"average": None, "count": 0, "reviews": []}
        assert requests.post(f"{API}/security/requests/nope/review", json={"stars": 3},
                             headers=h(register()), timeout=T).status_code == 404


# ---------- Edit published events ----------
def _ev(S, **kw):
    start = (NOW() + timedelta(days=10)).replace(hour=22, minute=0, second=0, microsecond=0)
    body = {"title": "TEST_ I32 Night", "venue_id": _venue(S)["id"], "date": start.isoformat(), "price": 10,
            "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ desc", "tags": [],
            "doors_at": (start - timedelta(hours=1)).isoformat(), "ends_at": (start + timedelta(hours=5)).isoformat()}
    body.update(kw)
    r = requests.post(f"{API}/events", json=body, headers=h(S["venue"]), timeout=T)
    assert r.status_code in (200, 201), r.text
    C["events"].append(r.json()["id"])
    return r.json()["id"], start


class TestEditEvent:
    def test_edit_fields_persist(self, S):
        eid, start = _ev(S)
        body = {"title": "  TEST_ I32 Edited  ", "description": "TEST_ new", "price": 25.5, "capacity": 150,
                "image_url": "https://images.unsplash.com/photo-1470225620780-dba8ba36b745"}
        r = requests.put(f"{API}/host/events/{eid}", json=body, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        d = requests.get(f"{API}/events/{eid}", timeout=T).json()
        assert d["title"] == "TEST_ I32 Edited" and d["price"] == 25.5 and d["capacity"] == 150
        assert d["description"] == "TEST_ new" and d["image_url"].endswith("dba8ba36b745")
        # times untouched by a details-only edit
        assert P(d["date"]) == start and P(d["doors_at"]) == start - timedelta(hours=1) and P(d["ends_at"]) == start + timedelta(hours=5)

    def test_edit_times(self, S):
        eid, start = _ev(S)
        ns = start + timedelta(days=1, hours=1)
        r = requests.put(f"{API}/host/events/{eid}", json={"date": ns.isoformat(), "doors_at": (ns - timedelta(minutes=30)).isoformat(),
                                                            "ends_at": (ns + timedelta(hours=8)).isoformat()}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        d = requests.get(f"{API}/events/{eid}", timeout=T).json()
        assert P(d["date"]) == ns and P(d["doors_at"]) == ns - timedelta(minutes=30) and P(d["ends_at"]) == ns + timedelta(hours=8)
        r = requests.put(f"{API}/host/events/{eid}", json={"clear_ends": True}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json().get("ends_at") is None
        assert requests.get(f"{API}/events/{eid}", timeout=T).json().get("ends_at") is None

    def test_edit_validation(self, S):
        eid, start = _ev(S)
        v = h(S["venue"])
        cases = [{"image_url": "http://x.com/a.jpg"}, {"date": (NOW() - timedelta(hours=1)).isoformat()},
                 {"doors_at": (start - timedelta(hours=7)).isoformat()}, {"doors_at": (start + timedelta(minutes=5)).isoformat()},
                 {"ends_at": start.isoformat()}, {"ends_at": (start + timedelta(hours=25)).isoformat()}, {"title": "   "}]
        for c in cases:
            r = requests.put(f"{API}/host/events/{eid}", json=c, headers=v, timeout=T)
            assert r.status_code == 400, (c, r.status_code, r.text)
        assert requests.put(f"{API}/host/events/{eid}", json={"price": -1}, headers=v, timeout=T).status_code == 422
        DB.events.update_one({"id": eid}, {"$set": {"tickets_sold": 5}})
        r = requests.put(f"{API}/host/events/{eid}", json={"capacity": 3}, headers=v, timeout=T)
        assert r.status_code == 400 and "5" in r.text
        assert requests.put(f"{API}/host/events/{eid}", json={"capacity": 5}, headers=v, timeout=T).status_code == 200

    def test_edit_permissions(self, S):
        eid, _ = _ev(S)
        other_owner = register("venue_owner")
        for u in (S["guest"], S["promoter"], other_owner):
            r = requests.put(f"{API}/host/events/{eid}", json={"price": 1}, headers=h(u), timeout=T)
            assert r.status_code == 403, r.text
        assert requests.put(f"{API}/host/events/nope-{uuid.uuid4()}", json={"price": 1}, headers=h(S["venue"]), timeout=T).status_code == 404
        r = requests.put(f"{API}/host/events/{eid}", json={"price": 12}, headers=h(S["admin"]), timeout=T)
        assert r.status_code == 200 and r.json()["price"] == 12

    def test_move_start_only_keeps_valid(self, S):
        """Moving only `date` keeps old absolute doors time -> rejected if now >6h away (API quirk, frontend always sends doors)."""
        eid, start = _ev(S)
        r = requests.put(f"{API}/host/events/{eid}", json={"date": (start + timedelta(minutes=30)).isoformat()}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text


# ---------- Door guest notes ----------
def _door_event(S, v, hours=3):
    eid = f"TEST_{uuid.uuid4().hex[:10]}"
    DB.events.insert_one({"id": eid, "title": "TEST_ I32 door", "venue_id": v["id"], "venue_name": v["name"], "city": "LA",
                          "date": NOW() + timedelta(hours=hours), "price": 0, "tags": [], "tickets_sold": 0, "created_at": NOW(),
                          "min_level": "bronze", "capacity": 20, "plus_one_limit": 7, "tables": [], "created_by": S["venue"]["user"]["id"],
                          "image_url": "", "summary_sent": True})
    C["events"].append(eid)
    return eid


def _ticket(eid, uid):
    tid = str(uuid.uuid4())
    C["tickets"].append(tid)
    DB.tickets.insert_one({"id": tid, "event_id": eid, "user_id": uid, "quantity": 1, "checked_in": False, "created_at": NOW()})
    return tid


class TestGuestNotes:
    def test_notes(self, S):
        v = _venue(S)
        g = register()
        e1, e2 = _door_event(S, v), _door_event(S, v, hours=27)
        t1, t2 = _ticket(e1, g["user"]["id"]), _ticket(e2, g["user"]["id"])
        url = f"{API}/host/events/{e1}/guests/{t1}/note"
        r = requests.put(url, json={"note": "  TEST_ regular, VIP booth  "}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json()["note"] == "TEST_ regular, VIP booth", r.text
        hits = requests.get(f"{API}/host/events/{e2}/guests", params={"q": "test_i32"}, headers=h(S["venue"]), timeout=T).json()
        assert next(x for x in hits if x["ticket_id"] == t2)["note"] == "TEST_ regular, VIP booth"
        # permissions
        for u in (S["guest"], S["promoter"], g):
            assert requests.put(url, json={"note": "x"}, headers=h(u), timeout=T).status_code == 403
        staff = register()
        DB.door_staff.insert_one({"id": str(uuid.uuid4()), "venue_id": v["id"], "user_id": staff["user"]["id"], "active": True, "every_night": True})
        r = requests.put(url, json={"note": "TEST_ by staff"}, headers=h(staff), timeout=T)
        assert r.status_code == 200, r.text
        off = register()
        DB.door_staff.insert_one({"id": str(uuid.uuid4()), "venue_id": v["id"], "user_id": off["user"]["id"], "active": True,
                                  "every_night": False, "shift_event_ids": [e2]})
        assert requests.put(url, json={"note": "x"}, headers=h(off), timeout=T).status_code == 403
        assert requests.put(f"{API}/host/events/{e2}/guests/{t2}/note", json={"note": "TEST_ off shift ok"}, headers=h(off), timeout=T).status_code == 200
        # validation / 404
        assert requests.put(url, json={"note": "x" * 301}, headers=h(S["venue"]), timeout=T).status_code == 422
        assert requests.put(f"{API}/host/events/{e1}/guests/nope/note", json={"note": "x"}, headers=h(S["venue"]), timeout=T).status_code == 404
        assert requests.put(f"{API}/host/events/{e1}/guests/{t2}/note", json={"note": "x"}, headers=h(S["venue"]), timeout=T).status_code == 404
        assert requests.put(f"{API}/host/events/nope/guests/{t1}/note", json={"note": "x"}, headers=h(S["venue"]), timeout=T).status_code == 404
        # admin + clearing
        assert requests.put(url, json={"note": ""}, headers=h(S["admin"]), timeout=T).status_code == 200
        hits = requests.get(f"{API}/host/events/{e1}/guests", params={"q": "test_i32"}, headers=h(S["venue"]), timeout=T).json()
        assert next(x for x in hits if x["ticket_id"] == t1)["note"] is None
        # guest never sees notes on their own ticket
        mine = requests.get(f"{API}/tickets/me", headers=h(g), timeout=T)
        assert "TEST_ off shift ok" not in mine.text


# ---------- Payout emails (in-process, scoped to TEST_ i32 users only) ----------
class _UsersProxy:
    def __init__(self, real):
        self.real = real

    def find(self, filt, *a, **k):
        return self.real.find({**filt, "email": {"$regex": "^test_i32_"}}, *a, **k)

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
        run_coro = coro
        import asyncio
        asyncio.get_event_loop().create_task(run_coro)

    payouts.db = _DbProxy(real)
    emailer.send_email = fake_send
    notify.background = fake_bg
    payouts.SENT = sent
    yield payouts
    payouts.db, notify.background, emailer.send_email = real, real_bg, real_send


def _flush():
    import asyncio
    run(asyncio.sleep(0.05))


def _ledger(uid, kind, amount, when):
    lid = str(uuid.uuid4())
    C["ledger"].append(lid)
    DB.promoter_ledger.insert_one({"id": lid, "promoter_id": uid, "kind": kind, "amount": amount, "created_at": when})


class TestPayoutEmails:
    MON = datetime(2027, 3, 1, 1, tzinfo=timezone.utc)

    def test_bank_linked_gets_statement(self, S, payouts_mod):
        payouts_mod.SENT.clear()
        u = register("promoter")
        uid = u["user"]["id"]
        DB.users.update_one({"id": uid}, {"$set": {"wallet_balance": 40.0, "stripe_payouts_enabled": True}})
        _ledger(uid, "ladies", 15.0, self.MON - timedelta(days=2))
        _ledger(uid, "table", 20.0, self.MON - timedelta(days=1))
        assert run(payouts_mod.run_payouts(self.MON)) == 1
        _flush()
        mail = [m for m in payouts_mod.SENT if m["to"] == u["user"]["email"]]
        assert len(mail) == 1, payouts_mod.SENT
        assert mail[0]["subject"].startswith("Payout sent: $")
        html = mail[0]["html"]
        assert "$15.00" in html and "$20.00" in html and "Your payout" in html and "$40.00" in html
        assert DB.users.find_one({"id": uid})["wallet_balance"] == 0
        assert DB.withdrawals.count_documents({"user_id": uid}) == 1

    def test_no_bank_gets_reminder_once(self, S, payouts_mod):
        payouts_mod.SENT.clear()
        u = register("promoter")
        uid = u["user"]["id"]
        DB.users.update_one({"id": uid}, {"$set": {"wallet_balance": 33.0, "stripe_payouts_enabled": False}})
        assert run(payouts_mod.run_payouts(self.MON)) == 0
        _flush()
        mail = [m for m in payouts_mod.SENT if m["to"] == u["user"]["email"]]
        assert len(mail) == 1 and "connect your bank" in mail[0]["subject"] and "$33.00" in mail[0]["html"]
        assert "You have earnings waiting" in mail[0]["html"]
        usr = DB.users.find_one({"id": uid})
        assert usr["wallet_balance"] == 33.0 and DB.withdrawals.count_documents({"user_id": uid}) == 0
        # same cycle again -> no second reminder
        run(payouts_mod.run_payouts(self.MON))
        run(payouts_mod.run_payouts(self.MON + timedelta(days=3)))
        _flush()
        assert len([m for m in payouts_mod.SENT if m["to"] == u["user"]["email"]]) == 1
        # next weekly Monday -> reminded again
        run(payouts_mod.run_payouts(self.MON + timedelta(days=7)))
        _flush()
        assert len([m for m in payouts_mod.SENT if m["to"] == u["user"]["email"]]) == 2

    def test_pref_off_no_email(self, S, payouts_mod):
        payouts_mod.SENT.clear()
        u = register("promoter")
        uid = u["user"]["id"]
        r = requests.put(f"{API}/me/email-prefs", json={"payouts": False}, headers=h(u), timeout=T)
        assert r.status_code == 200 and r.json()["payouts"] is False, r.text
        assert requests.get(f"{API}/me/email-prefs", headers=h(u), timeout=T).json()["payouts"] is False
        DB.users.update_one({"id": uid}, {"$set": {"wallet_balance": 30.0, "stripe_payouts_enabled": True}})
        assert run(payouts_mod.run_payouts(self.MON)) == 1
        _flush()
        assert not [m for m in payouts_mod.SENT if m["to"] == u["user"]["email"]]
        assert DB.withdrawals.count_documents({"user_id": uid}) == 1

    def test_html_builder(self, payouts_mod):
        earned = {"ladies": [2, 10.0], "tickets": [3, 7.5], "tables": [1, 50.0]}
        sent = {"status": "paid", "net": 64.5, "withdrawn": 67.5, "fee": 3.0}
        html = payouts_mod.payout_html("<b>Mal</b> Lory", earned, sent, 0, self.MON + timedelta(days=7))
        assert "&lt;b&gt;Mal&lt;/b&gt;" in html and "<b>Mal" not in html
        assert "$67.50" in html and "$64.50" in html and "$3.00" in html and "Monday, March 08" in html
        rem = payouts_mod.payout_html("Sam", earned, None, 99.0, self.MON)
        assert "$99.00" in rem and "Connect your bank" in rem
