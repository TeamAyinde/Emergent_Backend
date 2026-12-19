"""Iter51: pickup refunds (owner one-tap), owner dinner settings & slot capacity, rebook last dinner, party boxes for a club table night."""
import os
import subprocess
import sys
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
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
TODAY = datetime.now(LA).date()
D = (TODAY + timedelta(days=5)).isoformat()   # pickup / table night
DD = (TODAY + timedelta(days=6)).isoformat()  # dinner night
SHOP = "Dominique Ansel Bakery"
C = {"pickups": [], "dinners": [], "users": [], "venues": [], "tx": [], "tables": []}


def dining():
    sys.path.insert(0, "/app/backend")
    import server  # noqa: F401
    import routes.dining as dn
    return dn


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(name, owner=False):
    em = f"test_{uuid.uuid4().hex[:8]}@example.com"
    r = requests.post(f"{API}/auth/register", json={"email": em, "password": "TestPass123!", "full_name": name, **({"role": "venue_owner"} if owner else {})}, timeout=T)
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
    return register("TEST_ShopOwner51", owner=True)


@pytest.fixture(scope="module")
def owner2():
    return register("TEST_ShopOwner51b", owner=True)


@pytest.fixture(scope="module")
def other():
    return register("TEST_Guest51")


@pytest.fixture(scope="module")
def shop(admin, owner):
    p = DB.partners.find_one({"name": SHOP}, {"_id": 0})
    assert p and p.get("menu")
    r = requests.post(f"{API}/admin/partners/{p['id']}/owner", headers=h(admin), json={"email": owner["email"]}, timeout=T)
    assert r.status_code == 200, r.text
    yield p
    upd = {"$set": {"menu": p["menu"], "owner_id": p["owner_id"]}} if p.get("owner_id") else {"$set": {"menu": p["menu"]}, "$unset": {"owner_id": ""}}
    DB.partners.update_one({"id": p["id"]}, upd)


@pytest.fixture(scope="module")
def venue(host):
    r = requests.post(f"{API}/host/venues", headers=h(host), json={"name": f"TEST_Dinner51_{uuid.uuid4().hex[:6]}", "city": "Los Angeles", "category": "Restaurant",
                      "image_url": "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"}, timeout=T)
    assert r.status_code == 201, r.text
    C["venues"].append(r.json()["id"])
    return r.json()["id"]


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    for oid in C["pickups"]:
        o = DB.pickups.find_one({"id": oid})
        if o:
            if o["status"] not in ("cancelled", "refunded"):
                DB.pickup_slots.update_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
            DB.pickups.delete_one({"id": oid})
            if not DB.pickups.find_one({"partner_id": o["partner_id"], "date": o["date"], "time": o["time"]}):
                DB.pickup_slots.delete_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": 0})
    for did in C["dinners"]:
        d = DB.dinners.find_one({"id": did})
        if d and d.get("status") in ("requested", "confirmed"):  # iter51: release the per-slot table counter
            DB.dinner_slots.update_one({"_id": f"{d['venue_id']}|{d['date']}|{d['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
        DB.dinners.delete_one({"id": did})
        if d and not DB.dinners.find_one({"venue_id": d["venue_id"], "date": d["date"], "time": d["time"]}):
            DB.dinner_slots.delete_one({"_id": f"{d['venue_id']}|{d['date']}|{d['time']}", "n": 0})
    for vid in C["venues"]:
        DB.dinner_slots.delete_many({"_id": {"$regex": f"^{vid}\\|"}})
        DB.venues.delete_one({"id": vid, "name": {"$regex": "^TEST_"}})
    for sid in C["tx"]:
        DB.payment_transactions.delete_one({"session_id": sid})
    for tid in C["tables"]:
        DB.table_bookings.delete_one({"id": tid})
    for uid in C["users"]:
        DB.users.delete_one({"id": uid, "full_name": {"$regex": "^TEST_"}})


def item(p, box=False):
    return next(m for m in p["menu"] if bool(m.get("party_box")) == box)


def order(user, pid, lines, time="11:00", date_=D, **kw):
    r = requests.post(f"{API}/partners/{pid}/pickup", headers=h(user), json={"date": date_, "time": time, "lines": lines, **kw}, timeout=T)
    if r.status_code == 201:
        C["pickups"].append(r.json()["id"])
    return r


def paid_order(user, p, time):
    o = order(user, p["id"], [{"item_id": item(p)["id"], "qty": 1}], time=time)
    assert o.status_code == 201, o.text
    sid = f"cs_test_TEST_{uuid.uuid4().hex[:10]}"
    DB.payment_transactions.insert_one({"session_id": sid, "kind": "pickup", "payload": {"request_id": o.json()["id"]}, "TEST": True})
    C["tx"].append(sid)
    # pay_pickup in its own process (motor is bound to the first event loop; other modules close theirs)
    out = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "_pay_pickup_helper.py"), o.json()["id"], sid], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-500:]
    return o.json()["id"], sid


