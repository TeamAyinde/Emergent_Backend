"""Iteration 36: venue follows + new-party alerts, edit whole weekly series, promoter badge by code, birthday perks."""
import asyncio
import os
import sys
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
C = {"users": [], "events": [], "series": [], "tickets": [], "staff": [], "follows": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
UTC = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731
BADGE_MONTH = (NOW().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")  # last completed month


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(role="guest", name="TEST_ I36"):
    email = f"test_i36_{uuid.uuid4().hex[:8]}@nocturne.app"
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
    s["venue_uid"] = vu["id"]
    s["other_venue"] = DB.venues.find_one({"owner_id": {"$ne": vu["id"]}}, {"_id": 0, "id": 1})
    s["promoter_uid"] = DB.users.find_one({"email": "promoter@nocturne.app"})["id"]
    s["badge_orig"] = DB.promoter_badges.find_one({"_id": BADGE_MONTH})
    s["guest_bday"] = DB.users.find_one({"email": "guest@nocturne.app"}, {"birthday": 1}).get("birthday", "__unset__")
    yield s
    DB.events.delete_many({"series_id": {"$in": C["series"]}, "title": {"$regex": "^TEST_"}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.door_staff.delete_many({"id": {"$in": C["staff"]}})
    DB.venue_follows.delete_many({"user_id": {"$in": C["users"]}})
    for vid, u in C["follows"]:
        DB.venue_follows.delete_one({"venue_id": vid, "user_id": u})
    if s["badge_orig"]:
        DB.promoter_badges.replace_one({"_id": BADGE_MONTH}, s["badge_orig"])
    else:
        DB.promoter_badges.delete_one({"_id": BADGE_MONTH})
    DB.notifications.delete_many({"user_id": {"$in": C["users"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def mk_event(S, date, **kw):
    e = {"id": uid(), "title": f"TEST_ I36 {uuid.uuid4().hex[:4]}", "venue_id": S["venue_id"], "venue_name": S["venue_name"], "city": "Miami",
         "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW(), **kw}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    C["series"].append(e["id"])
    return e


def mk_ticket(eid, user_id, **kw):
    t = {"id": uid(), "event_id": eid, "user_id": user_id, "quantity": 1, "checked_in": False, "status": "confirmed",
         "total_paid": 0, "created_at": NOW(), **kw}
    DB.tickets.insert_one(dict(t))
    C["tickets"].append(t["id"])
    return t


# ---------- Venue follows ----------
class TestFollow:
    def test_follow_toggle_idempotent(self, S):
        g = register()
        vid = S["venue_id"]
        base = requests.get(f"{API}/venues/{vid}/follow", headers=h(g), timeout=T)
        assert base.status_code == 200 and base.json()["following"] is False
        n0 = base.json()["followers"]
        r1 = requests.post(f"{API}/venues/{vid}/follow", headers=h(g), timeout=T)
        assert r1.status_code == 200 and r1.json() == {"following": True, "followers": n0 + 1}
        r2 = requests.post(f"{API}/venues/{vid}/follow", headers=h(g), timeout=T)
        assert r2.json() == {"following": True, "followers": n0 + 1}  # idempotent
        assert DB.venue_follows.count_documents({"venue_id": vid, "user_id": g["user"]["id"]}) == 1
        assert requests.get(f"{API}/venues/{vid}/follow", headers=h(g), timeout=T).json()["following"] is True
        d = requests.delete(f"{API}/venues/{vid}/follow", headers=h(g), timeout=T)
        assert d.status_code == 200 and d.json() == {"following": False, "followers": n0}

    def test_follow_unknown_and_unauth(self, S):
        g = register()
        assert requests.post(f"{API}/venues/nope-{uid()}/follow", headers=h(g), timeout=T).status_code == 404
        assert requests.post(f"{API}/venues/{S['venue_id']}/follow", timeout=T).status_code in (401, 403)

    def test_alert_followers_resolves_followers_excluding_creator(self, S, monkeypatch):
        sys.path.insert(0, "/app/backend")
        import server  # noqa: F401,E402  (load app first: routes import from server)
        import routes.social as social  # noqa: E402
        f1, f2 = register(), register()
        for u in (f1, f2):
            requests.post(f"{API}/venues/{S['venue_id']}/follow", headers=h(u), timeout=T)
        # the creator also follows (must be excluded)
        DB.venue_follows.update_one({"venue_id": S["venue_id"], "user_id": S["venue_uid"]}, {"$setOnInsert": {"created_at": NOW()}}, upsert=True)
        C["follows"].append((S["venue_id"], S["venue_uid"]))
        calls = []
        monkeypatch.setattr(social, "notify", lambda ids, title, msg, url="", key=None, kind="updates": calls.append((ids, title, msg, url, key, kind)))

        import routes.notify as rnotify  # noqa: E402
        jobs = []
        monkeypatch.setattr(rnotify, "background", lambda coro: jobs.append(coro))

        async def run():
            social.alert_followers({"id": "TEST_x", "venue_id": S["venue_id"], "venue_name": S["venue_name"], "title": "TEST_ party",
                                    "date": NOW(), "created_by": S["venue_uid"]}, weeks=3)
            await jobs[0]  # followers are looked up and pushed in batches of 100
            return calls[0][0]
        ids = asyncio.run(run())
        assert f1["user"]["id"] in ids and f2["user"]["id"] in ids and S["venue_uid"] not in ids
        assert "every week for 3 weeks" in calls[0][2] and calls[0][3] == "/event/TEST_x" and calls[0][5] == "updates"

    def test_create_event_and_repeat_return_ok_with_followers(self, S):
        # alert_followers is fire-and-forget; verify the endpoints still succeed with followers present
        when = (NOW() + timedelta(days=5)).replace(microsecond=0)
        r = requests.post(f"{API}/events", headers=h(S["venue"]), timeout=T, json={
            "title": "TEST_ I36 Follow Party", "venue_id": S["venue_id"], "date": when.isoformat(), "price": 20,
            "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_"})
        assert r.status_code == 201, r.text
        eid = r.json()["id"]
        C["events"].append(eid)
        C["series"].append(eid)
        rp = requests.post(f"{API}/host/events/{eid}/repeat", json={"weeks": 2}, headers=h(S["venue"]), timeout=T)
        assert rp.status_code == 200 and rp.json()["created"] == 2, rp.text


# ---------- Edit whole series ----------
class TestSeries:
    def test_edit_series_updates_other_upcoming_weeks(self, S):
        start = (NOW() + timedelta(days=2)).replace(microsecond=0)
        ev = mk_event(S, start, doors_at=start - timedelta(hours=1), ends_at=start + timedelta(hours=5))
        r = requests.post(f"{API}/host/events/{ev['id']}/repeat", json={"weeks": 3}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json()["created"] == 3
        past = mk_event(S, NOW() - timedelta(days=5), series_id=ev["id"], title="TEST_ I36 past")
        before = {e["id"]: e for e in DB.events.find({"series_id": ev["id"]}, {"_id": 0})}
        u = requests.put(f"{API}/host/events/{ev['id']}/series", headers=h(S["venue"]), timeout=T,
                         json={"price": 44.5, "title": "  TEST_ I36 Renamed ", "description": "TEST_ new", "shift_minutes": 60})
        assert u.status_code == 200 and u.json() == {"updated": 3}, u.text
        after = {e["id"]: e for e in DB.events.find({"series_id": ev["id"]}, {"_id": 0})}
        assert after[ev["id"]]["price"] == 25.0 and UTC(after[ev["id"]]["date"]) == start  # this event untouched
        assert after[past["id"]]["price"] == 25.0 and after[past["id"]]["title"] == "TEST_ I36 past"
        copies = [i for i in after if i not in (ev["id"], past["id"])]
        assert len(copies) == 3
        for i in copies:
            a, b = after[i], before[i]
            assert a["price"] == 44.5 and a["title"] == "TEST_ I36 Renamed" and a["description"] == "TEST_ new"
            assert UTC(a["date"]) == UTC(b["date"]) + timedelta(minutes=60)
            assert UTC(a["doors_at"]) == UTC(b["doors_at"]) + timedelta(minutes=60)
            assert UTC(a["ends_at"]) == UTC(b["ends_at"]) + timedelta(minutes=60)
        S["series_ev"] = ev

    def test_edit_series_errors(self, S):
        lone = mk_event(S, NOW() + timedelta(days=4))
        r = requests.put(f"{API}/host/events/{lone['id']}/series", json={"price": 10}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 400, r.text
        ev = S["series_ev"]
        assert requests.put(f"{API}/host/events/{ev['id']}/series", json={"image_url": "http://x.com/a.jpg"},
                            headers=h(S["venue"]), timeout=T).status_code == 400
        assert requests.put(f"{API}/host/events/{ev['id']}/series", json={"shift_minutes": 20000},
                            headers=h(S["venue"]), timeout=T).status_code == 422
        assert requests.put(f"{API}/host/events/{ev['id']}/series", json={"price": 1},
                            headers=h(S["guest"]), timeout=T).status_code in (401, 403)
        other = register("venue_owner", "TEST_ I36 Other Owner")
        assert requests.put(f"{API}/host/events/{ev['id']}/series", json={"price": 1},
                            headers=h(other), timeout=T).status_code in (403, 404)

    def test_admin_can_edit_series(self, S):
        ev = S["series_ev"]
        r = requests.put(f"{API}/host/events/{ev['id']}/series", json={"price": 50}, headers=h(S["admin"]), timeout=T)
        assert r.status_code == 200 and r.json()["updated"] == 3, r.text


# ---------- Promoter badge by code ----------
class TestPromoterByCode:
    def test_marco_with_badge(self, S):
        DB.promoter_badges.update_one({"_id": BADGE_MONTH}, {"$set": {"top": [S["promoter_uid"]]}}, upsert=True)
        r = requests.get(f"{API}/promoters/by-code/marco1", headers=h(S["guest"]), timeout=T)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["name"] == "Marco" and d["user_id"] == S["promoter_uid"] and "photo_url" in d
        assert any(b["month"] == BADGE_MONTH and b["rank"] == 1 and b["label"].startswith("Top Promoter") for b in d["badges"]), d

    def test_unknown_nonpromoter_unauth(self, S):
        assert requests.get(f"{API}/promoters/by-code/ZZZZ99", headers=h(S["guest"]), timeout=T).status_code == 404
        gcode = DB.users.find_one({"email": "guest@nocturne.app"}).get("referral_code")
        if gcode:
            assert requests.get(f"{API}/promoters/by-code/{gcode}", headers=h(S["guest"]), timeout=T).status_code == 404
        assert requests.get(f"{API}/promoters/by-code/MARCO1", timeout=T).status_code in (401, 403)


# ---------- Birthday ----------
class TestBirthday:
    def test_profile_birthday_validation_and_privacy(self, S):
        g = register()
        r = requests.put(f"{API}/me/profile", json={"birthday": "07-14"}, headers=h(g), timeout=T)
        assert r.status_code == 200 and r.json()["birthday"] == "07-14", r.text
        assert requests.get(f"{API}/me/profile", headers=h(g), timeout=T).json()["birthday"] == "07-14"
        for bad in ("13-40", "7-14", "00-10", "12-32", "abc"):
            assert requests.put(f"{API}/me/profile", json={"birthday": bad}, headers=h(g), timeout=T).status_code == 422, bad
        pub = requests.get(f"{API}/users/{g['user']['id']}/profile", headers=h(S["guest"]), timeout=T)
        assert pub.status_code == 200 and pub.json().get("birthday") is None
        own_pub = requests.get(f"{API}/users/{g['user']['id']}/profile", headers=h(g), timeout=T)
        assert own_pub.json().get("birthday") is None
        c = requests.put(f"{API}/me/profile", json={"birthday": ""}, headers=h(g), timeout=T)
        assert c.status_code == 200 and c.json()["birthday"] is None
        assert not requests.get(f"{API}/me/profile", headers=h(g), timeout=T).json()["birthday"]

    def test_guest_search_birthday_soon_and_perk(self, S):
        night = (NOW() + timedelta(days=1)).replace(microsecond=0)
        ev = mk_event(S, night)
        bd = register(name="TEST_ I36 Bday Near")
        far = register(name="TEST_ I36 Bday Far")
        requests.put(f"{API}/me/profile", json={"birthday": (night + timedelta(days=2)).strftime("%m-%d")}, headers=h(bd), timeout=T)
        requests.put(f"{API}/me/profile", json={"birthday": (night + timedelta(days=60)).strftime("%m-%d")}, headers=h(far), timeout=T)
        t1, t2 = mk_ticket(ev["id"], bd["user"]["id"]), mk_ticket(ev["id"], far["user"]["id"])
        r = requests.get(f"{API}/host/events/{ev['id']}/guests", params={"q": "i36 bday"}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        hits = {x["ticket_id"]: x for x in r.json()}
        assert hits[t1["id"]]["birthday_soon"] is True and hits[t2["id"]]["birthday_soon"] is False
        assert hits[t1["id"]]["birthday_perk"] is None
        assert "birthday" not in hits[t1["id"]]  # raw birthday never leaked

        staff = register(name="TEST_ I36 Door")
        sid = uid()
        DB.door_staff.insert_one({"id": sid, "venue_id": S["venue_id"], "user_id": staff["user"]["id"], "active": True,
                                  "every_night": True, "created_at": NOW()})
        C["staff"].append(sid)
        url = f"{API}/host/events/{ev['id']}/guests/{t1['id']}/birthday-perk"
        assert requests.put(url, json={"perk": "bottle"}, headers=h(staff), timeout=T).status_code == 403
        assert requests.put(url, json={"perk": "champagne"}, headers=h(S["venue"]), timeout=T).status_code == 422
        assert requests.put(url, json={"perk": "bottle"}, headers=h(bd), timeout=T).status_code in (403, 404)
        ok = requests.put(url, json={"perk": "bottle", "note": "TEST_ enjoy"}, headers=h(S["venue"]), timeout=T)
        assert ok.status_code == 200 and ok.json()["birthday_perk"]["perk"] == "bottle", ok.text
        assert DB.tickets.find_one({"id": t1["id"]})["birthday_perk"]["perk"] == "bottle"
        again = requests.put(url, json={"perk": "entry"}, headers=h(S["admin"]), timeout=T)
        assert again.status_code == 400, again.text
        r2 = requests.get(f"{API}/host/events/{ev['id']}/guests", params={"q": "i36 bday near"}, headers=h(S["venue"]), timeout=T)
        assert r2.json()[0]["birthday_perk"] == "bottle"
        # admin can offer on the other ticket
        a = requests.put(f"{API}/host/events/{ev['id']}/guests/{t2['id']}/birthday-perk", json={"perk": "entry"}, headers=h(S["admin"]), timeout=T)
        assert a.status_code == 200
        # wrong event/ticket pair -> 404
        assert requests.put(f"{API}/host/events/{ev['id']}/guests/{uid()}/birthday-perk", json={"perk": "entry"},
                            headers=h(S["venue"]), timeout=T).status_code == 404

    def test_birthday_near_unit(self):
        sys.path.insert(0, "/app/backend")
        import server  # noqa: F401,E402
        from routes.social import birthday_near  # noqa: E402
        d = datetime(2026, 12, 30, 23, tzinfo=timezone.utc)
        assert birthday_near("01-01", d) and birthday_near("12-27", d) and not birthday_near("01-05", d)
        assert birthday_near("02-29", datetime(2027, 2, 27, tzinfo=timezone.utc))
        assert not birthday_near("", d) and not birthday_near(None, d) and not birthday_near("xx", d)
