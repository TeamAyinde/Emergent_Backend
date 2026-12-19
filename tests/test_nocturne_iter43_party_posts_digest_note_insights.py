"""Iteration 43: post-before-party suggestions, in-app host digest, reward gift note, follower insights."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import run, admin_password

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
LA = ZoneInfo("America/Los_Angeles")
T = 90
C = {"users": [], "events": [], "tickets": [], "updates": [], "venues": [], "follows": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def pdt(s):
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def register(name, host=False):
    email = f"test_i43_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": name, "city": "Miami"}, timeout=T)
    assert r.status_code in (200, 201), r.text
    j = r.json()
    C["users"].append(j["user"]["id"])
    if host:
        DB.users.update_one({"id": j["user"]["id"]}, {"$set": {"role": "venue_owner"}})
        j = login(email, "TestPass123!")
    return j


@pytest.fixture(scope="module")
def S():
    venue, guest, admin = login("venue@nocturne.app", "VenuePass123!"), login("guest@nocturne.app", "GuestPass123!"), login("admin@nocturne.app", admin_password())
    v = DB.venues.find_one({"owner_id": venue["user"]["id"], "name": "Club Noire"}, {"_id": 0})
    other = DB.venues.find_one({"owner_id": {"$ne": venue["user"]["id"]}}, {"_id": 0, "id": 1, "name": 1})
    yield {"venue": venue, "guest": guest, "admin": admin, "venue_id": v["id"], "venue_name": v["name"], "venue_uid": venue["user"]["id"],
           "other_vid": (other or {}).get("id")}
    DB.venue_updates.delete_many({"id": {"$in": C["updates"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.regular_rewards.delete_many({"user_id": {"$in": C["users"]}})
    DB.venue_follows.delete_many({"venue_id": {"$in": C["venues"]}})
    DB.venues.delete_many({"id": {"$in": C["venues"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}, "email": {"$regex": "^test_i43_"}})


def mk_event(venue_id, venue_name, date, title=None, owner="x", **kw):
    e = {"id": uid(), "title": title or f"TEST_ I43 {uuid.uuid4().hex[:4]}", "venue_id": venue_id, "venue_name": venue_name,
         "city": "Miami", "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW(), "created_by": owner, "status": "published", **kw}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    return e


def mk_ticket(eid, user_id, **kw):
    t = {"id": uid(), "event_id": eid, "user_id": user_id, "quantity": 1, "checked_in": False, "status": "confirmed",
         "total_paid": 0, "created_at": NOW(), **kw}
    DB.tickets.insert_one(dict(t))
    C["tickets"].append(t["id"])
    return t


def mk_host_venue():
    j = register("TEST_ I43 Host", host=True)
    vid = uid()
    DB.venues.insert_one({"id": vid, "name": f"TEST_ I43 Venue {vid[:4]}", "owner_id": j["user"]["id"], "city": "Miami"})
    C["venues"].append(vid)
    return j, vid, f"TEST_ I43 Venue {vid[:4]}"


def sugg(who):
    r = requests.get(f"{API}/host/update-suggestions", headers=h(who), timeout=T)
    assert r.status_code == 200, r.text
    return {s["event_id"]: s for s in r.json()}


# ---------- Post before the party ----------
class TestSuggestions:
    def test_access(self, S):
        assert requests.get(f"{API}/host/update-suggestions", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/host/update-suggestions", timeout=T).status_code in (401, 403)

    def test_future_party_scheduled_3pm_day_before(self, S):
        local = (NOW().astimezone(LA) + timedelta(days=3)).replace(hour=22, minute=0, second=0, microsecond=0)
        e = mk_event(S["venue_id"], S["venue_name"], local.astimezone(timezone.utc))
        got = sugg(S["venue"])
        assert e["id"] in got
        s = got[e["id"]]
        assert set(s) >= {"event_id", "venue_id", "title", "date", "text", "publish_at"}
        assert s["venue_id"] == S["venue_id"] and s["title"] == e["title"]
        exp = (local - timedelta(days=1)).replace(hour=15).astimezone(timezone.utc)
        assert pdt(s["publish_at"]) == exp, (s["publish_at"], exp)
        assert s["text"].startswith("Tomorrow night: ") and e["title"] in s["text"] and "10 PM" in s["text"] and "$25" in s["text"]
        assert e["id"] in sugg(S["admin"])

    def test_excluded(self, S):
        soon = NOW() + timedelta(days=2)
        c = mk_event(S["venue_id"], S["venue_name"], soon, status="cancelled")
        d = mk_event(S["venue_id"], S["venue_name"], soon, status="draft")
        far = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(days=8))
        past = mk_event(S["venue_id"], S["venue_name"], NOW() - timedelta(hours=1))
        got = sugg(S["venue"])
        for e in (c, d, far, past):
            assert e["id"] not in got
        if S["other_vid"]:
            o = mk_event(S["other_vid"], "Other", soon)
            assert o["id"] not in sugg(S["venue"]) and o["id"] in sugg(S["admin"])

    def test_imminent_party_posts_now(self, S):
        e = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(minutes=40), capacity=50, tickets_sold=40, doors_at=NOW() + timedelta(minutes=30))
        s = sugg(S["venue"])[e["id"]]
        assert s["publish_at"] is None
        today = (NOW() + timedelta(minutes=40)).astimezone(LA).date() == NOW().astimezone(LA).date()
        assert s["text"].split(": ")[0] in (("Tonight", "Today") if today else ("Tomorrow night", "Tomorrow")), s["text"]
        assert "doors " in s["text"] and "Only 10 spots left!" in s["text"]

    def test_tomorrow_party_within_5min_of_3pm_posts_now(self, S):
        # party tomorrow whose 3 PM-day-before slot is <5 min away / already past -> publish now
        e = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(hours=20))
        local = (NOW() + timedelta(hours=20)).astimezone(LA)
        post = (local - timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        s = sugg(S["venue"])[e["id"]]
        if post > NOW() + timedelta(minutes=6):
            assert pdt(s["publish_at"]) == post
        elif post < NOW() + timedelta(minutes=4):
            assert s["publish_at"] is None

    def test_post_links_and_hides(self, S):
        e = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(days=4))
        s = sugg(S["venue"])[e["id"]]
        r = requests.post(f"{API}/host/venues/{S['venue_id']}/updates", json={"text": "TEST_ " + s["text"], "event_id": e["id"], "publish_at": s["publish_at"]},
                          headers=h(S["venue"]), timeout=T)
        assert r.status_code == 201, r.text
        C["updates"].append(r.json()["id"])
        doc = DB.venue_updates.find_one({"id": r.json()["id"]})
        assert doc["event_id"] == e["id"] and abs(doc["created_at"] - pdt(s["publish_at"])) < timedelta(seconds=2)
        assert e["id"] not in sugg(S["venue"])
        # deleting the post brings the suggestion back
        assert requests.delete(f"{API}/host/venues/{S['venue_id']}/updates/{r.json()['id']}", headers=h(S["venue"]), timeout=T).status_code == 200
        assert e["id"] in sugg(S["venue"])

    def test_other_venue_event_rejected(self, S):
        if not S["other_vid"]:
            pytest.skip("no other venue")
        o = mk_event(S["other_vid"], "Other", NOW() + timedelta(days=2))
        r = requests.post(f"{API}/host/venues/{S['venue_id']}/updates", json={"text": "TEST_ x", "event_id": o["id"]}, headers=h(S["venue"]), timeout=T)
        if r.status_code == 201:
            C["updates"].append(r.json()["id"])
        assert r.status_code == 400, r.text
        r = requests.post(f"{API}/host/venues/{S['venue_id']}/updates", json={"text": "TEST_ x", "event_id": "nope"}, headers=h(S["venue"]), timeout=T)
        if r.status_code == 201:
            C["updates"].append(r.json()["id"])
        assert r.status_code == 400


# ---------- In-app digest ----------
class TestDigest:
    def test_access(self, S):
        assert requests.get(f"{API}/host/digest", headers=h(S["guest"]), timeout=T).status_code == 403
        r = requests.get(f"{API}/host/digest", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and set(r.json()) >= {"venues", "followers_gained", "followers_total", "updates_posted", "top_update", "best_night"}
        assert "Club Noire" in r.json()["venues"]
        assert requests.get(f"{API}/host/digest", headers=h(S["admin"]), timeout=T).status_code == 200

    def test_values(self, S):
        host, vid, vname = mk_host_venue()
        now = NOW()
        for d in (1, 3):
            DB.venue_follows.insert_one({"venue_id": vid, "user_id": f"TEST_f{d}_{vid}", "created_at": now - timedelta(days=d)})
        DB.venue_follows.insert_one({"venue_id": vid, "user_id": f"TEST_old_{vid}", "created_at": now - timedelta(days=20)})
        ups = [("TEST_ likes3", 3, 0, 2, False), ("TEST_ top one", 1, 2, 4, False), ("TEST_ too old", 9, 9, 9, False),
               ("TEST_ deleted", 9, 9, 1, True), ("TEST_ scheduled", 9, 9, -1, False)]
        for text, likes, reps, days, deleted in ups:
            i = uid()
            DB.venue_updates.insert_one({"id": i, "venue_id": vid, "text": text, "by": host["user"]["id"], "deleted": deleted,
                                         "created_at": now - timedelta(days=days), "likes": [f"l{k}" for k in range(likes)],
                                         "replies": [{"id": uid(), "user_id": f"r{k}", "name": "TEST_ R", "text": "x", "created_at": now} for k in range(reps)]})
            C["updates"].append(i)
        mk_event(vid, vname, now - timedelta(days=2), title="TEST_ small", tickets_sold=5)
        mk_event(vid, vname, now - timedelta(days=5), title="TEST_ big", tickets_sold=40)
        mk_event(vid, vname, now - timedelta(days=10), title="TEST_ old", tickets_sold=99)
        mk_event(vid, vname, now + timedelta(days=1), title="TEST_ future", tickets_sold=80)
        d = requests.get(f"{API}/host/digest", headers=h(host), timeout=T).json()
        assert d["venues"] == [vname]
        assert d["followers_gained"] == 2 and d["followers_total"] == 3
        assert d["updates_posted"] == 2
        assert d["top_update"]["text"] == "TEST_ top one", d["top_update"]
        assert d["best_night"]["title"] == "TEST_ big" and d["best_night"]["tickets_sold"] == 40

    def test_empty_host(self, S):
        host, vid, vname = mk_host_venue()
        d = requests.get(f"{API}/host/digest", headers=h(host), timeout=T).json()
        assert d["followers_gained"] == 0 and d["top_update"] is None and d["best_night"] is None and d["updates_posted"] == 0


# ---------- Reward gift note ----------
class TestRewardNote:
    def setup_regular(self, S, n=1):
        series = f"TEST_ I43 Weekly {uuid.uuid4().hex[:4]}"
        past = mk_event(S["venue_id"], S["venue_name"], NOW() - timedelta(days=7), title=series)
        past2 = mk_event(S["venue_id"], S["venue_name"], NOW() - timedelta(days=14), title=series)
        tonight = mk_event(S["venue_id"], S["venue_name"], NOW() + timedelta(hours=3), title=series)
        gs = []
        for _ in range(n):
            g = register("TEST_ I43 Regular")
            mk_ticket(past["id"], g["user"]["id"], checked_in=True)
            mk_ticket(past2["id"], g["user"]["id"], checked_in=True)
            gs.append(g)
        return tonight, gs

    def test_long_note_rejected(self, S):
        tonight, _ = self.setup_regular(S)
        r = requests.post(f"{API}/host/events/{tonight['id']}/regulars/reward", json={"perk": "drink", "top": 1, "note": "x" * 141}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 422, r.text

    def test_note_stored_and_in_wallet(self, S):
        tonight, (g,) = self.setup_regular(S)
        note = "TEST_ " + "y" * 134  # exactly 140
        r = requests.post(f"{API}/host/events/{tonight['id']}/regulars/reward", json={"perk": "entry", "top": 1, "note": note}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json()["sent"] == 1, r.text
        rw = DB.regular_rewards.find_one({"venue_id": S["venue_id"], "user_id": g["user"]["id"], "used": False})
        assert rw["note"] == note
        w = [x for x in requests.get(f"{API}/me/wallet", headers=h(g), timeout=T).json() if x["kind"] == "regular"]
        assert len(w) == 1 and w[0]["note"] == note

    def test_no_note_is_null(self, S):
        tonight, (g,) = self.setup_regular(S)
        r = requests.post(f"{API}/host/events/{tonight['id']}/regulars/reward", json={"perk": "drink", "top": 1, "note": "   "}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json()["sent"] == 1
        w = [x for x in requests.get(f"{API}/me/wallet", headers=h(g), timeout=T).json() if x["kind"] == "regular"]
        assert w[0]["note"] is None

    def test_note_in_push_body(self, S, monkeypatch):
        sys.path.insert(0, "/app/backend")
        import server  # noqa: F401
        import routes.social as s
        tonight, (g,) = self.setup_regular(S)
        sent = []
        monkeypatch.setattr(s, "notify", lambda ids, title, msg, *a, **k: sent.append((ids, msg)))
        host = DB.users.find_one({"id": S["venue_uid"]}, {"_id": 0})
        res = run(s.reward_regulars(tonight["id"], s.RewardIn(perk="drink", top=1, note="TEST_ see you Friday"), host))
        assert res["sent"] == 1
        assert sent and sent[0][0] == [g["user"]["id"]] and sent[0][1].endswith("“TEST_ see you Friday”"), sent


# ---------- Follower insights ----------
class TestFollowerInsights:
    def test_access(self, S):
        assert requests.get(f"{API}/host/follower-insights", headers=h(S["guest"]), timeout=T).status_code == 403
        r = requests.get(f"{API}/host/follower-insights", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and set(r.json()) >= {"total", "other", "parties"}
        assert requests.get(f"{API}/host/follower-insights", headers=h(S["admin"]), timeout=T).status_code == 200

    def test_attribution(self, S):
        host, vid, vname = mk_host_venue()
        now = NOW()
        p3 = mk_event(vid, vname, now - timedelta(days=30), title="TEST_ P3")
        p1 = mk_event(vid, vname, now - timedelta(days=10), title="TEST_ P1")
        p4 = mk_event(vid, vname, now - timedelta(days=5), title="TEST_ P4")
        p2 = mk_event(vid, vname, now - timedelta(days=2), title="TEST_ P2")
        f = lambda u, at: DB.venue_follows.insert_one({"venue_id": vid, "user_id": u, "created_at": at})  # noqa: E731
        mk_ticket(p3["id"], "TEST_u1"); f("TEST_u1", now - timedelta(days=25))  # ticket 5d before -> P3
        mk_ticket(p1["id"], "TEST_u2"); f("TEST_u2", now - timedelta(days=1))  # ticket too old -> nearest P2
        f("TEST_u3", now - timedelta(days=1, hours=12))  # -> P2
        f("TEST_u4", now - timedelta(days=20))  # nothing within 3d -> other
        f("TEST_u5", now - timedelta(days=5, hours=6))  # 6h before P4 (grace) -> P4
        mk_ticket(p1["id"], "TEST_u6"); f("TEST_u6", now - timedelta(days=4))  # holds P1 ticket (6d) beats nearer P4
        mk_ticket(p1["id"], "TEST_u7", status="cancelled"); f("TEST_u7", now - timedelta(days=4))  # cancelled P1 ticket ignored -> nearest P4
        f("TEST_u8", now - timedelta(days=100))  # out of window
        d = requests.get(f"{API}/host/follower-insights", headers=h(host), timeout=T).json()
        assert d["total"] == 7 and d["other"] == 1, d
        got = [(p["title"], p["followers"]) for p in d["parties"]]
        assert got == [("TEST_ P2", 2), ("TEST_ P4", 2), ("TEST_ P1", 1), ("TEST_ P3", 1)], got
        p = d["parties"][0]
        assert p["event_id"] == p2["id"] and p["venue_name"] == vname and p["date"]

    def test_top5_cap_and_empty(self, S):
        host, vid, vname = mk_host_venue()
        assert requests.get(f"{API}/host/follower-insights", headers=h(host), timeout=T).json() == {"total": 0, "other": 0, "parties": []}
        now = NOW()
        for i in range(7):
            e = mk_event(vid, vname, now - timedelta(days=4 * i + 1), title=f"TEST_ Q{i}")
            DB.venue_follows.insert_one({"venue_id": vid, "user_id": f"TEST_q{i}", "created_at": e["date"] + timedelta(hours=1)})
        d = requests.get(f"{API}/host/follower-insights", headers=h(host), timeout=T).json()
        assert d["total"] == 7 and len(d["parties"]) == 5 and d["parties"][0]["title"] == "TEST_ Q0"
