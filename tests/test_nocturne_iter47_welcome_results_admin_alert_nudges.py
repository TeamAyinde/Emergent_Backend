"""Iter47: welcome gift results (host), admin sign-in email alert, first-party nudge, party-day gift reminder."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import admin_password, run

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
LA = ZoneInfo("America/Los_Angeles")
T = 90
C = {"users": [], "events": [], "tickets": [], "venues": [], "fake_users": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.status_code
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(name, host=False):
    email = f"test_i47_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": name, "city": "Miami"}, timeout=T)
    assert r.status_code in (200, 201), r.text
    j = r.json()
    C["users"].append(j["user"]["id"])
    if host:
        DB.users.update_one({"id": j["user"]["id"]}, {"$set": {"role": "venue_owner"}})
        j = login(email, "TestPass123!")
    return j


def mk_venue(owner_id="TEST_owner", **kw):
    vid = uid()
    DB.venues.insert_one({"id": vid, "name": f"TEST_ I47 Venue {vid[:4]}", "owner_id": owner_id, "city": "Miami", "state": "FL",
                          "category": "Nightclub", "image_url": "https://images.unsplash.com/photo-1", "rating": 4.5,
                          "price_range": "$$", "description": "TEST_", **kw})
    C["venues"].append(vid)
    return vid


def mk_event(vid, date, **kw):
    e = {"id": uid(), "title": f"TEST_ I47 {uuid.uuid4().hex[:4]}", "venue_id": vid, "venue_name": f"TEST_ I47 Venue {vid[:4]}",
         "city": "Miami", "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW(), "created_by": "TEST_", "status": "published", **kw}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    return e


def mk_ticket(eid, user_id, status="confirmed", checked_in=False):
    t = uid()
    DB.tickets.insert_one({"id": t, "event_id": eid, "user_id": user_id, "quantity": 1, "status": status, "checked_in": checked_in,
                           "checked_in_at": NOW() + timedelta(seconds=5) if checked_in else None, "total_paid": 0, "created_at": NOW()})
    C["tickets"].append(t)


def fake_user():
    u = f"TEST_i47_{uid()}"
    C["fake_users"].append(u)
    return u


def mk_gift(vid, user_id, now, used=False, expires=None, **kw):
    DB.regular_rewards.insert_one({"id": uid(), "venue_id": vid, "user_id": user_id, "perk": "drink", "kind": "welcome", "used": used,
                                   "event_id": None, "by": None, "created_at": now - timedelta(days=1),
                                   "expires_at": expires or now + timedelta(days=50), "note": "TEST_", **kw})


def social():
    sys.path.insert(0, "/app/backend")
    import server  # noqa: F401
    import routes.social as s
    return s


@pytest.fixture(scope="module")
def S():
    venue, guest = login("venue@nocturne.app", "VenuePass123!"), login("guest@nocturne.app", "GuestPass123!")
    yield {"venue": venue, "guest": guest}
    allu = C["users"] + C["fake_users"]
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.regular_rewards.delete_many({"user_id": {"$in": allu}})
    DB.venue_follows.delete_many({"venue_id": {"$in": C["venues"]}})
    DB.venue_welcomes.delete_many({"venue_id": {"$in": C["venues"]}})
    DB.venues.delete_many({"id": {"$in": C["venues"]}})
    DB.notifications.delete_many({"user_id": {"$in": allu}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


# ---------- Welcome offer results ----------
class TestWelcomeResults:
    def test_access(self, S):
        assert requests.get(f"{API}/host/welcome-results", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/host/welcome-results", timeout=T).status_code == 401

    def test_counts(self, S):
        host = register("TEST_ I47 Host", host=True)
        vid = mk_venue(host["user"]["id"])
        url = f"{API}/host/welcome-results"
        assert all(r["venue_id"] != vid for r in requests.get(url, headers=h(host), timeout=T).json())  # no perk, no gifts -> hidden
        r = requests.put(f"{API}/host/venues/{vid}/info", json={"welcome_perk": "drink"}, headers=h(host), timeout=T)
        assert r.status_code == 200, r.text
        row = next(x for x in requests.get(url, headers=h(host), timeout=T).json() if x["venue_id"] == vid)
        assert row == {"venue_id": vid, "venue_name": row["venue_name"], "perk": "drink", "gifts": 0, "used": 0, "came": 0,
                       "used_rate": None, "came_rate": None}, row
        fans = [register(f"TEST_ I47 fan{i}") for i in range(3)]
        for f in fans:
            assert requests.post(f"{API}/venues/{vid}/follow", headers=h(f), timeout=T).status_code == 200
        ids = [f["user"]["id"] for f in fans]
        assert DB.regular_rewards.count_documents({"venue_id": vid, "kind": "welcome", "user_id": {"$in": ids}}) == 3
        DB.regular_rewards.update_one({"venue_id": vid, "user_id": ids[0]}, {"$set": {"used": True, "used_at": NOW()}})
        DB.regular_rewards.update_one({"venue_id": vid, "user_id": ids[1]}, {"$set": {"used": True, "expired": True}})
        ev = mk_event(vid, NOW() - timedelta(days=1))
        mk_ticket(ev["id"], ids[0], checked_in=True)
        mk_ticket(ev["id"], ids[2], checked_in=True)
        mk_ticket(ev["id"], ids[1], checked_in=False)
        mk_ticket(ev["id"], fake_user(), checked_in=True)  # not a gift holder
        row = next(x for x in requests.get(url, headers=h(host), timeout=T).json() if x["venue_id"] == vid)
        assert (row["gifts"], row["used"], row["came"], row["used_rate"], row["came_rate"]) == (3, 1, 2, 33, 67), row
        # other host can't see it; seed host can't either
        other = register("TEST_ I47 Other", host=True)
        assert all(x["venue_id"] != vid for x in requests.get(url, headers=h(other), timeout=T).json())
        assert all(x["venue_id"] != vid for x in requests.get(url, headers=h(S["venue"]), timeout=T).json())
        # admin sees all
        admin = login("admin@nocturne.app", admin_password())
        assert any(x["venue_id"] == vid for x in requests.get(url, headers=h(admin), timeout=T).json())
        # perk switched off but gifts exist -> still listed, perk None
        requests.put(f"{API}/host/venues/{vid}/info", json={"welcome_perk": ""}, headers=h(host), timeout=T)
        row = next(x for x in requests.get(url, headers=h(host), timeout=T).json() if x["venue_id"] == vid)
        assert row["perk"] is None and row["gifts"] == 3, row


# ---------- Admin login alert ----------
def _req(xff="203.0.113.9, 10.0.0.1", ua="TEST-UA/1.0"):
    from starlette.requests import Request
    hdrs = [(b"user-agent", ua.encode())] + ([(b"x-forwarded-for", xff.encode())] if xff else [])
    return Request({"type": "http", "method": "POST", "path": "/api/auth/login", "headers": hdrs, "client": ("127.0.0.9", 5555)})


class TestAdminAlert:
    @pytest.fixture
    def cap(self, monkeypatch):
        social()
        import server
        import routes.notify as rn
        import services.emailer as em
        mails, bg = [], []
        monkeypatch.setattr(em, "send_email", lambda **k: mails.append(k) or "sentinel")
        monkeypatch.setattr(rn, "background", lambda c: bg.append(c))
        return server, mails, bg

    def test_admin_login_emails(self, S, cap):
        server, mails, bg = cap
        res = run(server.login(server.LoginIn(email="admin@nocturne.app", password=admin_password()), _req()))
        assert getattr(res["user"], "role", None) == "admin" or res["user"]["role"] == "admin"
        assert len(mails) == 1 and bg == ["sentinel"], (mails, bg)
        m = mails[0]
        assert m["to"] == (os.environ.get("SUPPORT_EMAIL", "").strip() or "admin@nocturne.app")
        assert m["subject"] == "Nocturne: admin account signed in"
        assert "203.0.113.9" in m["html"] and "10.0.0.1" not in m["html"] and "TEST-UA/1.0" in m["html"] and " PT" in m["html"]
        assert "email and password" in m["html"]

    def test_client_ip_fallback_and_escape(self, S, cap):
        server, mails, _ = cap
        run(server.login(server.LoginIn(email="admin@nocturne.app", password=admin_password()), _req(xff=None, ua="<script>x</script>")))
        assert "127.0.0.9" in mails[0]["html"] and "<script>" not in mails[0]["html"]

    def test_non_admin_and_bad_pw_no_email(self, S, cap):
        server, mails, bg = cap
        run(server.login(server.LoginIn(email="guest@nocturne.app", password="GuestPass123!"), _req()))
        run(server.login(server.LoginIn(email="venue@nocturne.app", password="VenuePass123!"), _req()))
        with pytest.raises(Exception):
            run(server.login(server.LoginIn(email="admin@nocturne.app", password="AdminPass123!-wrong"), _req()))
        assert mails == [] and bg == []

    def test_http_admin_login(self, S):
        assert requests.post(f"{API}/auth/login", json={"email": "admin@nocturne.app", "password": "AdminPass123!"}, timeout=T).status_code == 401
        assert login("admin@nocturne.app", admin_password())["user"]["role"] == "admin"


# ---------- First-party nudge (fake future 'now' so the live 5-min loop can't touch the rows) ----------
class TestFirstPartyNudge:
    def test_nudges(self, S, monkeypatch):
        s = social()
        sent = []
        monkeypatch.setattr(s, "notify", lambda ids, title, msg, *a, **k: sent.append((ids, title, msg, a)))
        F = NOW().replace(microsecond=0) + timedelta(days=40)
        v = mk_venue(welcome_perk="drink")
        w = mk_venue()
        mk_event(v, F + timedelta(days=1), status="cancelled")
        ev = mk_event(v, F + timedelta(days=5))
        mk_event(w, F + timedelta(days=20))
        a, b, c, d, e, g = (fake_user() for _ in range(6))
        for u, vv, age in ((a, v, 4), (b, v, 4), (c, v, 1), (d, v, 12), (e, w, 5), (g, v, 9)):
            DB.venue_follows.insert_one({"venue_id": vv, "user_id": u, "created_at": F - timedelta(days=age)})
        mk_gift(v, a, F)
        mk_ticket(ev["id"], b)  # already going
        mk_ticket(ev["id"], g, status="cancelled")  # cancelled ticket doesn't count
        n = run(s.send_first_party_nudges(F))
        assert n == 2, sent
        by = {x[0][0]: x for x in sent}
        assert set(by) == {a, g}
        assert ev["title"] in by[a][2] and "free drink is waiting" in by[a][2] and by[a][3][0] == f"/event/{ev['id']}"
        assert "waiting" not in by[g][2]
        flags = {f["user_id"]: f.get("nudged") for f in DB.venue_follows.find({"venue_id": {"$in": [v, w]}})}
        # e's venue has no party within 14 days: left un-nudged so a later party still reaches them
        assert flags[a] and flags[b] and flags[g] and not flags.get(e) and not flags.get(c) and not flags.get(d), flags
        assert run(s.send_first_party_nudges(F)) == 0 and len(sent) == 2


# ---------- Party-day gift reminder ----------
class TestGiftDay:
    def test_reminders(self, S, monkeypatch):
        s = social()
        sent = []
        monkeypatch.setattr(s, "notify", lambda ids, title, msg, *a, **k: sent.append((ids, title, msg, a)))
        day = (NOW().astimezone(LA) + timedelta(days=45)).date()
        at = lambda dd, hh: datetime(dd.year, dd.month, dd.day, hh, 0, tzinfo=LA).astimezone(timezone.utc)  # noqa: E731
        nxt = day + timedelta(days=1)
        noon = at(day, 13)
        v, w, x, z, q = (mk_venue() for _ in range(5))
        ev = mk_event(v, at(day, 22))
        ew = mk_event(w, at(nxt, 2))  # after-midnight start counts as tonight
        mk_event(x, at(nxt, 6))  # tomorrow morning: not tonight
        mk_event(z, at(day, 21), status="cancelled")
        g1, g2, g3, g4, g5, g6, g7 = (fake_user() for _ in range(7))
        mk_gift(v, g1, noon)
        mk_gift(v, g2, noon, used=True)
        mk_gift(v, g3, noon, expires=noon - timedelta(hours=1))
        mk_gift(q, g4, noon)
        mk_gift(w, g5, noon)
        mk_gift(x, g6, noon)
        mk_gift(z, g7, noon)
        assert run(s.send_gift_day_reminders(at(day, 11))) == 0 and sent == []  # before noon
        run(s.send_gift_day_reminders(noon))
        mine = {g1, g2, g3, g4, g5, g6, g7}
        sent[:] = [y for y in sent if y[0][0] in mine]  # real members' gifts may also be due that day
        by = {y[0][0]: y for y in sent}
        assert set(by) == {g1, g5}, sent
        assert "free drink" in by[g1][2] and "10:00 PM" in by[g1][2] and by[g1][3][0] == f"/event/{ev['id']}"
        assert "2:00 AM" in by[g5][2] and by[g5][3][0] == f"/event/{ew['id']}"
        assert DB.regular_rewards.find_one({"venue_id": v, "user_id": g1})["gift_day_reminded"] is True
        assert not DB.regular_rewards.find_one({"venue_id": v, "user_id": g2}).get("gift_day_reminded")
        run(s.send_gift_day_reminders(noon + timedelta(hours=2)))
        assert len([y for y in sent if y[0][0] in mine]) == 2
