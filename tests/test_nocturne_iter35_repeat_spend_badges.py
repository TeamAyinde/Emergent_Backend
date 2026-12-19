"""Iteration 35: weekly repeat events, guest spend history on the door guest search, promoter monthly badges, review data."""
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
C = {"users": [], "events": [], "series": [], "tickets": [], "bookings": [], "staff": [], "months": ["2026-09", "2026-10"]}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
P = lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")).astimezone(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(role="guest", name="TEST_ I35"):
    email = f"test_i35_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": PW, "role": role, "full_name": name,
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return r.json()


@pytest.fixture(scope="module")
def S():
    DB.promoter_badges.delete_many({"_id": {"$in": C["months"]}})
    s = {k: login(f"{k}@nocturne.app", pw) for k, pw in
         (("guest", "GuestPass123!"), ("promoter", "PromoterPass123!"), ("venue", "VenuePass123!"), ("admin", "AdminPass123!"))}
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    venues = list(DB.venues.find({"owner_id": vu["id"]}, {"_id": 0}))
    s["venue_id"] = next(v["id"] for v in venues if "Sentinel" not in v["name"])
    s["venue_name"] = next(v["name"] for v in venues if v["id"] == s["venue_id"])
    s["other_venue"] = DB.venues.find_one({"owner_id": {"$ne": vu["id"]}}, {"_id": 0, "id": 1, "name": 1})
    yield s
    DB.events.delete_many({"series_id": {"$in": C["series"]}, "title": {"$regex": "^TEST_"}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.table_bookings.delete_many({"id": {"$in": C["bookings"]}})
    DB.door_staff.delete_many({"id": {"$in": C["staff"]}})
    DB.promoter_badges.delete_many({"_id": {"$in": C["months"]}})
    DB.notifications.delete_many({"user_id": {"$in": C["users"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def mk_event(venue_id, venue_name, date, **kw):
    e = {"id": uid(), "title": f"TEST_ I35 {uuid.uuid4().hex[:4]}", "venue_id": venue_id, "venue_name": venue_name, "city": "Miami",
         "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 7, "created_at": NOW(), **kw}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    C["series"].append(e["id"])
    return e


def mk_ticket(eid, user_id, **kw):
    t = {"id": uid(), "event_id": eid, "user_id": user_id, "quantity": 1, "checked_in": False, "created_at": NOW(), **kw}
    DB.tickets.insert_one(dict(t))
    C["tickets"].append(t["id"])
    return t


def mk_booking(eid, user_id, table_id, section, total, status="confirmed"):
    b = {"id": uid(), "event_id": eid, "user_id": user_id, "table_id": table_id, "section": section, "total": total,
         "status": status, "party_size": 2, "created_at": NOW()}
    DB.table_bookings.insert_one(dict(b))
    C["bookings"].append(b["id"])
    return b


def series_docs(series):
    return sorted(DB.events.find({"series_id": series}, {"_id": 0}), key=lambda e: e["date"])


# ---------- Recurring events ----------
class TestRepeat:
    def test_repeat_creates_weekly_copies_and_skips(self, S):
        start = (NOW() + timedelta(days=3)).replace(microsecond=0)
        ev = mk_event(S["venue_id"], S["venue_name"], start, doors_at=start - timedelta(hours=1), ends_at=start + timedelta(hours=5))
        r = requests.post(f"{API}/host/events/{ev['id']}/repeat", json={"weeks": 4}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["created"] == 4 and d["skipped"] == 0 and len(d["events"]) == 4
        assert DB.events.find_one({"id": ev["id"]})["series_id"] == ev["id"]
        copies = [e for e in series_docs(ev["id"]) if e["id"] != ev["id"]]
        assert len(copies) == 4
        for i, c in enumerate(copies, 1):
            cd = c["date"].replace(tzinfo=timezone.utc)
            assert cd == start + timedelta(days=7 * i), (cd, i)
            assert c["doors_at"].replace(tzinfo=timezone.utc) == cd - timedelta(hours=1)
            assert c["ends_at"].replace(tzinfo=timezone.utc) == cd + timedelta(hours=5)
            assert c["tickets_sold"] == 0 and c["copied_from"] == ev["id"] and c["title"] == ev["title"]
        r2 = requests.post(f"{API}/host/events/{ev['id']}/repeat", json={"weeks": 6}, headers=h(S["venue"]), timeout=T)
        assert r2.status_code == 200 and r2.json()["created"] == 2 and r2.json()["skipped"] == 4, r2.text
        assert len(series_docs(ev["id"])) == 7
        # repeating from a copy (week 2) continues the same series without duplicates
        wk2 = copies[1]
        r3 = requests.post(f"{API}/host/events/{wk2['id']}/repeat", json={"weeks": 6}, headers=h(S["venue"]), timeout=T)
        assert r3.status_code == 200 and r3.json()["skipped"] == 4 and r3.json()["created"] == 2, r3.text
        dates = [e["date"] for e in series_docs(ev["id"])]
        assert len(dates) == len(set(dates)) == 9
        # copies show in host list
        hl = requests.get(f"{API}/host/events", headers=h(S["venue"]), timeout=T)
        assert hl.status_code == 200
        ids = {e["id"] for e in hl.json()}
        assert {c["id"] for c in copies} <= ids

    def test_past_event_starts_next_future_week(self, S):
        start = (NOW() - timedelta(days=22)).replace(microsecond=0)
        ev = mk_event(S["venue_id"], S["venue_name"], start)
        r = requests.post(f"{API}/host/events/{ev['id']}/repeat", json={"weeks": 2}, headers=h(S["admin"]), timeout=T)
        assert r.status_code == 200 and r.json()["created"] == 2, r.text
        first, second = [P(e["date"]) if isinstance(e["date"], str) else e["date"] for e in r.json()["events"]]
        assert NOW() < first <= NOW() + timedelta(days=7)
        assert (first - start).total_seconds() % (7 * 86400) == 0 and second - first == timedelta(days=7)
        assert first.weekday() == start.weekday()

    def test_validation_and_roles(self, S):
        ev = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(days=2))
        url = f"{API}/host/events/{ev['id']}/repeat"
        for w in (0, 9):
            assert requests.post(url, json={"weeks": w}, headers=h(S["venue"]), timeout=T).status_code == 422
        assert requests.post(url, json={"weeks": 2}, headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.post(url, json={"weeks": 2}, headers=h(S["promoter"]), timeout=T).status_code == 403
        other = register("venue_owner", "TEST_ Other Owner")
        assert requests.post(url, json={"weeks": 2}, headers=h(other), timeout=T).status_code in (403, 404)
        assert requests.post(url, json={"weeks": 2}, timeout=T).status_code in (401, 403)
        assert len(series_docs(ev["id"])) <= 1


# ---------- Guest spend history ----------
class TestSpend:
    def test_spend_and_favorite_table(self, S):
        g = register("guest", "TEST_ Spendy Guest")
        gid = g["user"]["id"]
        vid, vn = S["venue_id"], S["venue_name"]
        tonight = mk_event(vid, vn, NOW() + timedelta(hours=3))
        p1 = mk_event(vid, vn, NOW() - timedelta(days=10))
        p2 = mk_event(vid, vn, NOW() - timedelta(days=20))
        ov = mk_event(S["other_venue"]["id"], S["other_venue"]["name"], NOW() - timedelta(days=5))
        t = mk_ticket(tonight["id"], gid, total_paid=50.0)
        mk_ticket(p1["id"], gid, total_paid=30.0)
        mk_ticket(ov["id"], gid, total_paid=999.0)  # other venue: ignored
        mk_booking(p1["id"], gid, "T1", "Main Floor", 200.0)
        mk_booking(p2["id"], gid, "T1", "Main Floor", 150.0)
        mk_booking(p2["id"], gid, "B2", "VIP", 75.0)
        mk_booking(p2["id"], gid, "T9", "Roof", 500.0, status="cancelled")  # not confirmed: ignored
        mk_booking(ov["id"], gid, "T1", "Main Floor", 800.0)  # other venue: ignored
        for who in ("venue", "admin"):
            r = requests.get(f"{API}/host/events/{tonight['id']}/guests", params={"q": "spendy"}, headers=h(S[who]), timeout=T)
            assert r.status_code == 200, r.text
            hit = next(x for x in r.json() if x["ticket_id"] == t["id"])
            assert hit["spend"] == 505.0, (who, hit)
            assert hit["favorite_table"] == "T1 · Main Floor (2×)", hit

        # door staff: no spend, no favourite table
        staff = register("guest", "TEST_ Door Staff")
        sid = uid()
        DB.door_staff.insert_one({"id": sid, "venue_id": vid, "user_id": staff["user"]["id"], "active": True, "every_night": True,
                                  "created_at": NOW()})
        C["staff"].append(sid)
        r = requests.get(f"{API}/host/events/{tonight['id']}/guests", params={"q": "spendy"}, headers=h(staff), timeout=T)
        assert r.status_code == 200, r.text
        hit = next(x for x in r.json() if x["ticket_id"] == t["id"])
        assert hit["spend"] is None and hit["favorite_table"] is None, hit

    def test_new_guest_zero_spend_single_table(self, S):
        g = register("guest", "TEST_ Freshie Guest")
        ev = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(hours=3))
        t = mk_ticket(ev["id"], g["user"]["id"])
        r = requests.get(f"{API}/host/events/{ev['id']}/guests", params={"q": "freshie"}, headers=h(S["venue"]), timeout=T)
        hit = next(x for x in r.json() if x["ticket_id"] == t["id"])
        assert hit["spend"] == 0 and hit["favorite_table"] is None, hit
        mk_booking(ev["id"], g["user"]["id"], "B1", "VIP", 120.0)
        r = requests.get(f"{API}/host/events/{ev['id']}/guests", params={"q": "freshie"}, headers=h(S["venue"]), timeout=T)
        hit = next(x for x in r.json() if x["ticket_id"] == t["id"])
        assert hit["spend"] == 120.0 and hit["favorite_table"] == "B1 · VIP", hit


# ---------- Promoter badges ----------
class TestBadges:
    def test_badges_top3_per_month(self, S):
        ps = [register("promoter", f"TEST_ Promo {i}") for i in range(4)]
        ids = [p["user"]["id"] for p in ps]
        oct_ = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
        sep = datetime(2026, 9, 10, 12, tzinfo=timezone.utc)
        for pid, q in zip(ids, (40, 30, 20, 10)):
            mk_ticket("TEST_none", uid(), promoter_id=pid, quantity=q, promoter_earning=1.0, created_at=oct_)
        mk_ticket("TEST_none", uid(), promoter_id=ids[3], quantity=50, promoter_earning=1.0, created_at=sep)
        mk_ticket("TEST_none", uid(), promoter_id=ids[2], quantity=99, promoter_earning=1.0, created_at=NOW())  # current month: no badge
        DB.promoter_badges.delete_many({"_id": {"$in": C["months"]}})
        got = {}
        for pid in ids:
            r = requests.get(f"{API}/users/{pid}/profile", headers=h(S["guest"]), timeout=T)
            assert r.status_code == 200, r.text
            got[pid] = r.json()["badges"]
        assert got[ids[0]] == [{"month": "2026-10", "rank": 1, "label": "Top Promoter · Oct 2026"}], got[ids[0]]
        assert got[ids[1]] == [{"month": "2026-10", "rank": 2, "label": "Runner-up Promoter · Oct 2026"}]
        assert got[ids[2]] == [{"month": "2026-10", "rank": 3, "label": "Top 3 Promoter · Oct 2026"}]
        assert got[ids[3]] == [{"month": "2026-09", "rank": 1, "label": "Top Promoter · Sep 2026"}]
        me = requests.get(f"{API}/me/profile", headers=h(ps[0]), timeout=T)
        assert me.status_code == 200 and me.json()["badges"] == got[ids[0]]
        assert DB.promoter_badges.find_one({"_id": "2026-10"})["top"] == ids[:3]

    def test_non_promoters_empty_and_404(self, S):
        gid = DB.users.find_one({"email": "guest@nocturne.app"})["id"]
        r = requests.get(f"{API}/users/{gid}/profile", headers=h(S["promoter"]), timeout=T)
        assert r.status_code == 200 and r.json()["badges"] == []
        assert "password_hash" not in r.json() and "email" not in r.json()
        assert requests.get(f"{API}/me/profile", headers=h(S["venue"]), timeout=T).json()["badges"] == []
        assert requests.get(f"{API}/users/nope-{uid()}/profile", headers=h(S["guest"]), timeout=T).status_code == 404
        assert requests.get(f"{API}/users/{gid}/profile", timeout=T).status_code in (401, 403)


# ---------- Review data (highlight source) ----------
class TestReviewSources:
    def test_guest_and_provider_review_shapes(self, S):
        r = requests.get(f"{API}/venues/{S['venue_id']}/guest-reviews", timeout=T)
        assert r.status_code == 200
        for x in r.json()["reviews"]:
            assert {"rating", "comment", "name", "created_at"} <= set(x) and "user_id" not in x
        prov = DB.venues.find_one({"category": "Private Security"}, {"_id": 0, "id": 1})
        r = requests.get(f"{API}/venues/{prov['id']}/reviews", timeout=T)
        assert r.status_code == 200
        for x in r.json()["reviews"]:
            assert {"stars", "name", "created_at"} <= set(x) and "user_id" not in x
