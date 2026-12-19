"""Iteration 34: promoter yearly statement CSV, venue/security review replies, event duplicate, door guest visit history."""
import csv
import io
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
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
PW = "TestPass123!"
T = 90
C = {"users": [], "events": [], "tickets": [], "ledger": [], "feedback": [], "sec_reviews": [], "sec_req": [], "wd": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
P = lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")).astimezone(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(role="guest", name="TEST_ I34"):
    email = f"test_i34_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": PW, "role": role, "full_name": name,
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return r.json()


@pytest.fixture(scope="module")
def S():
    s = {k: login(f"{k}@nocturne.app", pw) for k, pw in
         (("guest", "GuestPass123!"), ("promoter", "PromoterPass123!"), ("venue", "VenuePass123!"), ("admin", "AdminPass123!"))}
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    venues = list(DB.venues.find({"owner_id": vu["id"]}, {"_id": 0}))
    s["venue_id"] = next(v["id"] for v in venues if "Sentinel" not in v["name"])
    s["venue_name"] = next(v["name"] for v in venues if v["id"] == s["venue_id"])
    s["provider_id"] = next(v["id"] for v in venues if "Sentinel" in v["name"])
    s["other_venue"] = DB.venues.find_one({"owner_id": {"$ne": vu["id"]}}, {"_id": 0, "id": 1})
    yield s
    DB.feedback.delete_many({"ticket_id": {"$in": C["feedback"]}})
    DB.security_reviews.delete_many({"id": {"$in": C["sec_reviews"]}})
    DB.security_requests.delete_many({"id": {"$in": C["sec_req"]}})
    DB.promoter_ledger.delete_many({"id": {"$in": C["ledger"]}})
    DB.withdrawals.delete_many({"id": {"$in": C["wd"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.notifications.delete_many({"user_id": {"$in": C["users"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def mk_event(venue_id, venue_name, date, **kw):
    e = {"id": uid(), "title": f"TEST_ I34 {uuid.uuid4().hex[:4]}", "venue_id": venue_id, "venue_name": venue_name, "city": "Miami",
         "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 7, "created_at": NOW(), **kw}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    return e


def mk_ticket(eid, user_id, checked=False, at=None, **kw):
    t = {"id": uid(), "event_id": eid, "user_id": user_id, "quantity": 1, "status": "confirmed", "checked_in": checked,
         "checked_in_at": at, "created_at": NOW(), "total": 0.0, **kw}
    DB.tickets.insert_one(dict(t))
    C["tickets"].append(t["id"])
    return t


# ---------- Yearly statement ----------
class TestStatement:
    def test_roles_and_year_validation(self, S):
        assert requests.get(f"{API}/promoter/statement.csv", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/promoter/statement.csv", headers=h(S["venue"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/promoter/statement.csv", timeout=T).status_code in (401, 403)
        assert requests.get(f"{API}/promoter/statement.csv?year=1999", headers=h(S["promoter"]), timeout=T).status_code == 400
        assert requests.get(f"{API}/promoter/statement.csv?year=2101", headers=h(S["promoter"]), timeout=T).status_code == 400
        r = requests.get(f"{API}/promoter/statement.csv?year=2026", headers=h(S["admin"]), timeout=T)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")

    def test_numbers_match_year_only(self, S):
        p = register("promoter", "=TEST_ Promo")
        pid = p["user"]["id"]
        d = lambda y, mo, dd=10: datetime(y, mo, dd, 12, tzinfo=timezone.utc)  # noqa: E731
        led = [("ladies", 5.0, d(2026, 3)), ("ladies", 5.0, d(2026, 3, 20)), ("table", 40.0, d(2026, 6)),
               ("ladies", 99.0, datetime(2025, 12, 31, 23, 30, tzinfo=timezone.utc)), ("table", 77.0, d(2027, 1, 1))]
        for k, a, at in led:
            i = uid()
            DB.promoter_ledger.insert_one({"id": i, "promoter_id": pid, "kind": k, "amount": a, "created_at": at})
            C["ledger"].append(i)
        mk_ticket("TEST_none", uid(), promoter_id=pid, quantity=3, promoter_earning=12.5, created_at=d(2026, 6, 5))
        mk_ticket("TEST_none", uid(), promoter_id=pid, quantity=2, promoter_earning=8.0, created_at=d(2025, 6, 5))
        for amt, st, at, sch in ((50.0, "paid", d(2026, 7), True), (30.0, "pending", d(2026, 8), False), (20.0, "paid", d(2025, 7), False)):
            i = uid()
            DB.withdrawals.insert_one({"id": i, "user_id": pid, "user_name": "TEST_", "amount": amt, "fee": 2.0, "net": amt - 2,
                                       "status": st, "scheduled": sch, "created_at": at})
            C["wd"].append(i)
        r = requests.get(f"{API}/promoter/statement.csv?year=2026", headers=h(p), timeout=T)
        assert r.status_code == 200, r.text
        assert "nocturne-earnings-2026.csv" in r.headers.get("content-disposition", "")
        rows = list(csv.reader(io.StringIO(r.text)))
        assert rows[0][0] == "Nocturne promoter earnings statement 2026"
        assert rows[1][1] == "TEST_ Promo"  # formula prefix stripped
        hi = next(i for i, x in enumerate(rows) if x and x[0] == "Month")
        months = rows[hi + 1: hi + 13]
        assert [m[0] for m in months] == ["January", "February", "March", "April", "May", "June", "July", "August",
                                          "September", "October", "November", "December"]
        mar, jun, jul, dec = months[2], months[5], months[6], months[11]
        assert mar[1:3] == ["2", "10.00"] and mar[7] == "10.00"
        assert jun[3:5] == ["3", "12.50"] and jun[5:7] == ["1", "40.00"] and jun[7] == "52.50"
        assert jul[8] == "48.00"
        assert dec[1] == "0" and dec[7] == "0.00"
        tot = rows[hi + 13]
        assert tot == ["TOTAL", "2", "10.00", "3", "12.50", "1", "40.00", "62.50", "48.00"], tot
        pi = next(i for i, x in enumerate(rows) if x and x[0] == "Payouts")
        pays = [x for x in rows[pi + 1:] if len(x) > 1]
        assert len(pays) == 2
        assert pays[0][1:] == ["2026-07-10", "50.00", "2.00", "48.00", "Sent", "Scheduled"]
        assert pays[1][5:] == ["Processing", "Manual"]
        r25 = list(csv.reader(io.StringIO(requests.get(f"{API}/promoter/statement.csv?year=2025", headers=h(p), timeout=T).text)))
        hi25 = next(i for i, x in enumerate(r25) if x and x[0] == "Month")
        assert r25[hi25 + 13] == ["TOTAL", "1", "99.00", "2", "8.00", "0", "0.00", "107.00", "18.00"], r25[hi25 + 13]


# ---------- Venue guest reviews + replies ----------
class TestGuestReviews:
    def test_public_list_reply_and_permissions(self, S):
        tid = f"TEST_{uid()}"
        g = register("guest")
        DB.feedback.insert_one({"ticket_id": tid, "venue_id": S["venue_id"], "user_id": g["user"]["id"], "rating": 4,
                                "comment": "TEST_ great night", "user_name": "Jessica Longname", "event_title": "TEST_ Night",
                                "created_at": NOW()})
        C["feedback"].append(tid)
        r = requests.get(f"{API}/venues/{S['venue_id']}/guest-reviews", timeout=T)
        assert r.status_code == 200
        js = r.json()
        rv = next(x for x in js["reviews"] if x["id"] == tid)
        assert rv["name"] == "Jessica" and rv["rating"] == 4 and rv["event_title"] == "TEST_ Night" and rv["reply"] is None
        assert "user_id" not in rv and js["count"] >= 1 and js["average"] is not None
        # permissions
        assert requests.put(f"{API}/host/feedback/{tid}/reply", json={"reply": "x"}, headers=h(S["guest"]), timeout=T).status_code == 403
        other = register("venue_owner")
        assert requests.put(f"{API}/host/feedback/{tid}/reply", json={"reply": "x"}, headers=h(other), timeout=T).status_code == 404
        assert requests.put(f"{API}/host/feedback/nope/reply", json={"reply": "x"}, headers=h(S["venue"]), timeout=T).status_code == 404
        assert requests.put(f"{API}/host/feedback/{tid}/reply", json={"reply": "x" * 501}, headers=h(S["venue"]), timeout=T).status_code == 422
        # owner reply
        r = requests.put(f"{API}/host/feedback/{tid}/reply", json={"reply": "  Thanks for coming!  "}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json()["reply"]["text"] == "Thanks for coming!"
        rv = next(x for x in requests.get(f"{API}/venues/{S['venue_id']}/guest-reviews", timeout=T).json()["reviews"] if x["id"] == tid)
        assert rv["reply"]["text"] == "Thanks for coming!"
        hf = requests.get(f"{API}/host/feedback", headers=h(S["venue"]), timeout=T)
        assert hf.status_code == 200 and tid in str(hf.json())
        # admin edits, empty removes
        assert requests.put(f"{API}/host/feedback/{tid}/reply", json={"reply": "Admin"}, headers=h(S["admin"]), timeout=T).status_code == 200
        r = requests.put(f"{API}/host/feedback/{tid}/reply", json={"reply": "   "}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json()["reply"] is None
        rv = next(x for x in requests.get(f"{API}/venues/{S['venue_id']}/guest-reviews", timeout=T).json()["reviews"] if x["id"] == tid)
        assert rv["reply"] is None


# ---------- Security provider review replies ----------
class TestSecurityReplies:
    def test_reply_flow(self, S):
        g = register("guest")
        rq, rid = uid(), uid()
        DB.security_requests.insert_one({"id": rq, "provider_id": S["provider_id"], "user_id": g["user"]["id"], "status": "paid",
                                         "review": {"stars": 5, "comment": "TEST_ safe", "created_at": NOW()}, "created_at": NOW()})
        C["sec_req"].append(rq)
        DB.security_reviews.insert_one({"id": rid, "request_id": rq, "provider_id": S["provider_id"], "user_id": g["user"]["id"],
                                        "name": "Jo", "stars": 5, "comment": "TEST_ safe", "created_at": NOW()})
        C["sec_reviews"].append(rid)
        other = register("venue_owner")
        assert requests.put(f"{API}/security/reviews/{rid}/reply", json={"reply": "x"}, headers=h(other), timeout=T).status_code == 404
        assert requests.put(f"{API}/security/reviews/{rid}/reply", json={"reply": "x"}, headers=h(S["guest"]), timeout=T).status_code == 403
        r = requests.put(f"{API}/security/reviews/{rid}/reply", json={"reply": "Glad to help"}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json()["reply"]["text"] == "Glad to help"
        pub = requests.get(f"{API}/venues/{S['provider_id']}/reviews", timeout=T).json()
        rv = next(x for x in pub["reviews"] if x["id"] == rid)
        assert rv["reply"]["text"] == "Glad to help" and "user_id" not in rv and "request_id" not in rv
        assert DB.security_requests.find_one({"id": rq})["review"]["reply"]["text"] == "Glad to help"
        r = requests.put(f"{API}/security/reviews/{rid}/reply", json={"reply": ""}, headers=h(S["admin"]), timeout=T)
        assert r.status_code == 200 and r.json()["reply"] is None
        assert DB.security_requests.find_one({"id": rq})["review"]["reply"] is None


# ---------- Duplicate event ----------
class TestDuplicate:
    def test_duplicate_past_event_to_next_week(self, S):
        old = (NOW() - timedelta(days=22)).replace(hour=22, minute=0, second=0, microsecond=0)
        ev = mk_event(S["venue_id"], S["venue_name"], old, doors_at=old - timedelta(hours=1), ends_at=old + timedelta(hours=6),
                      summary_sent=True)
        assert requests.post(f"{API}/host/events/{ev['id']}/duplicate", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.post(f"{API}/host/events/{ev['id']}/duplicate", headers=h(register("venue_owner")), timeout=T).status_code == 403
        r = requests.post(f"{API}/host/events/{ev['id']}/duplicate", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 201, r.text
        n = r.json()
        C["events"].append(n["id"])
        st = P(n["date"])
        assert NOW() < st <= NOW() + timedelta(days=7)
        assert st.weekday() == old.weekday() and (st.hour, st.minute) == (22, 0)
        assert (st - old).days % 7 == 0
        assert P(n["doors_at"]) == st - timedelta(hours=1) and P(n["ends_at"]) == st + timedelta(hours=6)
        assert n["tickets_sold"] == 0 and n["title"] == ev["title"] and n["price"] == 25.0 and n["capacity"] == 100
        d = DB.events.find_one({"id": n["id"]})
        assert d["copied_from"] == ev["id"] and not d.get("summary_sent")
        assert requests.get(f"{API}/events/{n['id']}", timeout=T).status_code == 200
        hl = requests.get(f"{API}/host/events", headers=h(S["venue"]), timeout=T)
        assert hl.status_code == 200 and n["id"] in hl.text
        pub = requests.get(f"{API}/events", timeout=T)
        assert pub.status_code == 200 and n["id"] in pub.text

    def test_duplicate_explicit_dates(self, S):
        ev = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(days=2))
        r = requests.post(f"{API}/host/events/{ev['id']}/duplicate", json={"date": (NOW() - timedelta(hours=1)).isoformat()},
                          headers=h(S["venue"]), timeout=T)
        assert r.status_code == 400
        want = (NOW() + timedelta(days=30)).replace(microsecond=0)
        r = requests.post(f"{API}/host/events/{ev['id']}/duplicate", json={"date": want.isoformat()}, headers=h(S["admin"]), timeout=T)
        assert r.status_code == 201, r.text
        C["events"].append(r.json()["id"])
        assert abs((P(r.json()["date"]) - want).total_seconds()) < 1
        # future event with no body -> +7 days
        r = requests.post(f"{API}/host/events/{ev['id']}/duplicate", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 201
        C["events"].append(r.json()["id"])
        assert abs((P(r.json()["date"]) - ev["date"]).total_seconds() - 7 * 86400) < 2


# ---------- Visit history ----------
class TestVisits:
    def test_visit_counts(self, S):
        tag = uuid.uuid4().hex[:6]
        g1 = register("guest", f"TEST_ Regular{tag}")
        g2 = register("guest", f"TEST_ Newbie{tag}")
        cur = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(hours=2))
        p1 = mk_event(S["venue_id"], S["venue_name"], NOW() - timedelta(days=30))
        p2 = mk_event(S["venue_id"], S["venue_name"], NOW() - timedelta(days=9))
        p3 = mk_event(S["venue_id"], S["venue_name"], NOW() - timedelta(days=3))
        elsewhere = mk_event(S["other_venue"]["id"], "Other", NOW() - timedelta(days=2))
        last = NOW() - timedelta(days=9) + timedelta(hours=1)
        t1 = mk_ticket(cur["id"], g1["user"]["id"])
        mk_ticket(p1["id"], g1["user"]["id"], True, NOW() - timedelta(days=30))
        mk_ticket(p2["id"], g1["user"]["id"], True, last)
        mk_ticket(p3["id"], g1["user"]["id"], False)  # bought, never came
        mk_ticket(elsewhere["id"], g1["user"]["id"], True, NOW() - timedelta(days=2))
        t2 = mk_ticket(cur["id"], g2["user"]["id"])
        assert requests.get(f"{API}/host/events/{cur['id']}/guests?q={tag}", headers=h(S["guest"]), timeout=T).status_code in (403, 404)
        r = requests.get(f"{API}/host/events/{cur['id']}/guests?q={tag}", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        hits = {x["ticket_id"]: x for x in r.json()}
        assert hits[t1["id"]]["visits"] == 2
        assert abs((P(hits[t1["id"]]["last_visit"]) - last).total_seconds()) < 2
        assert hits[t2["id"]]["visits"] == 0 and hits[t2["id"]]["last_visit"] is None
        # checking in at the current event doesn't count toward "earlier visits"
        DB.tickets.update_one({"id": t2["id"]}, {"$set": {"checked_in": True, "checked_in_at": NOW()}})
        r = requests.get(f"{API}/host/events/{cur['id']}/guests?q=Newbie{tag}", headers=h(S["venue"]), timeout=T)
        assert r.json()[0]["visits"] == 0
