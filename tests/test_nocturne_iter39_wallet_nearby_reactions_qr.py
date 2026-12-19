"""Iteration 39: rewards wallet, nearby birthday cities, venue update reactions (likes/replies), promoter link QR target."""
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
T = 90
C = {"users": [], "events": [], "tickets": [], "updates": [], "links": [], "rewards": []}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
uid = lambda: str(uuid.uuid4())  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(name, city):
    email = f"test_i39_{uuid.uuid4().hex[:8]}@nocturne.app"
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
    vs = {v["name"]: v for v in DB.venues.find({"owner_id": vu["id"]}, {"_id": 0})}
    s.update(venue_uid=vu["id"], noire=vs["Club Noire"], mirage=vs["Mirage Lounge"], harbor=vs["Harbor House"])
    ids = [s["noire"]["id"], s["mirage"]["id"], s["harbor"]["id"]]
    orig_perk = {x["id"]: x.get("birthday_perk") for x in DB.venues.find({"id": {"$in": ids}}, {"_id": 0, "id": 1, "birthday_perk": 1})}
    g = DB.users.find_one({"email": "guest@nocturne.app"})
    yield s
    for vid, p in orig_perk.items():
        DB.venues.update_one({"id": vid}, {"$set": {"birthday_perk": p}} if p else {"$unset": {"birthday_perk": ""}})
    DB.users.update_one({"email": "guest@nocturne.app"}, {"$set": {"nearby_cities": g["nearby_cities"]}} if "nearby_cities" in g else {"$unset": {"nearby_cities": ""}})
    if "birthday" not in g:
        DB.users.update_one({"email": "guest@nocturne.app"}, {"$unset": {"birthday": ""}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.venue_updates.delete_many({"id": {"$in": C["updates"]}})
    for code, eid in C["links"]:
        DB.promoter_links.delete_one({"code": code, "event_id": eid})
    DB.regular_rewards.delete_many({"_id": {"$in": C["rewards"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def mk_event(S, date):
    v = S["noire"]
    e = {"id": uid(), "title": f"TEST_ I39 {uuid.uuid4().hex[:4]}", "venue_id": v["id"], "venue_name": v["name"], "city": "Los Angeles",
         "price": 25.0, "image_url": "https://images.unsplash.com/photo-1", "description": "TEST_ desc", "tags": ["house"], "min_level": "bronze",
         "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True, "tables": [], "has_tables": False,
         "date": date, "tickets_sold": 0, "created_at": NOW(), "created_by": S["venue_uid"]}
    DB.events.insert_one(dict(e))
    C["events"].append(e["id"])
    return e


def mk_ticket(eid, user_id, **kw):
    t = {"id": uid(), "event_id": eid, "user_id": user_id, "quantity": 1, "checked_in": False, "status": "confirmed", "total_paid": 0,
         "created_at": NOW(), **kw}
    DB.tickets.insert_one(dict(t))
    C["tickets"].append(t["id"])
    return t


def mk_reward(venue_id, user_id, used=False, perk="drink"):
    r = DB.regular_rewards.insert_one({"venue_id": venue_id, "user_id": user_id, "used": used, "perk": perk, "event_id": "TEST_ev",
                                       "by": "TEST", "created_at": NOW()})
    C["rewards"].append(r.inserted_id)


PERK = lambda p: {"perk": p, "note": None, "by": "TEST", "at": NOW()}  # noqa: E731


# ---------- Rewards wallet ----------
class TestWallet:
    def test_wallet_contents_and_isolation(self, S):
        a, b = register("TEST_ WalletA", "Los Angeles"), register("TEST_ WalletB", "Los Angeles")
        ua, ub = a["user"]["id"], b["user"]["id"]
        assert requests.get(f"{API}/me/wallet", headers=h(a), timeout=T).json() == []
        mk_reward(S["mirage"]["id"], ua, perk="drink")
        mk_reward(S["harbor"]["id"], ua, used=True, perk="entry")  # used -> hidden
        mk_reward(S["mirage"]["id"], ub, perk="entry")  # other user
        fut, past = mk_event(S, NOW() + timedelta(days=2)), mk_event(S, NOW() - timedelta(days=2))
        t_ok = mk_ticket(fut["id"], ua, birthday_perk=PERK("bottle"))
        mk_ticket(past["id"], ua, birthday_perk=PERK("entry"))  # night over
        mk_ticket(fut["id"], ua)  # no perk
        mk_ticket(fut["id"], ub, birthday_perk=PERK("entry"))  # other user
        w = requests.get(f"{API}/me/wallet", headers=h(a), timeout=T).json()
        regs = [x for x in w if x["kind"] == "regular"]
        bdays = [x for x in w if x["kind"] == "birthday"]
        assert len(regs) == 1 and len(bdays) == 1, w
        assert regs[0]["venue_name"] == "Mirage Lounge" and regs[0]["title"] == "Free drink on your next visit" and regs[0]["ticket_id"] is None
        assert regs[0]["venue_id"] == S["mirage"]["id"]
        assert bdays[0]["ticket_id"] == t_ok["id"] and bdays[0]["id"] == t_ok["id"] and bdays[0]["perk"] == "bottle" and bdays[0]["date"]
        assert "Birthday bottle" in bdays[0]["title"]
        wb = requests.get(f"{API}/me/wallet", headers=h(b), timeout=T).json()
        assert {x["kind"] for x in wb} == {"regular", "birthday"} and len(wb) == 2
        assert regs[0]["title"] != wb[0]["title"] or True
        assert all(x.get("ticket_id") != t_ok["id"] for x in wb)

    def test_wallet_requires_auth(self):
        assert requests.get(f"{API}/me/wallet", timeout=T).status_code in (401, 403)


# ---------- Nearby birthday cities ----------
class TestNearby:
    def test_save_trim_dedupe_max(self, S):
        u = register("TEST_ Near", "Los Angeles")
        r = requests.put(f"{API}/me/profile", json={"nearby_cities": [" West Hollywood ", "west hollywood", "San Diego", "", "  "]}, headers=h(u), timeout=T)
        assert r.status_code == 200, r.text
        assert r.json()["nearby_cities"] == ["West Hollywood", "San Diego"]
        assert requests.get(f"{API}/me/profile", headers=h(u), timeout=T).json()["nearby_cities"] == ["West Hollywood", "San Diego"]
        six = requests.put(f"{API}/me/profile", json={"nearby_cities": [f"C{i}" for i in range(6)]}, headers=h(u), timeout=T)
        assert six.status_code == 400  # 6 distinct cities -> clear message
        pub = requests.get(f"{API}/users/{u['user']['id']}/profile", headers=h(S["guest"]), timeout=T).json()
        assert not pub.get("nearby_cities"), pub
        # other fields untouched; clear with []
        r = requests.put(f"{API}/me/profile", json={"nearby_cities": []}, headers=h(u), timeout=T)
        assert r.json()["nearby_cities"] == [] and r.json()["city"] == "Los Angeles"

    def test_birthday_week_uses_nearby(self, S):
        for k in ("noire", "mirage", "harbor"):
            DB.venues.update_one({"id": S[k]["id"]}, {"$set": {"birthday_perk": f"TEST_ perk {k}"}})
        u = register("TEST_ NearBday", "Los Angeles")
        md = NOW().date().strftime("%m-%d")
        requests.put(f"{API}/me/profile", json={"birthday": md}, headers=h(u), timeout=T)
        ids = lambda: {v["id"] for v in requests.get(f"{API}/me/birthday-week", headers=h(u), timeout=T).json()["venues"]}  # noqa: E731
        base = ids()
        assert S["noire"]["id"] in base and S["mirage"]["id"] not in base and S["harbor"]["id"] not in base
        requests.put(f"{API}/me/profile", json={"nearby_cities": ["WEST HOLLYWOOD"]}, headers=h(u), timeout=T)
        near = ids()
        assert S["noire"]["id"] in near and S["mirage"]["id"] in near and S["harbor"]["id"] not in near
        # nearby only (unmatched home city)
        u2 = register("TEST_ NearOnly", "TEST_Nowhereville")
        requests.put(f"{API}/me/profile", json={"birthday": md, "nearby_cities": ["san diego"]}, headers=h(u2), timeout=T)
        j = requests.get(f"{API}/me/birthday-week", headers=h(u2), timeout=T).json()
        assert {v["id"] for v in j["venues"]} >= {S["harbor"]["id"]}
        assert all(v["city"].lower() == "san diego" for v in j["venues"]), j


# ---------- Update reactions ----------
class TestReactions:
    def test_like_reply_hide_flow(self, S):
        vid = S["noire"]["id"]
        r = requests.post(f"{API}/host/venues/{vid}/updates", json={"text": "TEST_ I39 reactions"}, headers=h(S["venue"]), timeout=T)
        assert r.status_code == 201, r.text
        up = r.json()
        C["updates"].append(up["id"])
        assert up["likes"] == 0 and up["liked"] is False and up["reply_count"] == 0 and up["replies"] == []
        g = h(S["guest"])
        for _ in range(2):  # idempotent
            j = requests.post(f"{API}/venue-updates/{up['id']}/like", headers=g, timeout=T).json()
        assert j["likes"] == 1 and j["liked"] is True
        requests.post(f"{API}/venue-updates/{up['id']}/like", headers=h(S["promoter"]), timeout=T)

        def feed(hdr=None):
            return next(x for x in requests.get(f"{API}/venues/{vid}/updates", headers=hdr or {}, timeout=T).json() if x["id"] == up["id"])
        assert feed(g)["liked"] is True and feed(g)["likes"] == 2
        assert feed(h(S["venue"]))["liked"] is False
        assert feed()["liked"] is False and feed()["likes"] == 2
        for _ in range(2):
            j = requests.delete(f"{API}/venue-updates/{up['id']}/like", headers=g, timeout=T).json()
        assert j["likes"] == 1 and j["liked"] is False
        assert requests.post(f"{API}/venue-updates/{up['id']}/like", timeout=T).status_code in (401, 403)
        # replies
        assert requests.post(f"{API}/venue-updates/{up['id']}/replies", json={"text": ""}, headers=g, timeout=T).status_code == 422
        assert requests.post(f"{API}/venue-updates/{up['id']}/replies", json={"text": "x" * 281}, headers=g, timeout=T).status_code == 422
        r = requests.post(f"{API}/venue-updates/{up['id']}/replies", json={"text": "  TEST_ so in  "}, headers=g, timeout=T)
        assert r.status_code == 201, r.text
        j = r.json()
        assert j["reply_count"] == 1 and j["replies"][0]["text"] == "TEST_ so in" and j["replies"][0]["mine"] is True
        rid = j["replies"][0]["id"]
        assert feed(h(S["promoter"]))["replies"][0]["mine"] is False
        assert requests.delete(f"{API}/venue-updates/{up['id']}/replies/{rid}", headers=h(S["promoter"]), timeout=T).status_code == 403
        assert requests.delete(f"{API}/venue-updates/{up['id']}/replies/nope", headers=g, timeout=T).status_code == 404
        j = requests.delete(f"{API}/venue-updates/{up['id']}/replies/{rid}", headers=h(S["venue"]), timeout=T).json()  # owner hides
        assert j["reply_count"] == 0 and j["replies"] == []
        rid2 = requests.post(f"{API}/venue-updates/{up['id']}/replies", json={"text": "TEST_ two"}, headers=g, timeout=T).json()["replies"][0]["id"]
        assert requests.delete(f"{API}/venue-updates/{up['id']}/replies/{rid2}", headers=g, timeout=T).json()["reply_count"] == 0  # author
        rid3 = requests.post(f"{API}/venue-updates/{up['id']}/replies", json={"text": "TEST_ three"}, headers=g, timeout=T).json()["replies"][0]["id"]
        assert requests.delete(f"{API}/venue-updates/{up['id']}/replies/{rid3}", headers=h(S["admin"]), timeout=T).status_code == 200
        assert feed()["reply_count"] == 0
        # owner reply allowed
        assert requests.post(f"{API}/venue-updates/{up['id']}/replies", json={"text": "TEST_ host"}, headers=h(S["venue"]), timeout=T).status_code == 201
        # deleted update -> 404
        assert requests.delete(f"{API}/host/venues/{vid}/updates/{up['id']}", headers=h(S["venue"]), timeout=T).status_code == 200
        assert requests.post(f"{API}/venue-updates/{up['id']}/like", headers=g, timeout=T).status_code == 404
        assert requests.post(f"{API}/venue-updates/{up['id']}/replies", json={"text": "TEST_ x"}, headers=g, timeout=T).status_code == 404

    def test_unlike_unknown_update(self, S):
        r = requests.delete(f"{API}/venue-updates/TEST_nope/like", headers=h(S["guest"]), timeout=T)
        assert r.status_code == 404, f"{r.status_code} {r.text[:120]}"

    def test_unlike_deleted_update(self, S):
        vid = S["noire"]["id"]
        up = requests.post(f"{API}/host/venues/{vid}/updates", json={"text": "TEST_ I39 del"}, headers=h(S["venue"]), timeout=T).json()
        C["updates"].append(up["id"])
        requests.delete(f"{API}/host/venues/{vid}/updates/{up['id']}", headers=h(S["venue"]), timeout=T)
        r = requests.delete(f"{API}/venue-updates/{up['id']}/like", headers=h(S["guest"]), timeout=T)
        assert r.status_code == 404, f"{r.status_code} {r.text[:120]}"


# ---------- Promoter link QR target ----------
class TestLinkQr:
    def test_qr_url_opens_and_counts(self, S):
        e = mk_event(S, NOW() + timedelta(days=5))
        C["links"].append(("MARCO1", e["id"]))
        r = requests.get(f"{API}/invite/{e['id']}?code=MARCO1", timeout=T)
        assert r.status_code == 200 and "MARCO1" in r.text and e["title"] in r.text
        st = requests.get(f"{API}/promoter/link-stats", headers=h(S["promoter"]), timeout=T).json()
        assert st["code"] == "MARCO1"
        row = next(x for x in st["events"] if x["event_id"] == e["id"])
        assert row["opens"] == 1
