"""Iteration 38: birthday-week banner, promoter link stats, regulars rewards, venue updates feed."""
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
C = {"users": [], "events": [], "tickets": [], "updates": [], "links": [], "follows": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(name, city):
    email = f"test_i38_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": name, "city": city}, timeout=T)
    assert r.status_code in (200, 201), r.text
    j = r.json()
    C["users"].append(j["user"]["id"])
    return j


@pytest.fixture(scope="module")
def S():
    s = {k: login(f"{k}@nocturne.app", pw) for k, pw in
         (("guest", "GuestPass123!"), ("promoter", "PromoterPass123!"), ("venue", "VenuePass123!"), ("admin", "AdminPass123!"))}
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    venues = list(DB.venues.find({"owner_id": vu["id"]}, {"_id": 0}))
    v = next(v for v in venues if "Sentinel" not in v["name"])
    s.update(venue_id=v["id"], venue_name=v["name"], venue_city=v.get("city") or "Miami", venue_uid=vu["id"])
    s["other_venue"] = DB.venues.find_one({"owner_id": {"$ne": vu["id"]}}, {"_id": 0, "id": 1})["id"]
    s["promoter_uid"] = DB.users.find_one({"email": "promoter@nocturne.app"})["id"]
    orig_perk = {x["id"]: x.get("birthday_perk") for x in DB.venues.find({"id": {"$in": [s["venue_id"], s["other_venue"]]}}, {"_id": 0, "id": 1, "birthday_perk": 1})}
    guest_bday = DB.users.find_one({"email": "guest@nocturne.app"}).get("birthday")
    yield s
    for vid, p in orig_perk.items():
        DB.venues.update_one({"id": vid}, {"$set": {"birthday_perk": p}} if p else {"$unset": {"birthday_perk": ""}})
    if not guest_bday:
        DB.users.update_one({"email": "guest@nocturne.app"}, {"$unset": {"birthday": ""}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.venue_updates.delete_many({"id": {"$in": C["updates"]}})
    for code, eid in C["links"]:
        DB.promoter_links.delete_one({"code": code, "event_id": eid})
    DB.venue_follows.delete_many({"user_id": {"$in": C["users"]}})
    DB.regular_rewards.delete_many({"user_id": {"$in": C["users"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def mk_event(S, date, title=None):
    e = {"id": uid(), "title": title or f"TEST_ I38 {uuid.uuid4().hex[:4]}", "venue_id": S["venue_id"], "venue_name": S["venue_name"],
         "city": "Miami", "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW(), "created_by": S["venue_uid"]}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    return e


def mk_ticket(eid, user_id, **kw):
    t = {"id": uid(), "event_id": eid, "user_id": user_id, "quantity": 1, "checked_in": False, "status": "confirmed",
         "total_paid": 0, "created_at": NOW(), **kw}
    DB.tickets.insert_one(dict(t))
    C["tickets"].append(t["id"])
    return t


# ---------- Birthday week ----------
class TestBirthdayWeek:
    def test_owner_sets_perk_and_venue_shows_it(self, S):
        r = requests.put(f"{API}/host/venues/{S['venue_id']}/info", json={"birthday_perk": "TEST_ free shot on your birthday"}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200, r.text
        v = requests.get(f"{API}/venues/{S['venue_id']}", timeout=T).json()
        assert v.get("birthday_perk") == "TEST_ free shot on your birthday"
        assert requests.put(f"{API}/host/venues/{S['venue_id']}/info", json={"birthday_perk": "x"}, headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.put(f"{API}/host/venues/{S['venue_id']}/info", json={"birthday_perk": "x" * 121}, headers=h(S["venue"]), timeout=T).status_code == 422

    @pytest.mark.parametrize("offset,active", [(0, True), (3, True), (7, True), (-3, True), (8, False), (-4, False)])
    def test_window(self, S, offset, active):
        u = register("TEST_ Bday", S["venue_city"].upper())  # city match is case-insensitive
        md = (datetime.now(timezone.utc).date() + timedelta(days=offset)).strftime("%m-%d")
        r = requests.put(f"{API}/me/profile", json={"birthday": md}, headers=h(u), timeout=T)
        assert r.status_code == 200, r.text
        j = requests.get(f"{API}/me/birthday-week", headers=h(u), timeout=T).json()
        assert j["active"] is active, (offset, j)
        if active:
            assert j["days_until"] == offset
            ids = [v["id"] for v in j["venues"]]
            assert S["venue_id"] in ids
            assert all(v.get("birthday_perk") for v in j["venues"])
            assert all(v["city"].lower() == S["venue_city"].lower() for v in j["venues"])
        else:
            assert j["venues"] == [] and j["days_until"] is None

    def test_no_birthday_inactive_and_city_fallback(self, S):
        u = register("TEST_ Far", "TEST_Nowhereville")
        j = requests.get(f"{API}/me/birthday-week", headers=h(u), timeout=T).json()
        assert j == {"active": False, "days_until": None, "venues": []}
        md = datetime.now(timezone.utc).date().strftime("%m-%d")
        requests.put(f"{API}/me/profile", json={"birthday": md}, headers=h(u), timeout=T)
        j = requests.get(f"{API}/me/birthday-week", headers=h(u), timeout=T).json()
        assert j["active"] and S["venue_id"] in [v["id"] for v in j["venues"]]  # falls back to any city
        assert requests.get(f"{API}/me/birthday-week", timeout=T).status_code in (401, 403)

    @pytest.mark.parametrize("today,bday,expect", [((2026, 12, 29), "01-02", 4), ((2027, 1, 2), "12-30", -3),
                                                    ((2026, 12, 30), "01-06", 7), ((2027, 1, 1), "12-28", None),
                                                    ((2027, 2, 26), "02-29", 3)])
    def test_year_wrap_in_process(self, today, bday, expect):
        sys.path.insert(0, "/app/backend")
        import server  # noqa: F401,E402
        import routes.social as social

        real = social.datetime

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(*today, 12, tzinfo=timezone.utc)

        social.datetime = FakeDT
        try:
            j = run(social.birthday_week({"id": "x", "birthday": bday, "city": "Miami"}))
        finally:
            social.datetime = real
        assert j["days_until"] == expect and j["active"] is (expect is not None), j


# ---------- Promoter link stats ----------
class TestLinkStats:
    def test_opens_and_buyers(self, S):
        e = mk_event(S, NOW() + timedelta(days=5))
        C["links"].append(("MARCO1", e["id"]))
        for code in ("marco1", "MARCO1"):
            assert requests.get(f"{API}/invite/{e['id']}", params={"code": code}, timeout=T).status_code == 200
        assert requests.get(f"{API}/invite/{e['id']}", timeout=T).status_code == 200  # no code: not counted
        row = DB.promoter_links.find_one({"code": "MARCO1", "event_id": e["id"]})
        assert row and row["opens"] == 2
        assert DB.promoter_links.count_documents({"event_id": e["id"]}) == 1
        j = requests.get(f"{API}/promoter/link-stats", headers=h(S["promoter"]), timeout=T).json()
        assert j["code"] == "MARCO1"
        er = next(r for r in j["events"] if r["event_id"] == e["id"])
        assert er["opens"] == 2 and er["buyers"] == 0 and er["conversion"] == 0
        b1, b2 = uid(), uid()
        mk_ticket(e["id"], b1, promoter_id=S["promoter_uid"], quantity=2, promoter_earning=5.0)
        mk_ticket(e["id"], b1, promoter_id=S["promoter_uid"], quantity=1, promoter_earning=2.5)
        mk_ticket(e["id"], b2, promoter_id=S["promoter_uid"], quantity=1, promoter_earning=2.5)
        mk_ticket(e["id"], uid(), quantity=1)  # no promoter: not counted
        j2 = requests.get(f"{API}/promoter/link-stats", headers=h(S["promoter"]), timeout=T).json()
        er = next(r for r in j2["events"] if r["event_id"] == e["id"])
        assert er["buyers"] == 2 and er["tickets"] == 4 and er["earnings"] == 10.0 and er["conversion"] == 100, er
        assert j2["total_opens"] == j["total_opens"] and j2["total_buyers"] == j["total_buyers"] + 2
        assert j2["total_opens"] == sum(r["opens"] for r in j2["events"])

    def test_roles(self, S):
        assert requests.get(f"{API}/promoter/link-stats", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/promoter/link-stats", headers=h(S["venue"]), timeout=T).status_code == 403
        assert requests.get(f"{API}/promoter/link-stats", headers=h(S["admin"]), timeout=T).status_code == 200
        assert requests.get(f"{API}/promoter/link-stats", timeout=T).status_code in (401, 403)


# ---------- Regulars rewards ----------
@pytest.fixture(scope="module")
def R(S):
    title = f"TEST_ I38 Weekly {uuid.uuid4().hex[:4]}"
    past = [mk_event(S, NOW() - timedelta(days=7 * k), title) for k in (1, 2, 3)]
    cur = mk_event(S, NOW() + timedelta(hours=6), title)
    us = [register(f"TEST_ Reg{n} {uuid.uuid4().hex[:4]}", "Miami") for n in ("A", "B", "C")]
    for i, u in enumerate(us):
        for e in past[: 3 - i]:
            mk_ticket(e["id"], u["user"]["id"], checked_in=True)
    ta = mk_ticket(cur["id"], us[0]["user"]["id"])
    return {"eid": cur["id"], "users": us, "ta": ta}


class TestRegularsReward:
    def test_validation_and_roles(self, S, R):
        url = f"{API}/host/events/{R['eid']}/regulars/reward"
        for body in ({"perk": "entry", "top": 0}, {"perk": "entry", "top": 21}, {"perk": "bottle", "top": 3}):
            assert requests.post(url, json=body, headers=h(S["venue"]), timeout=T).status_code == 422, body
        assert requests.post(url, json={"perk": "entry", "top": 2}, headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.post(url, json={"perk": "entry", "top": 2}, headers=h(S["promoter"]), timeout=T).status_code == 403

    def test_send_then_skip(self, S, R):
        url = f"{API}/host/events/{R['eid']}/regulars/reward"
        regs = requests.get(f"{API}/host/events/{R['eid']}/regulars", headers=h(S["venue"]), timeout=T).json()["regulars"]
        assert [r["user_id"] for r in regs[:3]] == [u["user"]["id"] for u in R["users"]]
        r = requests.post(url, json={"perk": "entry", "top": 2}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 200 and r.json() == {"sent": 2, "skipped": 0}, r.text
        r = requests.post(url, json={"perk": "drink", "top": 3}, headers=h(S["admin"]), timeout=T)
        assert r.json() == {"sent": 1, "skipped": 2}, r.text
        a = DB.regular_rewards.find_one({"user_id": R["users"][0]["user"]["id"], "venue_id": S["venue_id"]})
        c = DB.regular_rewards.find_one({"user_id": R["users"][2]["user"]["id"], "venue_id": S["venue_id"]})
        assert a["perk"] == "entry" and a["used"] is False and c["perk"] == "drink"

    def test_guest_search_and_redeem(self, S, R):
        name = R["users"][0]["user"]["full_name"]
        g = requests.get(f"{API}/host/events/{R['eid']}/guests", params={"q": name}, headers=h(S["venue"]), timeout=T).json()
        hit = next(x for x in g if x["ticket_id"] == R["ta"]["id"])
        assert hit["reward"] == "entry"
        url = f"{API}/host/events/{R['eid']}/guests/{R['ta']['id']}/reward-used"
        assert requests.post(url, headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.post(url, headers=h(S["venue"]), timeout=T).status_code == 200
        r2 = requests.post(url, headers=h(S["venue"]), timeout=T)
        assert r2.status_code == 400 and "No reward" in r2.text
        g = requests.get(f"{API}/host/events/{R['eid']}/guests", params={"q": name}, headers=h(S["venue"]), timeout=T).json()
        assert next(x for x in g if x["ticket_id"] == R["ta"]["id"])["reward"] is None
        assert DB.regular_rewards.find_one({"user_id": R["users"][0]["user"]["id"]})["used"] is True
        assert requests.post(f"{API}/host/events/{R['eid']}/guests/nope/reward-used", headers=h(S["venue"]), timeout=T).status_code == 404
        # after redeeming, the regular can be rewarded again
        r = requests.post(f"{API}/host/events/{R['eid']}/regulars/reward", json={"perk": "drink", "top": 1}, headers=h(S["venue"]), timeout=T)
        assert r.json() == {"sent": 1, "skipped": 0}


# ---------- Venue updates ----------
class TestVenueUpdates:
    def test_post_validation_roles(self, S):
        url = f"{API}/host/venues/{S['venue_id']}/updates"
        assert requests.post(url, json={"text": ""}, headers=h(S["venue"]), timeout=T).status_code == 422
        assert requests.post(url, json={"text": "x" * 281}, headers=h(S["venue"]), timeout=T).status_code == 422
        assert requests.post(url, json={"text": "TEST_ x", "image_url": "http://a.com/x.jpg"}, headers=h(S["venue"]), timeout=T).status_code == 400
        assert requests.post(url, json={"text": "TEST_ x"}, headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.post(f"{API}/host/venues/{S['other_venue']}/updates", json={"text": "TEST_ x"}, headers=h(S["venue"]), timeout=T).status_code == 403
        assert requests.post(f"{API}/host/venues/nope/updates", json={"text": "TEST_ x"}, headers=h(S["admin"]), timeout=T).status_code == 403

    def test_feed_flow(self, S):
        url = f"{API}/host/venues/{S['venue_id']}/updates"
        r1 = requests.post(url, json={"text": "  TEST_ first  ", "image_url": "https://images.unsplash.com/photo-1"}, headers=h(S["venue"]), timeout=T)
        assert r1.status_code == 201, r1.text
        u1 = r1.json()
        C["updates"].append(u1["id"])
        assert u1["text"] == "TEST_ first" and u1["venue_name"] == S["venue_name"] and u1["image_url"].startswith("https://")
        u2 = requests.post(url, json={"text": "TEST_ second"}, headers=h(S["admin"]), timeout=T).json()
        C["updates"].append(u2["id"])
        assert u2["image_url"] is None
        u3 = requests.post(f"{API}/host/venues/{S['other_venue']}/updates", json={"text": "TEST_ other"}, headers=h(S["admin"]), timeout=T).json()
        C["updates"].append(u3["id"])
        pub = requests.get(f"{API}/venues/{S['venue_id']}/updates", timeout=T).json()  # public
        ids = [x["id"] for x in pub]
        assert ids.index(u2["id"]) < ids.index(u1["id"]) and u3["id"] not in ids
        f = register("TEST_ Follower", "Miami")
        assert requests.get(f"{API}/me/following/updates", headers=h(f), timeout=T).json() == []
        assert requests.post(f"{API}/venues/{S['venue_id']}/follow", headers=h(f), timeout=T).status_code in (200, 201)
        feed = requests.get(f"{API}/me/following/updates", headers=h(f), timeout=T).json()
        fids = [x["id"] for x in feed]
        assert fids[:2] == [u2["id"], u1["id"]] and u3["id"] not in fids
        assert all(x["venue_id"] == S["venue_id"] for x in feed)
        # delete
        d = f"{url}/{u1['id']}"
        assert requests.delete(d, headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.delete(d, headers=h(S["venue"]), timeout=T).status_code == 200
        assert DB.venue_updates.find_one({"id": u1["id"]})["deleted"] is True  # soft delete
        assert u1["id"] not in [x["id"] for x in requests.get(f"{API}/venues/{S['venue_id']}/updates", timeout=T).json()]
        assert u1["id"] not in [x["id"] for x in requests.get(f"{API}/me/following/updates", headers=h(f), timeout=T).json()]
        assert requests.delete(f"{url}/nope", headers=h(S["venue"]), timeout=T).status_code == 404
        assert requests.get(f"{API}/me/following/updates", timeout=T).status_code in (401, 403)
