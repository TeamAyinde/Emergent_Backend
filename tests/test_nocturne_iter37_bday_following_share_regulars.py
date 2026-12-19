"""Iteration 37: morning birthday list for hosts, Following feed, promoter share links, weekly-party regulars + VIP."""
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
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
T = 90
C = {"users": [], "events": [], "tickets": [], "vips": [], "follows": [], "bday_touched": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731
# Fixed far-future "now" so the live alerts loop never touches these TEST_ events. 2031-07-15 09:30 PDT
FIX_NOW = datetime(2031, 7, 15, 16, 30, tzinfo=timezone.utc)


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


@pytest.fixture(scope="module")
def S():
    s = {k: login(f"{k}@nocturne.app", pw) for k, pw in
         (("guest", "GuestPass123!"), ("promoter", "PromoterPass123!"), ("venue", "VenuePass123!"), ("admin", "AdminPass123!"))}
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    venues = list(DB.venues.find({"owner_id": vu["id"]}, {"_id": 0}))
    s["venue_id"] = next(v["id"] for v in venues if "Sentinel" not in v["name"])
    s["venue_name"] = next(v["name"] for v in venues if v["id"] == s["venue_id"])
    s["venue_uid"] = vu["id"]
    s["other_venue"] = DB.venues.find_one({"owner_id": {"$ne": vu["id"]}}, {"_id": 0, "id": 1})["id"]
    s["guest_uid"] = DB.users.find_one({"email": "guest@nocturne.app"})["id"]
    yield s
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    for vid, u in C["vips"]:
        DB.venue_vips.delete_one({"venue_id": vid, "user_id": u})
    for vid, u in C["follows"]:
        DB.venue_follows.delete_one({"venue_id": vid, "user_id": u})
    for eid in C["bday_touched"]:
        DB.events.update_one({"id": eid}, {"$unset": {"bday_sent": ""}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def mk_user(name, **kw):
    u = {"id": uid(), "email": f"test_i37_{uuid.uuid4().hex[:8]}@nocturne.app", "full_name": name, "role": "guest",
         "membership_tier": "member", "created_at": NOW(), **kw}
    DB.users.insert_one(dict(u))
    C["users"].append(u["id"])
    return u


def mk_event(S, date, venue_id=None, **kw):
    e = {"id": uid(), "title": f"TEST_ I37 {uuid.uuid4().hex[:4]}", "venue_id": venue_id or S["venue_id"], "venue_name": S["venue_name"],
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


# ---------- Birthday reminders ----------
class TestBirthdayReminders:
    @pytest.fixture(scope="class")
    def W(self, S):
        """Tonight (2031-07-15 PDT) events + birthday guests."""
        sys.path.insert(0, "/app/backend")
        import server  # noqa: F401,E402
        # any non-TEST events in the fixed window would be touched; remember to unset
        others = [e["id"] for e in DB.events.find({"date": {"$gte": FIX_NOW, "$lte": FIX_NOW + timedelta(hours=22)}, "bday_sent": {"$ne": True}}, {"id": 1})]
        C["bday_touched"].extend(others)
        w = {}
        w["e1"] = mk_event(S, datetime(2031, 7, 16, 5, 0, tzinfo=timezone.utc))   # 22:00 PDT tonight
        w["e2"] = mk_event(S, datetime(2031, 7, 16, 8, 0, tzinfo=timezone.utc))   # 01:00 PDT -> belongs to tonight
        w["e3"] = mk_event(S, datetime(2031, 7, 16, 14, 0, tzinfo=timezone.utc))  # 07:00 PDT tomorrow morning -> not tonight
        w["e4"] = mk_event(S, datetime(2031, 7, 16, 4, 0, tzinfo=timezone.utc))   # tonight, no birthdays
        a = mk_user("TEST_Alice A", birthday="07-16")
        d = mk_user("TEST_Dana D", birthday="07-14")
        b = mk_user("TEST_Bob B", birthday="07-15")    # cancelled ticket
        r = mk_user("TEST_Rae R", birthday="07-15")    # refunded ticket
        c = mk_user("TEST_Carl C", birthday="08-30")   # far
        n = mk_user("TEST_Nobday N")
        mk_ticket(w["e1"]["id"], a["id"]); mk_ticket(w["e1"]["id"], a["id"])  # duplicate tickets -> counted once
        mk_ticket(w["e1"]["id"], d["id"])
        mk_ticket(w["e1"]["id"], b["id"], status="cancelled")
        mk_ticket(w["e1"]["id"], r["id"], status="refunded")
        mk_ticket(w["e1"]["id"], c["id"]); mk_ticket(w["e1"]["id"], n["id"])
        mk_ticket(w["e2"]["id"], d["id"])
        mk_ticket(w["e3"]["id"], a["id"])
        mk_ticket(w["e4"]["id"], c["id"]); mk_ticket(w["e4"]["id"], n["id"])
        w["users"] = {"a": a, "d": d}
        return w

    def _call(self, monkeypatch, now):
        sys.path.insert(0, "/app/backend")
        import server  # noqa: F401,E402
        import routes.notify as rnotify  # noqa: E402
        import routes.social as social  # noqa: E402
        calls, jobs = [], []
        monkeypatch.setattr(social, "notify", lambda ids, title, msg, url="", key=None, kind="updates": calls.append(
            {"ids": ids, "title": title, "msg": msg, "url": url, "key": key}))

        def bg(coro):
            jobs.append({k: v for k, v in coro.cr_frame.f_locals.items()} if coro.cr_frame else {})
            coro.close()
        monkeypatch.setattr(rnotify, "background", bg)
        sent = run(social.send_birthday_reminders(now))
        return sent, calls, jobs

    def test_before_9am_does_nothing(self, S, W, monkeypatch):
        sent, calls, jobs = self._call(monkeypatch, datetime(2031, 7, 15, 15, 30, tzinfo=timezone.utc))  # 08:30 PDT
        assert sent == 0 and calls == [] and jobs == []
        assert not DB.events.find_one({"id": W["e1"]["id"]}).get("bday_sent")

    def test_sends_one_push_and_email_per_event(self, S, W, monkeypatch):
        sent, calls, jobs = self._call(monkeypatch, FIX_NOW)
        mine = {c["url"].split("/")[-1]: c for c in calls if c["url"].split("/")[-1] in {W[k]["id"] for k in ("e1", "e2", "e3", "e4")}}
        assert set(mine) == {W["e1"]["id"], W["e2"]["id"]}, calls
        c1, c2 = mine[W["e1"]["id"]], mine[W["e2"]["id"]]
        assert c1["title"] == "🎂 2 birthdays tonight", c1
        assert "TEST_Alice" in c1["msg"] and "TEST_Dana" in c1["msg"] and "TEST_Bob" not in c1["msg"] and "TEST_Rae" not in c1["msg"]
        assert c1["msg"].count("TEST_Alice") == 1
        assert c1["url"] == f"/host/live/{W['e1']['id']}" and c1["key"] == f"bday-list-{W['e1']['id']}"
        assert S["venue_uid"] in c1["ids"]
        assert c2["title"] == "🎂 1 birthday tonight", c2
        subjects = [j.get("subject", "") for j in jobs]
        assert any(s == f"🎂 2 birthdays tonight · {W['e1']['title']}" for s in subjects), subjects
        assert any(j.get("to") == "venue@nocturne.app" for j in jobs), jobs
        assert DB.events.find_one({"id": W["e1"]["id"]}).get("bday_sent") is True
        assert DB.events.find_one({"id": W["e4"]["id"]}).get("bday_sent") is True   # no birthdays: marked, nothing sent
        assert not DB.events.find_one({"id": W["e3"]["id"]}).get("bday_sent")       # tomorrow morning: untouched

    def test_never_repeats(self, S, W, monkeypatch):
        sent, calls, jobs = self._call(monkeypatch, FIX_NOW + timedelta(hours=1))
        ids = {W[k]["id"] for k in ("e1", "e2", "e4")}
        assert not [c for c in calls if c["url"].split("/")[-1] in ids]

    def test_email_respects_summary_pref(self, S, monkeypatch):
        DB.users.update_one({"id": S["venue_uid"]}, {"$set": {"email_prefs.summary": False}})
        try:
            e = mk_event(S, datetime(2031, 8, 21, 5, 0, tzinfo=timezone.utc))  # 2031-08-20 22:00 PDT
            u = mk_user("TEST_Eve E", birthday="08-20")
            mk_ticket(e["id"], u["id"])
            others = [x["id"] for x in DB.events.find({"date": {"$gte": datetime(2031, 8, 20, 17, 0, tzinfo=timezone.utc),
                                                                 "$lte": datetime(2031, 8, 21, 15, 0, tzinfo=timezone.utc)}, "id": {"$ne": e["id"]}}, {"id": 1})]
            C["bday_touched"].extend(others)
            sent, calls, jobs = self._call(monkeypatch, datetime(2031, 8, 20, 17, 0, tzinfo=timezone.utc))  # 10:00 PDT
            assert any(c["url"].endswith(e["id"]) for c in calls)
            assert not any(j.get("to") == "venue@nocturne.app" for j in jobs), jobs
        finally:
            DB.users.update_one({"id": S["venue_uid"]}, {"$unset": {"email_prefs.summary": ""}})

    def test_local_night_edge_birthday_3_days_before(self, S, monkeypatch):
        """Birthday exactly 3 days before the venue-local night of a 22:00 PDT party (UTC date is a day later)."""
        e = mk_event(S, datetime(2031, 9, 11, 5, 0, tzinfo=timezone.utc))  # 2031-09-10 22:00 PDT
        u = mk_user("TEST_Edge E", birthday="09-07")
        mk_ticket(e["id"], u["id"])
        sent, calls, jobs = self._call(monkeypatch, datetime(2031, 9, 10, 17, 0, tzinfo=timezone.utc))
        assert any(c["url"].endswith(e["id"]) for c in calls), "birthday 3 days before local night missed (UTC date used)"


# ---------- Following feed ----------
class TestFollowing:
    def test_following_list(self, S):
        r = requests.post(f"{API}/auth/register", json={"email": f"test_i37_{uuid.uuid4().hex[:8]}@nocturne.app", "password": "TestPass123!",
                                                        "role": "guest", "full_name": "TEST_ I37 F", "membership_tier": "member",
                                                        "marketing_opt_in": False}, timeout=T)
        assert r.status_code == 201, r.text
        u = r.json()
        C["users"].append(u["user"]["id"])
        g = requests.get(f"{API}/me/following", headers=h(u), timeout=T)
        assert g.status_code == 200 and g.json() == {"venue_ids": []}
        C["follows"].append((S["venue_id"], u["user"]["id"]))
        assert requests.post(f"{API}/venues/{S['venue_id']}/follow", headers=h(u), timeout=T).json()["following"] is True
        assert requests.get(f"{API}/me/following", headers=h(u), timeout=T).json()["venue_ids"] == [S["venue_id"]]
        requests.delete(f"{API}/venues/{S['venue_id']}/follow", headers=h(u), timeout=T)
        assert requests.get(f"{API}/me/following", headers=h(u), timeout=T).json()["venue_ids"] == []

    def test_following_unauth(self):
        assert requests.get(f"{API}/me/following", timeout=T).status_code == 401


# ---------- Promoter share link ----------
class TestInvitePage:
    def test_code_applied(self, S):
        e = mk_event(S, NOW() + timedelta(days=5))
        r = requests.get(f"{API}/invite/{e['id']}", params={"code": "marco1"}, timeout=T)
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        assert "MARCO1" in r.text and f"frontend://event/{e['id']}?code=MARCO1" in r.text and "Open in Nocturne" in r.text

    def test_code_sanitized(self, S):
        e = mk_event(S, NOW() + timedelta(days=5))
        r = requests.get(f"{API}/invite/{e['id']}", params={"code": "<script>alert(1)</script>"}, timeout=T)
        # (page ends with a Cloudflare-injected <script>; only the code itself must be clean)
        assert r.status_code == 200 and "<script>alert" not in r.text.lower() and "alert(1)" not in r.text
        assert "?code=SCRIPTALERT1SCRI'" in r.text  # alnum only, max 16
        r2 = requests.get(f"{API}/invite/{e['id']}", params={"code": "ABCDEFGHIJKLMNOPQRSTUV"}, timeout=T)
        assert "?code=ABCDEFGHIJKLMNOP'" in r2.text

    def test_no_code_and_404(self, S):
        e = mk_event(S, NOW() + timedelta(days=5))
        r = requests.get(f"{API}/invite/{e['id']}", timeout=T)
        assert r.status_code == 200 and "?code=" not in r.text and "Promoter code" not in r.text
        assert requests.get(f"{API}/invite/nope-{uid()}", timeout=T).status_code == 404


# ---------- Regulars ----------
class TestRegulars:
    @pytest.fixture(scope="class")
    def R(self, S):
        title = f"TEST_ I37 Weekly {uuid.uuid4().hex[:4]}"
        sid = f"TEST_series_{uuid.uuid4().hex[:6]}"
        now = NOW()
        evs = [mk_event(S, now - timedelta(days=7 * k), title=title, series_id=sid) for k in (3, 2, 1)]
        renamed = mk_event(S, now - timedelta(days=28), title=f"{title} renamed", series_id=sid)  # same series, new title
        no_series = mk_event(S, now - timedelta(days=35), title=title)  # same title, no series
        other_venue = mk_event(S, now - timedelta(days=14), venue_id=S["other_venue"], title=title)  # excluded
        a, b, c, d, x = (mk_user(f"TEST_Reg {k}") for k in "ABCDX")
        for e in (evs[0], evs[1], evs[2], renamed):
            mk_ticket(e["id"], a["id"], checked_in=True)
        mk_ticket(evs[2]["id"], a["id"], checked_in=True)  # duplicate ticket same night
        mk_ticket(evs[1]["id"], b["id"], checked_in=True); mk_ticket(evs[2]["id"], b["id"], checked_in=True)  # 2, recent
        mk_ticket(no_series["id"], c["id"], checked_in=True); mk_ticket(evs[0]["id"], c["id"], checked_in=True)  # 2, older
        mk_ticket(evs[2]["id"], d["id"], checked_in=True)
        mk_ticket(evs[2]["id"], x["id"], checked_in=False)
        for k in range(4):  # other-venue check-ins don't count
            mk_ticket(other_venue["id"], x["id"], checked_in=True)
        extra = [mk_user(f"TEST_Reg E{k}") for k in range(18)]
        for u in extra:
            mk_ticket(evs[0]["id"], u["id"], checked_in=True)
        return {"eid": evs[2]["id"], "a": a, "b": b, "c": c, "d": d, "x": x}

    def test_ranking_and_shape(self, S, R):
        r = requests.get(f"{API}/host/events/{R['eid']}/regulars", headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["venue_id"] == S["venue_id"] and j["weeks"] == 5
        regs = j["regulars"]
        assert len(regs) == 20
        assert [x["user_id"] for x in regs[:3]] == [R["a"]["id"], R["b"]["id"], R["c"]["id"]], regs[:4]
        assert [x["nights"] for x in regs[:3]] == [4, 2, 2]
        assert R["x"]["id"] not in [x["user_id"] for x in regs]
        assert regs[0]["name"] == "TEST_Reg A" and regs[0]["vip"] is False and "last" in regs[0] and "photo_url" in regs[0]

    def test_permissions(self, S, R):
        assert requests.get(f"{API}/host/events/{R['eid']}/regulars", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/host/events/{R['eid']}/regulars", headers=h(S["promoter"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/host/events/{R['eid']}/regulars", headers=h(S["admin"]), timeout=T).status_code == 200
        assert requests.get(f"{API}/host/events/{R['eid']}/regulars", timeout=T).status_code == 401
        assert requests.get(f"{API}/host/events/nope-{uid()}/regulars", headers=h(S["venue"]), timeout=T).status_code == 404

    def test_vip_toggle_reflects(self, S, R):
        vid, b = S["venue_id"], R["b"]["id"]
        C["vips"].append((vid, b))
        p = requests.put(f"{API}/host/venues/{vid}/vips/{b}", json={"note": "Weekly regular"}, headers=h(S["venue"]), timeout=T)
        assert p.status_code == 200 and p.json()["vip"] is True
        regs = requests.get(f"{API}/host/events/{R['eid']}/regulars", headers=h(S["venue"]), timeout=T).json()["regulars"]
        assert next(x for x in regs if x["user_id"] == b)["vip"] is True
        dd = requests.delete(f"{API}/host/venues/{vid}/vips/{b}", headers=h(S["venue"]), timeout=T)
        assert dd.status_code == 200 and dd.json()["vip"] is False
        regs = requests.get(f"{API}/host/events/{R['eid']}/regulars", headers=h(S["venue"]), timeout=T).json()["regulars"]
        assert next(x for x in regs if x["user_id"] == b)["vip"] is False
        assert requests.put(f"{API}/host/venues/{vid}/vips/{b}", json={}, headers=h(S["guest"]), timeout=T).status_code == 403