def slot_n(pid, t):
    return (DB.pickup_slots.find_one({"_id": f"{pid}|{D}|{t}"}) or {}).get("n", 0)


# ---------- Pickup refunds ----------
class TestRefund:
    def test_unpaid_refund_404(self, guest, owner, shop):
        o = order(guest, shop["id"], [{"item_id": item(shop)["id"], "qty": 1}], time="12:00")
        assert o.status_code == 201 and o.json()["status"] == "pending_payment"
        r = requests.post(f"{API}/host/pickups/{o.json()['id']}/refund", headers=h(owner), json={}, timeout=T)
        assert r.status_code == 404

    def test_refund_scope_and_flow(self, guest, owner, owner2, shop):
        oid, sid = paid_order(guest, shop, "12:30")
        assert DB.pickups.find_one({"id": oid})["paid"] is True
        n0 = slot_n(shop["id"], "12:30")
        assert requests.post(f"{API}/host/pickups/{oid}/refund", headers=h(owner2), json={}, timeout=T).status_code == 404
        assert requests.post(f"{API}/host/pickups/{oid}/refund", headers=h(guest), json={}, timeout=T).status_code == 403
        r = requests.post(f"{API}/host/pickups/{oid}/refund", headers=h(owner), json={"reason": "TEST_ sold out"}, timeout=T)
        assert r.status_code == 200, r.text
        assert r.json() == {"id": oid, "refund_status": "refund_pending"}
        o = DB.pickups.find_one({"id": oid})
        assert o["status"] == "refunded" and o["refund_status"] == "refund_pending" and o["refund_reason"] == "TEST_ sold out"
        assert DB.payment_transactions.find_one({"session_id": sid})["needs_refund"] is True
        assert slot_n(shop["id"], "12:30") == n0 - 1
        assert requests.post(f"{API}/host/pickups/{oid}/refund", headers=h(owner), json={}, timeout=T).status_code == 404

    def test_refunded_slot_shows_free_in_pickup_slots(self, shop):
        # counter is freed; the public slot list should agree
        full = {x["time"]: x["left"] for x in requests.get(f"{API}/partners/{shop['id']}/pickup-slots", params={"date": D}, timeout=T).json()}
        assert full["12:30"] == 6, f"refunded order still counted as taken: left={full['12:30']}"

    def test_admin_refund_ready_and_picked_up_blocked(self, guest, owner, admin, shop):
        oid, _ = paid_order(guest, shop, "13:00")
        assert requests.post(f"{API}/host/pickups/{oid}/status", headers=h(owner), json={"status": "ready"}, timeout=T).status_code == 200
        r = requests.post(f"{API}/host/pickups/{oid}/refund", headers=h(admin), json={}, timeout=T)
        assert r.status_code == 200 and DB.pickups.find_one({"id": oid})["refund_reason"] == "Sold out"
        oid2, _ = paid_order(guest, shop, "13:30")
        assert requests.post(f"{API}/host/pickups/{oid2}/status", headers=h(owner), json={"status": "picked_up"}, timeout=T).status_code == 200
        assert requests.post(f"{API}/host/pickups/{oid2}/refund", headers=h(owner), json={}, timeout=T).status_code == 404


