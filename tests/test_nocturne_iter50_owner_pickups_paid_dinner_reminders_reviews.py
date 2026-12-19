"""Iter50: shop owners run their own pickups, paid menu pickups, dinner reminders (2h before), next-morning dinner reviews."""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import admin_password

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
T = 90
LA = ZoneInfo("America/Los_Angeles")
D = (datetime.now(timezone.utc).date() + timedelta(days=5)).isoformat()
C = {"pickups": [], "dinners": [], "users": [], "venues": [], "feedback": []}
SHOP = "Dominique Ansel Bakery"
LOOP = asyncio.new_event_loop()


def run(coro):
    return LOOP.run_until_complete(coro)


def dining():
    sys.path.insert(0, "/app/backend")
    import server  # noqa: E402,F401  (load the app first, as uvicorn does, to avoid circular imports)
    import routes.dining as dn  # noqa: E402
    return dn


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(name, owner=False):
    em = f"test_{uuid.uuid4().hex[:8]}@example.com"
    body = {"email": em, "password": "TestPass123!", "full_name": name, **({"role": "venue_owner"} if owner else {})}
    r = requests.post(f"{API}/auth/register", json=body, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return {**r.json(), "email": em}


@pytest.fixture(scope="module")
def guest():
    return login("guest@nocturne.app", "GuestPass123!")


@pytest.fixture(scope="module")
def host():
    return login("venue@nocturne.app", "VenuePass123!")


@pytest.fixture(scope="module")
def admin():
    return login("admin@nocturne.app", admin_password())


@pytest.fixture(scope="module")
def owner():
    return register("TEST_ShopOwner", owner=True)


@pytest.fixture(scope="module")
def owner2():
    return register("TEST_ShopOwner2", owner=True)


@pytest.fixture(scope="module")
def shop():
    p = DB.partners.find_one({"name": SHOP}, {"_id": 0})
    assert p and p.get("menu"), "seeded shop menu missing"
    yield p
    # restore partner exactly as it was (owner unset, original menu)
    if p.get("owner_id"):
        upd = {"$set": {"menu": p["menu"], "owner_id": p["owner_id"]}}
    else:
        upd = {"$set": {"menu": p["menu"]}, "$unset": {"owner_id": ""}}
    DB.partners.update_one({"id": p["id"]}, upd)


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    for oid in C["pickups"]:
        o = DB.pickups.find_one({"id": oid})
        if o:
            if o["status"] != "cancelled":
                DB.pickup_slots.update_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
            DB.pickups.delete_one({"id": oid})
    for did in C["dinners"]:
        d = DB.dinners.find_one({"id": did})
        if d and d.get("status") in ("requested", "confirmed"):  # iter51: release the per-slot table counter
            DB.dinner_slots.update_one({"_id": f"{d['venue_id']}|{d['date']}|{d['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
        DB.dinners.delete_one({"id": did})
        if d and not DB.dinners.find_one({"venue_id": d["venue_id"], "date": d["date"], "time": d["time"]}):
            DB.dinner_slots.delete_one({"_id": f"{d['venue_id']}|{d['date']}|{d['time']}", "n": 0})
    for fid in C["feedback"]:
        DB.feedback.delete_one({"_id": fid})
    for vid in C["venues"]:
        DB.venues.delete_one({"id": vid, "name": {"$regex": "^TEST_"}})
    for uid in C["users"]:
        DB.users.delete_one({"id": uid, "full_name": {"$regex": "^TEST_"}})
    LOOP.close()


def order(user, pid, lines, time="11:00", **kw):
    r = requests.post(f"{API}/partners/{pid}/pickup", headers=h(user), json={"date": D, "time": time, "lines": lines, **kw}, timeout=T)
    if r.status_code == 201:
        C["pickups"].append(r.json()["id"])
    return r


def left(pid, time):
    return {x["time"]: x["left"] for x in requests.get(f"{API}/partners/{pid}/pickup-slots", params={"date": D}, timeout=T).json()}[time]


# ---------- Menus on partners ----------
class TestMenu:
    def test_partners_return_menu(self):
        rows = {p["name"]: p for p in requests.get(f"{API}/partners", timeout=T).json()}
        for n in ("Ladurée Champs-Élysées", "Pierre Hermé", "Tartine Bakery", "Dalloyau"):
            m = rows[n].get("menu")
            assert m and len(m) == 5 and all({"id", "name", "price"} <= set(x) for x in m), (n, m)


# ---------- Paid pickup ----------
class TestPaidPickup:
    def test_server_total_and_validation(self, guest, shop):
        pid, m = shop["id"], shop["menu"]
        r = order(guest, pid, [{"item_id": m[0]["id"], "qty": 2}, {"item_id": m[1]["id"], "qty": 1}], items="IGNORED", total=0.01)
        assert r.status_code == 201, r.text
        o = r.json()
        assert o["status"] == "pending_payment" and o["paid"] is False
        assert o["total"] == round(m[0]["price"] * 2 + m[1]["price"], 2)
        assert o["items"] == f"2× {m[0]['name']}, 1× {m[1]['name']}"
        assert order(guest, pid, [{"item_id": "nope", "qty": 1}]).status_code == 400
        assert order(guest, pid, [], items="TEST_ free text").status_code == 400
        assert order(guest, pid, [{"item_id": m[0]["id"], "qty": 0}]).status_code == 422

    def test_checkout_pay_and_cancel_rules(self, guest, shop):
        pid, m = shop["id"], shop["menu"]
        o = order(guest, pid, [{"item_id": m[0]["id"], "qty": 1}], time="11:30").json()
        r = requests.post(f"{API}/payments/checkout", headers=h(guest), json={"kind": "pickup", "request_id": o["id"], "origin_url": BASE_URL}, timeout=T)
        assert r.status_code == 200, r.text
        assert r.json()["url"].startswith("https://checkout.stripe.com") and r.json()["amount"] == o["total"]
        other = register("TEST_OtherGuest")
        assert requests.post(f"{API}/payments/checkout", headers=h(other), json={"kind": "pickup", "request_id": o["id"], "origin_url": BASE_URL}, timeout=T).status_code == 400
        dn = dining()
        assert run(dn.pay_pickup({"payload": {"request_id": o["id"]}}, "cs_test")) == o["id"]
        got = DB.pickups.find_one({"id": o["id"]})
        assert got["status"] == "requested" and got["paid"] is True
        with pytest.raises(Exception):
            run(dn.pay_pickup({"payload": {"request_id": o["id"]}}, "cs_test"))
        assert requests.post(f"{API}/me/pickups/{o['id']}/cancel", headers=h(guest), timeout=T).status_code == 404
        # paid order can't be checked out again
        assert requests.post(f"{API}/payments/checkout", headers=h(guest), json={"kind": "pickup", "request_id": o["id"], "origin_url": BASE_URL}, timeout=T).status_code == 400

    def test_unpaid_release_frees_slot(self, guest, shop):
        pid, m = shop["id"], shop["menu"]
        before = left(pid, "12:00")
        o = order(guest, pid, [{"item_id": m[2]["id"], "qty": 3}], time="12:00").json()
        assert left(pid, "12:00") == before - 1
        dn = dining()
        now = datetime.now(timezone.utc)
        run(dn.release_unpaid_pickups(now + timedelta(minutes=10)))  # still within the 30-min hold
        assert DB.pickups.find_one({"id": o["id"]})["status"] == "pending_payment"
        DB.pickups.update_one({"id": o["id"]}, {"$set": {"created_at": now - timedelta(minutes=31)}})
        assert run(dn.release_unpaid_pickups(now)) >= 1
        got = DB.pickups.find_one({"id": o["id"]})
        assert got["status"] == "cancelled" and got.get("lapsed") is True
        assert left(pid, "12:00") == before
        # late payment after lapse revives the order and retakes the slot
        run(dn.pay_pickup({"payload": {"request_id": o["id"]}}, "cs_test_late"))
        assert DB.pickups.find_one({"id": o["id"]})["status"] == "requested" and left(pid, "12:00") == before - 1


# ---------- Owner pickups ----------
class TestOwnerPickups:
    def test_assign_owner(self, admin, host, guest, owner, shop):
        pid = shop["id"]
        pre = order(guest, pid, [{"item_id": shop["menu"][0]["id"], "qty": 1}], time="13:00").json()  # open order before assignment
        url = f"{API}/admin/partners/{pid}/owner"
        assert requests.post(url, headers=h(host), json={"email": owner["email"]}, timeout=T).status_code == 403
        assert requests.post(url, headers=h(admin), json={"email": "guest@nocturne.app"}, timeout=T).status_code == 400
        assert requests.post(url, headers=h(admin), json={"email": "nobody_xyz@example.com"}, timeout=T).status_code == 400
        fd = DB.partners.find_one({"kind": "fine_dining"}, {"_id": 0, "id": 1})
        if fd:
            assert requests.post(f"{API}/admin/partners/{fd['id']}/owner", headers=h(admin), json={"email": owner["email"]}, timeout=T).status_code == 404
        r = requests.post(url, headers=h(admin), json={"email": owner["email"].upper()}, timeout=T)
        assert r.status_code == 200, r.text
        assert r.json()["owner_id"] == owner["user"]["id"]
        assert DB.partners.find_one({"id": pid})["owner_id"] == owner["user"]["id"]
        assert DB.pickups.find_one({"id": pre["id"]})["owner_id"] == owner["user"]["id"]

    def test_shops_and_menu(self, owner, owner2, guest, shop):
        pid = shop["id"]
        assert any(s["id"] == pid for s in requests.get(f"{API}/host/shops", headers=h(owner), timeout=T).json())
        assert all(s["id"] != pid for s in requests.get(f"{API}/host/shops", headers=h(owner2), timeout=T).json())
        assert requests.get(f"{API}/host/shops", headers=h(guest), timeout=T).status_code == 403
        url = f"{API}/host/shops/{pid}/menu"
        items = [{"id": x["id"], "name": x["name"], "price": x["price"], "party_box": bool(x.get("party_box"))} for x in shop["menu"]]
        assert requests.put(url, headers=h(owner2), json={"items": items}, timeout=T).status_code == 403
        assert requests.put(url, headers=h(owner), json={"items": [{"name": "TEST_ cheap", "price": 0.4}]}, timeout=T).status_code == 422
        new = items + [{"name": "TEST_ Cronut", "price": 7.5}]
        r = requests.put(url, headers=h(owner), json={"items": new}, timeout=T)
        assert r.status_code == 200, r.text
        menu = r.json()["menu"]
        assert len(menu) == 6 and menu[-1]["name"] == "TEST_ Cronut" and menu[-1]["id"]
        pub = next(p for p in requests.get(f"{API}/partners", timeout=T).json() if p["id"] == pid)
        assert any(x["name"] == "TEST_ Cronut" for x in pub["menu"])

    def test_host_pickups_scope_and_status(self, owner, owner2, guest, shop):
        pid = shop["id"]
        o = order(guest, pid, [{"item_id": shop["menu"][0]["id"], "qty": 1}], time="14:00").json()
        assert o["owner_id"] == owner["user"]["id"]
        ids = lambda u: {x["id"] for x in requests.get(f"{API}/host/pickups", headers=h(u), timeout=T).json()}  # noqa: E731
        assert o["id"] not in ids(owner)  # unpaid → hidden
        run(dining().pay_pickup({"payload": {"request_id": o["id"]}}, "cs_test"))
        mine = ids(owner)
        assert o["id"] in mine and all(DB.pickups.find_one({"id": i})["partner_id"] == pid for i in mine)
        assert o["id"] not in ids(owner2)
        url = f"{API}/host/pickups/{o['id']}/status"
        assert requests.post(url, headers=h(owner2), json={"status": "ready"}, timeout=T).status_code == 404
        assert requests.post(url, headers=h(guest), json={"status": "ready"}, timeout=T).status_code == 403
        assert requests.post(url, headers=h(owner), json={"status": "ready"}, timeout=T).status_code == 200
        assert DB.pickups.find_one({"id": o["id"]})["status"] == "ready"
        assert requests.post(url, headers=h(owner), json={"status": "picked_up"}, timeout=T).status_code == 200
        assert DB.pickups.find_one({"id": o["id"]})["status"] == "picked_up"


# ---------- Dinner reminders & reviews (in-process jobs, far-future dates so real dinners are untouched) ----------
def mk_dinner(user_id, vid, when_la, status="confirmed", name="TEST_Dinner"):
    did = f"TEST_{uuid.uuid4()}"
    DB.dinners.insert_one({"id": did, "venue_id": vid, "venue_name": name, "user_id": user_id, "guest_name": "TEST_", "party": 4,
                           "date": when_la.date().isoformat(), "time": when_la.strftime("%H:%M"), "status": status,
                           "created_at": datetime.now(timezone.utc)})
    C["dinners"].append(did)
    return did


@pytest.fixture(scope="module")
def venue(host, admin):
    r = requests.post(f"{API}/host/venues", headers=h(host), json={"name": f"TEST_DinnerRev_{uuid.uuid4().hex[:6]}", "city": "Los Angeles",
                      "category": "Restaurant", "image_url": "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"}, timeout=T)
    assert r.status_code == 201, r.text
    vid = r.json()["id"]
    C["venues"].append(vid)
    r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "A", "address": "TEST_ 9 Melrose Ave, LA"}, timeout=T)
    assert r.status_code == 200, r.text
    assert requests.post(f"{API}/admin/venues/{vid}/grade", headers=h(admin), json={"approve": True}, timeout=T).status_code == 200
    return vid


class TestDinnerJobs:
    def test_reminders(self, venue, monkeypatch):
        dn = dining()
        calls = []
        monkeypatch.setattr(dn, "notify", lambda ids, title, msg, url="", key=None, kind="updates": calls.append((ids, title, msg, url, key)))
        now_la = datetime(2030, 1, 10, 18, 0, tzinfo=LA)
        uid = f"TEST_{uuid.uuid4()}"
        soon = mk_dinner(uid, venue, now_la + timedelta(minutes=90))
        late = mk_dinner(uid, venue, now_la + timedelta(hours=3))
        req = mk_dinner(uid, venue, now_la + timedelta(minutes=60), status="requested")
        cx = mk_dinner(uid, venue, now_la + timedelta(minutes=60), status="cancelled")
        past = mk_dinner(uid, venue, now_la - timedelta(minutes=10))
        now = now_la.astimezone(timezone.utc)
        run(dn.send_dinner_reminders(now))
        keys = {c[4]: c for c in calls}
        assert f"dinnerrem-{soon}" in keys
        for d in (late, req, cx, past):
            assert f"dinnerrem-{d}" not in keys
        c = keys[f"dinnerrem-{soon}"]
        assert c[0] == [uid] and "TEST_ 9 Melrose Ave, LA" in c[2] and "7:30 PM" in c[1], c
        calls.clear()
        run(dn.send_dinner_reminders(now + timedelta(minutes=5)))
        assert f"dinnerrem-{soon}" not in {c[4] for c in calls}
        # later tick picks up the 3h one once it's within 2h
        run(dn.send_dinner_reminders(now + timedelta(hours=1, minutes=30)))
        assert f"dinnerrem-{late}" in {c[4] for c in calls}

    def test_review_asks(self, venue, monkeypatch):
        dn = dining()
        calls = []
        monkeypatch.setattr(dn, "notify", lambda ids, title, msg, url="", key=None, kind="updates": calls.append((ids, title, msg, url, key)))
        base = datetime(2030, 2, 10, 20, 0, tzinfo=LA)
        uid = f"TEST_{uuid.uuid4()}"
        d1 = mk_dinner(uid, venue, base - timedelta(days=1))
        d2 = mk_dinner(uid, venue, base - timedelta(days=2))
        d3 = mk_dinner(uid, venue, base - timedelta(days=3))
        d0 = mk_dinner(uid, venue, base)
        dr = mk_dinner(uid, venue, base - timedelta(days=1), status="requested")
        early = datetime(2030, 2, 10, 9, 30, tzinfo=LA).astimezone(timezone.utc)
        assert run(dn.send_dinner_review_asks(early)) == 0 and not calls
        ten = datetime(2030, 2, 10, 10, 5, tzinfo=LA).astimezone(timezone.utc)
        run(dn.send_dinner_review_asks(ten))
        got = {c[4]: c for c in calls}
        assert f"dinnerrev-{d1}" in got and f"dinnerrev-{d2}" in got
        for d in (d3, d0, dr):
            assert f"dinnerrev-{d}" not in got
        assert got[f"dinnerrev-{d1}"][3] == f"/rate-dinner/{d1}"
        calls.clear()
        run(dn.send_dinner_review_asks(ten + timedelta(hours=1)))
        assert not [c for c in calls if c[4] in (f"dinnerrev-{d1}", f"dinnerrev-{d2}")]


class TestDinnerReview:
    def test_review_flow_and_board(self, guest, venue):
        on_board = lambda: {v["id"]: v for v in requests.get(f"{API}/venues", params={"section": "restaurants"}, timeout=T).json()}  # noqa: E731
        assert venue not in on_board()  # host-run, no reviews yet
        past = datetime.now(LA) - timedelta(days=1)
        future = datetime.now(LA) + timedelta(days=2)
        users = [guest] + [register(f"TEST_Rev{i}") for i in range(2)]
        dids = [mk_dinner(u["user"]["id"], venue, past) for u in users]
        fut = mk_dinner(guest["user"]["id"], venue, future)
        url = lambda d: f"{API}/me/dinners/{d}/review"  # noqa: E731
        assert requests.post(url(fut), headers=h(guest), json={"rating": 5}, timeout=T).status_code == 400
        assert requests.post(url(dids[1]), headers=h(guest), json={"rating": 5}, timeout=T).status_code == 404
        assert requests.post(url(dids[0]), headers=h(guest), json={"rating": 6}, timeout=T).status_code == 422
        assert requests.post(url(dids[0]), json={"rating": 5}, timeout=T).status_code == 401
        for u, d in zip(users, dids):
            r = requests.post(url(d), headers=h(u), json={"rating": 5, "comment": "TEST_ lovely"}, timeout=T)
            assert r.status_code == 200, r.text
            C["feedback"].append(f"dinner-{d}")
        assert requests.post(url(dids[0]), headers=h(guest), json={"rating": 1}, timeout=T).status_code == 409
        fb = DB.feedback.find_one({"_id": f"dinner-{dids[0]}"})
        assert fb["venue_id"] == venue and fb["rating"] == 5 and fb["comment"] == "TEST_ lovely"
        mine = {d["id"]: d for d in requests.get(f"{API}/me/dinners", headers=h(guest), timeout=T).json()}
        assert mine[dids[0]]["reviewed"] is True
        board = on_board()
        assert venue in board and board[venue]["guest_rating"] == 5.0 and board[venue]["guest_rating_count"] == 3


class TestDinnerReviewSurfaces:
    """Dinner reviews land in db.feedback without ticket_id — venue review lists must still load."""

    def test_guest_reviews_and_host_feedback_load(self, guest, host, venue):
        did = mk_dinner(guest["user"]["id"], venue, datetime.now(LA) - timedelta(days=1))
        r = requests.post(f"{API}/me/dinners/{did}/review", headers=h(guest), json={"rating": 4, "comment": "TEST_ surfaces"}, timeout=T)
        assert r.status_code == 200, r.text
        C["feedback"].append(f"dinner-{did}")
        pub = requests.get(f"{API}/venues/{venue}/guest-reviews", timeout=T)
        assert pub.status_code == 200, f"public guest-reviews: {pub.status_code} {pub.text[:120]}"
        assert any(x.get("comment") == "TEST_ surfaces" for x in pub.json()["reviews"])
        hf = requests.get(f"{API}/host/feedback", headers=h(host), timeout=T)
        assert hf.status_code == 200, f"host feedback: {hf.status_code} {hf.text[:120]}"
