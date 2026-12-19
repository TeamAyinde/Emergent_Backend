"""Iter53: business plans (Standard/Premium/VIP/Chain) — plans API, checkout, gating, venue limits, hidden listings,
plan rank/badge/fee, ticket fee, sorting, and member search by ZIP/city/state/country."""
import json
import os
import subprocess
import sys
import time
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
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
T = 90
IMG = "https://images.unsplash.com/photo-1514525253161-7a46d19cd819?w=1200&q=80"
HELPER = os.path.join(os.path.dirname(__file__), "_biz_helper53.py")
C = {"users": [], "venues": [], "events": [], "tx_users": []}
ORIGIN = BASE_URL


def _admin_pw():
    pid = subprocess.run(["pgrep", "-f", "uvicorn"], capture_output=True, text=True).stdout.split()
    for p in pid:
        try:
            env = open(f"/proc/{p}/environ", "rb").read().split(b"\0")
            for kv in env:
                if kv.startswith(b"ADMIN_PASSWORD="):
                    return kv.split(b"=", 1)[1].decode()
        except Exception:
            pass
    return None


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(role="guest"):
    em = f"test_{uuid.uuid4().hex[:8]}@example.com"
    body = {"email": em, "password": "TestPass123!", "full_name": f"TEST_{role}"}
    if role == "venue_owner":
        body.update(role="venue_owner", membership_tier="venue")
    r = requests.post(f"{API}/auth/register", json=body, timeout=T)
    assert r.status_code == 201, r.text
    uid = r.json()["user"]["id"]
    C["users"].append(uid)
    return {**r.json(), "id": uid}


def set_plan(uid, plan, status="trialing"):
    DB.users.update_one({"id": uid, "email": {"$regex": "^test_"}}, {"$set": {"biz_plan": plan, "biz_status": status}})


def helper_apply(uid, plan):
    out = subprocess.run([sys.executable, HELPER, uid, plan], capture_output=True, text=True, timeout=120)
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("JSON:")][-1]
    res = json.loads(line[5:])
    assert res["error"] is None, res


def mk_venue(u, name):
    r = requests.post(f"{API}/host/venues", headers=h(u), timeout=T,
                      json={"name": name, "city": "Los Angeles", "category": "Nightclub", "image_url": IMG, "description": "TEST venue"})
    if r.status_code == 201:
        C["venues"].append(r.json()["id"])
    return r


def mk_event(u, vid, title, price=50.0):
    r = requests.post(f"{API}/events", headers=h(u), timeout=T, json={
        "title": title, "venue_id": vid, "date": (datetime.now(timezone.utc) + timedelta(days=12)).isoformat(),
        "price": price, "image_url": IMG, "description": "TEST event"})
    if r.status_code == 201:
        C["events"].append(r.json()["id"])
    return r


@pytest.fixture(scope="module")
def admin():
    pw = _admin_pw()
    if not pw:
        pytest.skip("ADMIN_PASSWORD not found in backend env")
    return login("admin@nocturne.app", pw)


@pytest.fixture(scope="module")
def dummy_owner():
    return register("venue_owner")


@pytest.fixture(scope="module")
def clear_cache(admin, dummy_owner):
    """Clears routes.business._HIDDEN inside the backend process (admin comp endpoint calls _HIDDEN.clear())."""
    def _c():
        r = requests.post(f"{API}/admin/business/{dummy_owner['id']}/comp?on=false", headers=h(admin), timeout=T)
        assert r.status_code == 200, r.text
    return _c


@pytest.fixture(scope="module")
def guest():
    return login("guest@nocturne.app", "GuestPass123!")


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    if C["events"]:
        DB.tickets.delete_many({"event_id": {"$in": C["events"]}})
        DB.events.delete_many({"id": {"$in": C["events"]}})
    if C["venues"]:
        DB.events.delete_many({"venue_id": {"$in": C["venues"]}, "description": "TEST event"})
        DB.venues.delete_many({"id": {"$in": C["venues"]}})
    if C["users"]:
        DB.payment_transactions.delete_many({"user_id": {"$in": C["users"]}})
        DB.users.delete_many({"id": {"$in": C["users"]}, "email": {"$regex": "^test_"}})


# ---------- Plans API ----------
class TestPlans:
    def test_plans_shape(self):
        o = register("venue_owner")
        r = requests.get(f"{API}/business/plans", headers=h(o), timeout=T)
        assert r.status_code == 200, r.text
        d = r.json()
        plans = {p["key"]: p for p in d["plans"]}
        assert list(plans) == ["standard", "premium", "vip", "chain"]
        for k, price in {"standard": 99, "premium": 299, "vip": 499, "chain": 999}.items():
            assert plans[k]["price"] == price
            assert plans[k]["early_price"] == round(price * 0.7, 2)
            assert plans[k]["early_life_price"] == round(price * 0.8, 2)
            assert plans[k]["perks"]
        assert plans["standard"]["venues"] == 1 and plans["premium"]["venues"] == 3 and plans["vip"]["venues"] is None
        assert d["trial_days"] == 7 and isinstance(d["early_spots_left"], int)
        me = d["me"]
        assert me["active"] is False and me["plan"] is None and me["comp"] is False and me["trial_available"] is True

    def test_plans_requires_auth(self):
        assert requests.get(f"{API}/business/plans", timeout=T).status_code == 401

    def test_demo_owner_comp(self):
        v = login("venue@nocturne.app", "VenuePass123!")
        me = requests.get(f"{API}/business/plans", headers=h(v), timeout=T).json()["me"]
        assert me["active"] is True and me["comp"] is True


