"""Iteration 42: scheduled venue updates, reward expiry (60 days) + reminders, Monday host digest."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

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
T = 90
C = {"users": [], "events": [], "tickets": [], "updates": [], "rewards": [], "venues": [], "follows": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(name):
    email = f"test_i42_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": name, "city": "Miami"}, timeout=T)
    assert r.status_code in (200, 201), r.text
    j = r.json()
    C["users"].append(j["user"]["id"])
    return j


def social():
    sys.path.insert(0, "/app/backend")
    import server  # noqa: F401,E402
    import routes.social as s
    return s


@pytest.fixture(scope="module")
def S():
    venue, guest, admin = login("venue@nocturne.app", "VenuePass123!"), login("guest@nocturne.app", "GuestPass123!"), login("admin@nocturne.app", admin_password())
    v = DB.venues.find_one({"owner_id": venue["user"]["id"], "name": "Club Noire"}, {"_id": 0})
    other = DB.venues.find_one({"owner_id": {"$ne": venue["user"]["id"]}}, {"_id": 0, "id": 1})
    s = {"venue": venue, "guest": guest, "admin": admin, "venue_id": v["id"], "venue_name": v["name"], "venue_uid": venue["user"]["id"],
         "guest_uid": guest["user"]["id"], "other_vid": (other or {}).get("id")}
    # guest follows Club Noire for feed checks (remember to undo only if we created it)
    if not DB.venue_follows.find_one({"venue_id": v["id"], "user_id": s["guest_uid"]}):
        requests.post(f"{API}/venues/{v['id']}/follow", headers=h(guest), timeout=T)
        C["follows"].append((v["id"], s["guest_uid"]))
    yield s
    DB.venue_updates.delete_many({"id": {"$in": C["updates"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.regular_rewards.delete_many({"_tid": {"$in": C["rewards"]}})
    DB.venues.delete_many({"id": {"$in": C["venues"]}})
    for vid, u in C["follows"]:
        DB.venue_follows.delete_one({"venue_id": vid, "user_id": u})
    DB.venue_follows.delete_many({"venue_id": {"$in": C["venues"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}, "email": {"$regex": "^test_i42_"}})


def mk_event(S, date, title=None, venue_id=None, **kw):
    e = {"id": uid(), "title": title or f"TEST_ I42 {uuid.uuid4().hex[:4]}", "venue_id": venue_id or S["venue_id"], "venue_name": S["venue_name"],
         "city": "Miami", "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW(), "created_by": S["venue_uid"], **kw}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    return e


def mk_ticket(eid, user_id, **kw):
    t = {"id": uid(), "event_id": eid, "user_id": user_id, "quantity": 1, "checked_in": False, "status": "confirmed",
         "total_paid": 0, "created_at": NOW(), **kw}
    DB.tickets.insert_one(dict(t))
    C["tickets"].append(t["id"])
    return t


def ids(rows):
    return [r["id"] for r in rows]


# ---------- Update scheduling ----------
class TestScheduling:
    def post(self, S, who="venue", vid=None, **body):
        r = requests.post(f"{API}/host/venues/{vid or S['venue_id']}/updates", json={"text": "TEST_ sched", **body}, headers=h(S[who]), timeout=T)
        if r.status_code == 201:
            C["updates"].append(r.json()["id"])
        return r

    def test_bad_times_rejected(self, S):
        assert self.post(S, publish_at=(NOW() - timedelta(minutes=5)).isoformat()).status_code == 400
        assert self.post(S, publish_at=(NOW() + timedelta(days=31)).isoformat()).status_code == 400
        assert self.post(S, publish_at=(NOW() + timedelta(days=29, hours=23)).isoformat()).status_code == 201

    def test_scheduled_hidden_listed_and_goes_live(self, S):
        a = self.post(S, text="TEST_ later 6h", publish_at=(NOW() + timedelta(hours=6)).isoformat()).json()
        b = self.post(S, text="TEST_ later 2h", publish_at=(NOW() + timedelta(hours=2)).isoformat()).json()
        live = self.post(S, text="TEST_ now").json()
        feed = ids(requests.get(f"{API}/venues/{S['venue_id']}/updates", timeout=T).json())
        assert live["id"] in feed and a["id"] not in feed and b["id"] not in feed
        fol = ids(requests.get(f"{API}/me/following/updates", headers=h(S["guest"]), timeout=T).json())
        assert live["id"] in fol and a["id"] not in fol and b["id"] not in fol
        ins = requests.get(f"{API}/host/updates/insights", headers=h(S["venue"]), timeout=T).json()
        assert a["id"] not in ids(ins["top"]) and b["id"] not in ids(ins["top"])
        sch = ids(requests.get(f"{API}/host/venues/{S['venue_id']}/updates/scheduled", headers=h(S["venue"]), timeout=T).json())
        assert live["id"] not in sch and sch.index(b["id"]) < sch.index(a["id"])  # soonest first
        assert b["id"] in ids(requests.get(f"{API}/host/venues/{S['venue_id']}/updates/scheduled", headers=h(S["admin"]), timeout=T).json())
        # time passes: b goes live
        DB.venue_updates.update_one({"id": b["id"]}, {"$set": {"created_at": NOW() - timedelta(minutes=1)}})
        assert b["id"] in ids(requests.get(f"{API}/venues/{S['venue_id']}/updates", timeout=T).json())
        assert b["id"] in ids(requests.get(f"{API}/me/following/updates", headers=h(S["guest"]), timeout=T).json())
        assert b["id"] not in ids(requests.get(f"{API}/host/venues/{S['venue_id']}/updates/scheduled", headers=h(S["venue"]), timeout=T).json())

    def test_scheduled_access(self, S):
        u = f"{API}/host/venues/{S['venue_id']}/updates/scheduled"
        assert requests.get(u, headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(u, timeout=T).status_code in (401, 403)
        if S["other_vid"]:
            assert requests.get(f"{API}/host/venues/{S['other_vid']}/updates/scheduled", headers=h(S["venue"]), timeout=T).status_code == 403
            assert self.post(S, vid=S["other_vid"], publish_at=(NOW() + timedelta(hours=2)).isoformat()).status_code == 403
        assert self.post(S, who="guest", publish_at=(NOW() + timedelta(hours=2)).isoformat()).status_code == 403

    def test_cancel_scheduled(self, S):
        a = self.post(S, text="TEST_ cancel me", publish_at=(NOW() + timedelta(days=1)).isoformat()).json()
        r = requests.delete(f"{API}/host/venues/{S['venue_id']}/updates/{a['id']}", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200
        assert a["id"] not in ids(requests.get(f"{API}/host/venues/{S['venue_id']}/updates/scheduled", headers=h(S["venue"]), timeout=T).json())
        DB.venue_updates.update_one({"id": a["id"]}, {"$set": {"created_at": NOW() - timedelta(minutes=1)}})
        assert a["id"] not in ids(requests.get(f"{API}/venues/{S['venue_id']}/updates", timeout=T).json())

    def test_naive_publish_at_is_utc(self, S):
        naive = (NOW() + timedelta(hours=4)).replace(tzinfo=None).isoformat()
        r = self.post(S, publish_at=naive)
        assert r.status_code == 201, r.text
        got = datetime.fromisoformat(r.json()["created_at"].replace("Z", "+00:00"))
        assert abs((got - (NOW() + timedelta(hours=4))).total_seconds()) < 120


# ---------- Reward expiry ----------
class TestRewardExpiry:
    def test_new_reward_expires_60d_and_expired_hidden(self, S):
        g = register("TEST_ I42 Regular")
        series = f"TEST_ I42 Weekly {uuid.uuid4().hex[:4]}"
        past = mk_event(S, NOW() - timedelta(days=7), title=series)
        mk_ticket(past["id"], g["user"]["id"], checked_in=True)
        tonight = mk_event(S, NOW() + timedelta(hours=3), title=series)
        tk = mk_ticket(tonight["id"], g["user"]["id"])
        r = requests.post(f"{API}/host/events/{tonight['id']}/regulars/reward", json={"perk": "drink", "top": 1}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json()["sent"] == 1, r.text
        rw = DB.regular_rewards.find_one({"venue_id": S["venue_id"], "user_id": g["user"]["id"], "used": False})
        tid = uid()
        DB.regular_rewards.update_one({"_id": rw["_id"]}, {"$set": {"_tid": tid}})
        C["rewards"].append(tid)
        assert abs((rw["expires_at"] - rw["created_at"]) - timedelta(days=60)) < timedelta(seconds=2)
        w = requests.get(f"{API}/me/wallet", headers=h(g), timeout=T).json()
        reg = [x for x in w if x["kind"] == "regular"]
        assert len(reg) == 1 and reg[0]["expires_at"] and reg[0]["venue_id"] == S["venue_id"]
        hits = requests.get(f"{API}/host/events/{tonight['id']}/guests", params={"q": "TEST_ I42 Regular"}, headers=h(S["venue"]), timeout=T).json()
        assert hits and hits[0]["reward"] == "drink"
        # expire it
        DB.regular_rewards.update_one({"_id": rw["_id"]}, {"$set": {"expires_at": NOW() - timedelta(minutes=1)}})
        assert not [x for x in requests.get(f"{API}/me/wallet", headers=h(g), timeout=T).json() if x["kind"] == "regular"]
        hits = requests.get(f"{API}/host/events/{tonight['id']}/guests", params={"q": "TEST_ I42 Regular"}, headers=h(S["venue"]), timeout=T).json()
        assert hits and hits[0]["reward"] is None
        assert requests.post(f"{API}/host/events/{tonight['id']}/guests/{tk['id']}/reward-used", headers=h(S["venue"]), timeout=T).status_code == 400
        # legacy reward with no expires_at: live under 60 days, dead after
        DB.regular_rewards.update_one({"_id": rw["_id"]}, {"$unset": {"expires_at": ""}, "$set": {"created_at": NOW() - timedelta(days=61)}})
        assert not [x for x in requests.get(f"{API}/me/wallet", headers=h(g), timeout=T).json() if x["kind"] == "regular"]
        assert requests.post(f"{API}/host/events/{tonight['id']}/guests/{tk['id']}/reward-used", headers=h(S["venue"]), timeout=T).status_code == 400
        DB.regular_rewards.update_one({"_id": rw["_id"]}, {"$set": {"created_at": NOW() - timedelta(days=50)}})
        w = [x for x in requests.get(f"{API}/me/wallet", headers=h(g), timeout=T).json() if x["kind"] == "regular"]
        assert len(w) == 1 and w[0]["expires_at"]
        exp = datetime.fromisoformat(w[0]["expires_at"].replace("Z", "+00:00"))
        assert abs((exp - (NOW() + timedelta(days=10))).total_seconds()) < 120
        assert requests.post(f"{API}/host/events/{tonight['id']}/guests/{tk['id']}/reward-used", headers=h(S["venue"]), timeout=T).status_code == 200

    def test_expired_reward_does_not_block_new_one(self, S):
        """A member whose old reward lapsed unused should be able to get a fresh one at the same venue."""
        g = register("TEST_ I42 Lapsed")
        series = f"TEST_ I42 Lapse {uuid.uuid4().hex[:4]}"
        past = mk_event(S, NOW() - timedelta(days=7), title=series)
        mk_ticket(past["id"], g["user"]["id"], checked_in=True)
        tonight = mk_event(S, NOW() + timedelta(hours=3), title=series)
        tid = uid()
        DB.regular_rewards.insert_one({"venue_id": S["venue_id"], "user_id": g["user"]["id"], "perk": "entry", "event_id": past["id"], "used": False,
                                       "created_at": NOW() - timedelta(days=70), "expires_at": NOW() - timedelta(days=10), "_tid": tid})
        C["rewards"].append(tid)
        r = requests.post(f"{API}/host/events/{tonight['id']}/regulars/reward", json={"perk": "drink", "top": 1}, headers=h(S["venue"]), timeout=T)
        DB.regular_rewards.update_many({"user_id": g["user"]["id"], "_tid": {"$exists": False}}, {"$set": {"_tid": tid}})
        assert r.status_code == 200 and r.json()["sent"] == 1, r.text

    def test_reminders_once_in_window(self, S, monkeypatch):
        s = social()
        now = datetime(2031, 3, 10, 18, tzinfo=timezone.utc)  # far future: only our rows qualify
        sent = []
        monkeypatch.setattr(s, "notify", lambda ids_, title, msg, url="", key=None, kind="updates": sent.append((list(ids_), title, msg, url, key)))
        mk = {}
        for name, extra in {"soon": {"expires_at": now + timedelta(days=2)}, "later": {"expires_at": now + timedelta(days=5)},
                            "expired": {"expires_at": now - timedelta(days=1)}, "used": {"expires_at": now + timedelta(days=1), "used": True},
                            "legacy_soon": {"created_at": now - timedelta(days=58)}, "legacy_dead": {"created_at": now - timedelta(days=62)}}.items():
            tid = uid()
            doc = {"venue_id": S["venue_id"], "user_id": f"TEST_u_{tid}", "perk": "entry", "event_id": "TEST_", "used": False,
                   "created_at": now - timedelta(days=50), "_tid": tid, **extra}
            DB.regular_rewards.insert_one(doc)
            C["rewards"].append(tid)
            mk[name] = doc["user_id"]
        n = run(s.send_reward_reminders(now))
        got = {x[0][0] for x in sent}
        assert got == {mk["soon"], mk["legacy_soon"]}, (n, sent)
        assert n == 2
        msg = next(x for x in sent if x[0][0] == mk["soon"])
        assert "free entry" in msg[2] and "Club Noire" in msg[2] and "2 days" in msg[2] and msg[3] == "/wallet"
        assert DB.regular_rewards.find_one({"user_id": mk["soon"]})["expiry_reminded"] is True
        assert not DB.regular_rewards.find_one({"user_id": mk["used"]}).get("expiry_reminded")
        sent.clear()
        assert run(s.send_reward_reminders(now)) == 0 and not sent
        assert run(s.send_reward_reminders(now + timedelta(days=2, hours=12))) == 1  # "later" enters its window
        assert sent[0][0][0] == mk["later"]


# ---------- Monday host digest ----------
class TestHostDigest:
    @pytest.fixture
    def capture(self, monkeypatch):
        s = social()
        import routes.notify
        import services.emailer
        mails = []
        monkeypatch.setattr(services.emailer, "send_email", lambda **kw: mails.append(kw))
        monkeypatch.setattr(routes.notify, "background", lambda c: None)
        before = {u["id"]: u.get("host_digest_week") for u in DB.users.find({"role": "venue_owner"}, {"_id": 0, "id": 1, "host_digest_week": 1})}
        yield s, mails
        for i, wk in before.items():  # restore every owner the run touched
            DB.users.update_one({"id": i}, {"$set": {"host_digest_week": wk}} if wk else {"$unset": {"host_digest_week": ""}})

    def mk_host(self, prefs=None, venue=True):
        j = register("TEST_ I42 Host")
        DB.users.update_one({"id": j["user"]["id"]}, {"$set": {"role": "venue_owner", **({"email_prefs": prefs} if prefs is not None else {})}})
        vid = None
        if venue:
            vid = uid()
            DB.venues.insert_one({"id": vid, "name": f"TEST_ I42 Venue {vid[:4]}", "owner_id": j["user"]["id"], "city": "Miami"})
            C["venues"].append(vid)
        return j, vid

    def test_digest(self, S, capture):
        s, mails = capture
        mon = datetime(2030, 1, 7, 17, 30, tzinfo=timezone.utc)  # Monday 9:30 AM Pacific
        h1, v1 = self.mk_host()
        h2, v2 = self.mk_host()
        h3, _ = self.mk_host(prefs={"summary": False})
        h4, _ = self.mk_host(venue=False)
        for d in (1, 3):
            DB.venue_follows.insert_one({"venue_id": v1, "user_id": f"TEST_f{d}_{v1}", "created_at": mon - timedelta(days=d)})
        DB.venue_follows.insert_one({"venue_id": v1, "user_id": f"TEST_old_{v1}", "created_at": mon - timedelta(days=20)})
        ups = [("TEST_ likes3 <b>", 3, 0, 2, False), ("TEST_ top one", 1, 2, 4, False), ("TEST_ too old", 9, 9, 9, False),
               ("TEST_ deleted", 9, 9, 1, True), ("TEST_ scheduled", 9, 9, -1, False)]
        for text, likes, reps, days, deleted in ups:
            i = uid()
            DB.venue_updates.insert_one({"id": i, "venue_id": v1, "text": text, "by": h1["user"]["id"], "deleted": deleted, "created_at": mon - timedelta(days=days),
                                         "likes": [f"l{k}" for k in range(likes)],
                                         "replies": [{"id": uid(), "user_id": "x", "name": "X", "text": "r", "created_at": mon} for _ in range(reps)]})
            C["updates"].append(i)
        mk_event(S, mon - timedelta(days=2), title="TEST_ Night A", venue_id=v1, tickets_sold=40)
        mk_event(S, mon - timedelta(days=5), title="TEST_ Night Best", venue_id=v1, tickets_sold=60)
        mk_event(S, mon - timedelta(days=8), title="TEST_ Night Old", venue_id=v1, tickets_sold=90)
        mk_event(S, mon + timedelta(days=3), title="TEST_ Night Future", venue_id=v1, tickets_sold=95)
        # not Monday / before 9am Pacific
        assert run(s.send_host_digest(mon + timedelta(days=1))) == 0
        assert run(s.send_host_digest(datetime(2030, 1, 7, 16, 59, tzinfo=timezone.utc))) == 0  # 8:59 PST
        assert not mails
        run(s.send_host_digest(mon))
        by = {m["to"]: m for m in mails}
        e1, e2 = h1["user"]["email"], h2["user"]["email"]
        assert e1 in by and e2 in by and h3["user"]["email"] not in by and h4["user"]["email"] not in by
        html1 = by[e1]["html"]
        assert "<b>2</b> new followers (3 total)" in html1 and by[e1]["subject"].endswith("+2 followers")
        assert "TEST_ top one" in html1 and "♥ 1 · 💬 2" in html1 and "too old" not in html1 and "scheduled" not in html1
        assert "TEST_ Night Best" in html1 and "60 tickets" in html1
        html2 = by[e2]["html"]
        assert "No updates posted this week" in html2 and "No tickets sold last week" in html2 and "<b>0</b> new followers (0 total)" in html2
        for hh in (h1, h2, h3, h4):
            assert DB.users.find_one({"id": hh["user"]["id"]})["host_digest_week"] == "2030-W02"
        mails.clear()
        run(s.send_host_digest(mon + timedelta(hours=5)))  # same week
        assert not mails
        run(s.send_host_digest(mon + timedelta(days=7)))  # next Monday
        assert e1 in {m["to"] for m in mails}

    def test_escape(self, S, capture):
        s, mails = capture
        mon = datetime(2030, 1, 21, 18, tzinfo=timezone.utc)
        h1, v1 = self.mk_host()
        i = uid()
        DB.venue_updates.insert_one({"id": i, "venue_id": v1, "text": "TEST_ <script>x</script>", "by": "x", "deleted": False, "created_at": mon - timedelta(days=1)})
        C["updates"].append(i)
        run(s.send_host_digest(mon))
        html = next(m["html"] for m in mails if m["to"] == h1["user"]["email"])
        assert "<script>" not in html and "&lt;script&gt;" in html