# ---------- Owner dinner settings ----------
class TestDinnerSettings:
    def test_defaults(self, venue):
        r = requests.get(f"{API}/venues/{venue}/dinner-slots", params={"date": DD}, timeout=T)
        assert r.status_code == 200
        j = r.json()
        assert j["settings"] == {"open": "17:00", "close": "22:00", "max_tables": 6}
        assert [s["time"] for s in j["slots"]][0] == "17:00" and j["slots"][-1]["time"] == "22:00" and len(j["slots"]) == 11
        assert all(s["left"] == 6 for s in j["slots"])

    def test_put_auth_and_validation(self, venue, host, owner, guest):
        url = f"{API}/host/venues/{venue}/dinner-settings"
        assert requests.put(url, headers=h(owner), json={"open": "18:00", "close": "20:00", "max_tables": 1}, timeout=T).status_code == 403
        assert requests.put(url, headers=h(guest), json={"open": "18:00", "close": "20:00", "max_tables": 1}, timeout=T).status_code == 403
        assert requests.put(url, headers=h(host), json={"open": "18:15", "close": "20:00", "max_tables": 1}, timeout=T).status_code == 400
        assert requests.put(url, headers=h(host), json={"open": "20:00", "close": "18:00", "max_tables": 1}, timeout=T).status_code == 400
        assert requests.put(url, headers=h(host), json={"open": "25:00", "close": "20:00", "max_tables": 1}, timeout=T).status_code == 400
        assert requests.put(url, headers=h(host), json={"open": "18:00", "close": "20:00", "max_tables": 0}, timeout=T).status_code == 422
        r = requests.put(url, headers=h(host), json={"open": "18:00", "close": "20:00", "max_tables": 1}, timeout=T)
        assert r.status_code == 200 and {k: r.json()[k] for k in ("open", "close", "max_tables")} == {"open": "18:00", "close": "20:00", "max_tables": 1}
        j = requests.get(f"{API}/venues/{venue}/dinner-slots", params={"date": DD}, timeout=T).json()
        assert [s["time"] for s in j["slots"]] == ["18:00", "18:30", "19:00", "19:30", "20:00"]

    def test_capacity_and_freeing(self, venue, host, guest, other):
        url = f"{API}/venues/{venue}/dinner"
        for t in ("17:30", "20:30"):
            assert requests.post(url, headers=h(guest), json={"date": DD, "time": t, "party": 2}, timeout=T).status_code == 400
        r = requests.post(url, headers=h(guest), json={"date": DD, "time": "18:00", "party": 2}, timeout=T)
        assert r.status_code == 201, r.text
        C["dinners"].append(r.json()["id"])
        r2 = requests.post(url, headers=h(other), json={"date": DD, "time": "18:00", "party": 2}, timeout=T)
        assert r2.status_code == 409
        left = {s["time"]: s["left"] for s in requests.get(f"{API}/venues/{venue}/dinner-slots", params={"date": DD}, timeout=T).json()["slots"]}
        assert left["18:00"] == 0 and left["18:30"] == 1
        assert requests.post(f"{API}/me/dinners/{r.json()['id']}/cancel", headers=h(guest), timeout=T).status_code == 200
        r3 = requests.post(url, headers=h(other), json={"date": DD, "time": "18:00", "party": 2}, timeout=T)
        assert r3.status_code == 201, r3.text
        C["dinners"].append(r3.json()["id"])
        assert requests.post(f"{API}/host/dinners/{r3.json()['id']}/status", headers=h(host), json={"status": "declined"}, timeout=T).status_code == 200
        r4 = requests.post(url, headers=h(guest), json={"date": DD, "time": "18:00", "party": 2}, timeout=T)
        assert r4.status_code == 201, r4.text
        C["dinners"].append(r4.json()["id"])
        requests.post(f"{API}/me/dinners/{r4.json()['id']}/cancel", headers=h(guest), timeout=T)


    def test_bad_event_does_not_consume_slot(self, venue, guest):
        url = f"{API}/venues/{venue}/dinner"
        r = requests.post(url, headers=h(guest), json={"date": DD, "time": "19:00", "party": 2, "event_id": "TEST_nope"}, timeout=T)
        assert r.status_code == 404
        n = (DB.dinner_slots.find_one({"_id": f"{venue}|{DD}|19:00"}) or {}).get("n", 0)
        assert n == 0, f"dinner slot counter leaked on 404 Party not found (n={n})"