# ---------- Business checkout ----------
class TestCheckout:
    def test_owner_checkout_url(self):
        o = register("venue_owner")
        r = requests.post(f"{API}/payments/checkout", headers=h(o), timeout=T, json={"kind": "business", "plan": "premium", "origin_url": ORIGIN})
        assert r.status_code == 200, r.text
        assert r.json()["url"].startswith("https://") and "stripe" in r.json()["url"]
        tx = DB.payment_transactions.find_one({"session_id": r.json()["session_id"]})
        assert tx["kind"] == "business" and tx["payload"]["plan"] == "premium" and tx["payload"]["trial"] is True

    def test_guest_checkout_400(self, guest):
        r = requests.post(f"{API}/payments/checkout", headers=h(guest), timeout=T, json={"kind": "business", "plan": "standard", "origin_url": ORIGIN})
        assert r.status_code == 400, r.text

    def test_unknown_plan_400(self):
        o = register("venue_owner")
        r = requests.post(f"{API}/payments/checkout", headers=h(o), timeout=T, json={"kind": "business", "plan": "gold", "origin_url": ORIGIN})
        assert r.status_code == 400, r.text


# ---------- Gating + limits ----------
class TestGating:
    def test_no_plan_402(self):
        o = register("venue_owner")
        assert mk_venue(o, "TEST_NoPlan").status_code == 402
        assert mk_event(o, "nonexistent", "TEST_x").status_code == 402
        r = requests.post(f"{API}/host/events/nonexistent/duplicate", headers=h(o), json={}, timeout=T)
        assert r.status_code == 402, r.text
        r = requests.post(f"{API}/host/events/nonexistent/repeat", headers=h(o), json={"weeks": 2}, timeout=T)
        assert r.status_code == 402, r.text

    def test_venue_limits(self):
        o = register("venue_owner")
        set_plan(o["id"], "standard")
        assert mk_venue(o, "TEST_Std1").status_code == 201
        assert mk_venue(o, "TEST_Std2").status_code == 402
        set_plan(o["id"], "premium")
        assert mk_venue(o, "TEST_Pr2").status_code == 201
        assert mk_venue(o, "TEST_Pr3").status_code == 201
        assert mk_venue(o, "TEST_Pr4").status_code == 402
        set_plan(o["id"], "vip")
        assert mk_venue(o, "TEST_Vip4").status_code == 201
        assert mk_venue(o, "TEST_Vip5").status_code == 201


# ---------- Plan rank / badge / fee ----------
class TestPlanEffects:
    def test_apply_owner_plan_and_ticket_fee(self):
        o = register("venue_owner")
        set_plan(o["id"], "vip")
        r = mk_venue(o, "TEST_VipVenue")
        assert r.status_code == 201
        v = r.json()
        assert v["plan_rank"] == 2 and v["plan_badge"] == "Verified Elite"
        e = mk_event(o, v["id"], "TEST_VipEvent", 100.0)
        assert e.status_code == 201, e.text
        ev = DB.events.find_one({"id": e.json()["id"]})
        new_event_fee = ev.get("fee_pct")
        helper_apply(o["id"], "vip")
        ev = DB.events.find_one({"id": e.json()["id"]})
        assert ev["fee_pct"] == 0.10 and ev["plan_rank"] == 2
        assert DB.venues.find_one({"id": v["id"]})["fee_pct"] == 0.10
        g = register("guest")
        r = requests.post(f"{API}/payments/checkout", headers=h(g), timeout=T,
                          json={"kind": "ticket", "event_id": ev["id"], "quantity": 1, "origin_url": ORIGIN})
        assert r.status_code == 200, r.text
        tx = DB.payment_transactions.find_one({"session_id": r.json()["session_id"]})
        print("ticket tx total", tx["total"], "new event fee_pct before apply:", new_event_fee)
        assert tx["total"] == 110.0, tx["total"]
        # premium
        helper_apply(o["id"], "premium")
        ev = DB.events.find_one({"id": e.json()["id"]})
        assert ev["fee_pct"] == 0.12 and ev["plan_rank"] == 1
        assert new_event_fee == 0.10, f"event created by VIP owner has fee_pct={new_event_fee} (not inherited from plan)"

    def test_duplicated_event_keeps_plan_fee(self):
        o = register("venue_owner")
        set_plan(o["id"], "vip")
        v = mk_venue(o, "TEST_VipDup").json()
        e = mk_event(o, v["id"], "TEST_VipDupEv").json()
        helper_apply(o["id"], "vip")
        r = requests.post(f"{API}/host/events/{e['id']}/duplicate", headers=h(o), json={}, timeout=T)
        assert r.status_code == 201, r.text
        C["events"].append(r.json()["id"])
        dup = DB.events.find_one({"id": r.json()["id"]})
        assert dup.get("fee_pct") == 0.10, f"duplicated event fee_pct={dup.get('fee_pct')}"


# ---------- Hidden listings ----------
class TestHidden:
    def test_unplanned_owner_hidden(self, clear_cache):
        o = register("venue_owner")
        set_plan(o["id"], "standard")
        v = mk_venue(o, f"TEST_Hide{uuid.uuid4().hex[:4]}").json()
        e = mk_event(o, v["id"], f"TEST_HideEv{uuid.uuid4().hex[:4]}").json()
        clear_cache()
        assert v["id"] in [x["id"] for x in requests.get(f"{API}/venues", timeout=T).json()]
        assert e["id"] in [x["id"] for x in requests.get(f"{API}/events", timeout=T).json()]
        DB.users.update_one({"id": o["id"]}, {"$set": {"biz_status": "canceled"}})
        clear_cache()
        assert v["id"] not in [x["id"] for x in requests.get(f"{API}/venues", timeout=T).json()]
        assert e["id"] not in [x["id"] for x in requests.get(f"{API}/events", timeout=T).json()]
        s = requests.get(f"{API}/search", params={"q": v["name"]}, timeout=T).json()
        assert not s["venues"] and not [x for x in s["events"] if x["id"] == e["id"]]
        r = requests.get(f"{API}/search", params={"q": e["title"]}, timeout=T).json()
        assert not r["events"]

    def test_demo_and_curated_visible(self):
        vs = requests.get(f"{API}/venues", timeout=T).json()
        demo = DB.users.find_one({"email": "venue@nocturne.app"})
        demo_ids = {x["id"] for x in DB.venues.find({"owner_id": demo["id"]})}
        listed = {x["id"]: x for x in vs}
        assert demo_ids and demo_ids <= set(listed)
        assert all(listed[i]["plan_badge"] == "Verified Elite" for i in demo_ids)
        curated = [x for x in DB.venues.find({"owner_id": {"$in": [None, ""]}}, {"id": 1})]
        assert all(c["id"] in listed for c in curated)


# ---------- Sorting ----------
class TestSorting:
    def test_venues_sorted(self):
        vs = requests.get(f"{API}/venues", timeout=T).json()
        keys = [(not v["featured"], -(v.get("plan_rank") or 0), -(v.get("guest_rating") or v["rating"])) for v in vs]
        assert keys == sorted(keys)


# ---------- Search ----------
class TestSearch:
    def _s(self, **p):
        r = requests.get(f"{API}/search", params=p, timeout=T)
        assert r.status_code == 200, r.text
        return r.json()

    def test_zip_state_country_city(self):
        o = register("venue_owner")
        set_plan(o["id"], "premium")
        v = mk_venue(o, f"TEST_Zip{uuid.uuid4().hex[:4]}").json()
        r = requests.put(f"{API}/host/venues/{v['id']}/info", headers=h(o), timeout=T, json={"zip": "90069", "state": "California", "country": "USA"})
        assert r.status_code == 200 and r.json()["zip"] == "90069" and r.json()["state"] == "California" and r.json()["country"] == "USA"
        assert v["id"] in [x["id"] for x in self._s(where="90069", type="venues")["venues"]]
        assert v["id"] in [x["id"] for x in self._s(where="California", type="venues")["venues"]]
        ca = self._s(where="CA", type="venues")["venues"]
        assert v["id"] in [x["id"] for x in ca]
        assert all((x.get("state") or "").lower() in ("ca", "california") for x in ca)
        assert v["id"] in [x["id"] for x in self._s(where="USA", type="venues")["venues"]]
        la = self._s(where="Los Angeles", type="venues")["venues"]
        assert la and all("los angeles" in x["city"].lower() for x in la)
        assert not self._s(where="90210", type="venues", q=v["name"])["venues"]

    def test_luxe_paris_france(self):
        p = self._s(where="Paris", type="luxe")
        f = self._s(where="France", type="luxe")
        print("paris luxe", len(p["luxe"]), "france", len(f["luxe"]))
        assert p["luxe"] and f["luxe"]
        assert not p["venues"] and not p["events"]
        assert not self._s(where="Paris", type="all")["venues"]

    def test_type_filter_and_keyword(self):
        a = self._s(q="", where="", type="events")
        assert a["events"] and not a["venues"] and not a["luxe"]
        v = self._s(q="", where="", type="venues")
        assert v["venues"] and not v["events"]
        any_v = v["venues"][0]
        kw = self._s(q=any_v["name"][:5], type="all")
        assert any(x["id"] == any_v["id"] for x in kw["venues"])
        cat = self._s(q="Rooftop", type="venues")["venues"]
        print("rooftop matches", len(cat))

    def test_bad_type_422(self):
        assert requests.get(f"{API}/search", params={"type": "bogus"}, timeout=T).status_code == 422