# ---------- Rebook ----------
class TestRebook:
    def _past(self, venue, user_id, days_ago, t="19:00"):
        did = str(uuid.uuid4())
        DB.dinners.insert_one({"id": did, "venue_id": venue, "venue_name": "TEST_", "owner_id": None, "user_id": user_id, "guest_name": "TEST_",
                               "date": (TODAY - timedelta(days=days_ago)).isoformat(), "time": t, "party": 4, "note": None, "status": "confirmed",
                               "created_at": datetime.now(timezone.utc)})
        C["dinners"].append(did)
        return did

    def test_rebook_flow(self, venue, guest, other):
        gid = DB.users.find_one({"email": "guest@nocturne.app"})["id"]
        did = self._past(venue, gid, 3)
        assert requests.post(f"{API}/me/dinners/{did}/rebook", headers=h(other), timeout=T).status_code == 404
        exp = (TODAY - timedelta(days=3) + timedelta(days=7)).isoformat()
        # fill the slot first → 409
        f = requests.post(f"{API}/venues/{venue}/dinner", headers=h(other), json={"date": exp, "time": "19:00", "party": 2}, timeout=T)
        assert f.status_code == 201, f.text
        C["dinners"].append(f.json()["id"])
        assert requests.post(f"{API}/me/dinners/{did}/rebook", headers=h(guest), timeout=T).status_code == 409
        requests.post(f"{API}/me/dinners/{f.json()['id']}/cancel", headers=h(other), timeout=T)
        r = requests.post(f"{API}/me/dinners/{did}/rebook", headers=h(guest), timeout=T)
        assert r.status_code == 201, r.text
        j = r.json()
        C["dinners"].append(j["id"])
        assert (j["venue_id"], j["date"], j["time"], j["party"]) == (venue, exp, "19:00", 4)
        assert date.fromisoformat(j["date"]).weekday() == (TODAY - timedelta(days=3)).weekday()
        requests.post(f"{API}/me/dinners/{j['id']}/cancel", headers=h(guest), timeout=T)

    def test_rebook_rolls_forward(self, venue, guest):
        gid = DB.users.find_one({"email": "guest@nocturne.app"})["id"]
        did = self._past(venue, gid, 30, t="18:30")
        r = requests.post(f"{API}/me/dinners/{did}/rebook", headers=h(guest), timeout=T)
        assert r.status_code == 201, r.text
        C["dinners"].append(r.json()["id"])
        nd = date.fromisoformat(r.json()["date"])
        assert TODAY < nd <= TODAY + timedelta(days=7) and (nd - (TODAY - timedelta(days=30))).days % 7 == 0
        requests.post(f"{API}/me/dinners/{r.json()['id']}/cancel", headers=h(guest), timeout=T)


# ---------- Party boxes ----------
@pytest.fixture(scope="module")
def table():
    gid = DB.users.find_one({"email": "guest@nocturne.app"})["id"]
    ev_at = datetime.combine(date.fromisoformat(D), dtime(22, 0), tzinfo=LA).astimezone(timezone.utc)
    tid = f"TEST_{uuid.uuid4()}"
    DB.table_bookings.insert_one({"id": tid, "event_id": "TEST_noevent", "event_title": "TEST_ Party", "event_date": ev_at, "venue_name": "TEST_ Club",
                                  "table_id": "T9", "section": "VIP", "user_id": gid, "user_name": "TEST_", "party_size": 4, "min_spend": 0,
                                  "platform_fee": 0, "total": 0, "status": "confirmed", "created_at": datetime.now(timezone.utc)})
    C["tables"].append(tid)
    return tid


class TestPartyBoxes:
    def test_list_boxes(self, guest, other, table):
        r = requests.get(f"{API}/party-boxes", params={"table_booking_id": table}, headers=h(guest), timeout=T)
        assert r.status_code == 200, r.text
        assert len(r.json()) >= 6 and all(b["item"]["party_box"] is True for b in r.json())
        assert requests.get(f"{API}/party-boxes", params={"table_booking_id": table}, headers=h(other), timeout=T).status_code == 404

    def test_order_rules(self, guest, other, shop, table):
        box, plain = item(shop, True), item(shop)
        assert order(other, shop["id"], [{"item_id": box["id"], "qty": 1}], table_booking_id=table).status_code == 404
        wrong = (date.fromisoformat(D) + timedelta(days=1)).isoformat()
        assert order(guest, shop["id"], [{"item_id": box["id"], "qty": 1}], date_=wrong, table_booking_id=table).status_code == 400
        assert order(guest, shop["id"], [{"item_id": plain["id"], "qty": 1}], table_booking_id=table).status_code == 400
        r = order(guest, shop["id"], [{"item_id": box["id"], "qty": 1}], time="17:00", table_booking_id=table)
        assert r.status_code == 201, r.text
        j = r.json()
        assert j["status"] == "pending_payment" and j["table_booking_id"] == table and "table T9" in j["table_note"]
        assert requests.post(f"{API}/me/pickups/{j['id']}/cancel", headers=h(guest), timeout=T).status_code == 200

    def test_menu_put_keeps_party_box(self, owner, shop):
        items = [{"id": m["id"], "name": m["name"], "price": m["price"], "party_box": bool(m.get("party_box"))} for m in shop["menu"]]
        items[0]["party_box"] = True
        r = requests.put(f"{API}/host/shops/{shop['id']}/menu", headers=h(owner), json={"items": items}, timeout=T)
        assert r.status_code == 200
        saved = DB.partners.find_one({"id": shop["id"]})["menu"]
        assert saved[0]["party_box"] is True and saved[-1]["party_box"] is True and saved[1]["party_box"] is False
