"""Iter52 probes: waitlist edge cases + tiny deposit amount (prints findings, cleans up its own data)."""
import sys
import uuid
from datetime import timedelta

sys.path.insert(0, "/app/backend/tests")
from test_nocturne_iter52_deposits_waitlist_closed_days_delivered import API, BASE_URL, C, DB, IMG, T, TODAY, h, helper, login, register, requests  # noqa

host = login("venue@nocturne.app", "VenuePass123!")
try:
    v = requests.post(f"{API}/host/venues", headers=h(host), json={"name": f"TEST_Probe52_{uuid.uuid4().hex[:6]}", "city": "Los Angeles", "category": "Restaurant", "image_url": IMG}, timeout=T).json()["id"]
    C["venues"].append(v)
    a, b = register("TEST_P52a"), register("TEST_P52b")
    d = (TODAY + timedelta(days=12)).isoformat()
    cd = (TODAY + timedelta(days=13)).isoformat()
    requests.put(f"{API}/host/venues/{v}/dinner-settings", headers=h(host), json={"max_tables": 1, "deposit_party": 4, "deposit_amount": 0.2, "closed_dates": [cd]}, timeout=T)
    w = lambda u, dd, t="19:00": requests.post(f"{API}/venues/{v}/dinner-waitlist", headers=h(u), json={"date": dd, "time": t, "party": 2}, timeout=T)
    print("join waitlist on NOT-full slot:", w(a, d, "18:00").status_code)
    print("join waitlist on CLOSED date:", w(a, cd).status_code)
    print("join waitlist on non-seating time 03:00:", w(a, d, "03:00").status_code)
    # tiny deposit -> checkout
    r = requests.post(f"{API}/venues/{v}/dinner", headers=h(b), json={"date": d, "time": "20:00", "party": 4}, timeout=T)
    C["dinners"].append(r.json().get("id"))
    print("tiny deposit reservation:", r.status_code, r.json().get("status"), r.json().get("deposit"))
    c = requests.post(f"{API}/payments/checkout", headers=h(b), json={"kind": "dinner", "request_id": r.json()["id"], "origin_url": BASE_URL}, timeout=T)
    print("checkout $0.20 deposit:", c.status_code, c.text[:160])
    # rejoin after notified: b holds 19:00, a waits, b cancels -> a notified; a misses it, slot refills, a rejoins
    r2 = requests.post(f"{API}/venues/{v}/dinner", headers=h(b), json={"date": d, "time": "19:00", "party": 2}, timeout=T)
    print("b books 19:00:", r2.status_code, r2.text[:120])
    if r2.status_code == 201:
        C["dinners"].append(r2.json()["id"])
    print("a joins 19:00:", w(a, d).json())
    if r2.status_code == 201:
        out = helper("cancel", r2.json()["id"], b["id"])
        print("notify calls:", [x["ids"] for x in out["calls"] if (x["key"] or "").startswith("waitlist-")])
    r3 = requests.post(f"{API}/venues/{v}/dinner", headers=h(b), json={"date": d, "time": "19:00", "party": 2}, timeout=T)
    print("b re-books 19:00 (slot refilled):", r3.status_code)
    if r3.status_code == 201:
        C["dinners"].append(r3.json()["id"])
    rj = w(a, d).json()
    print("a rejoins after notified ->", rj, "rows:", list(DB.dinner_waitlist.find({"venue_id": v, "user_id": a["id"], "time": "19:00"}, {"_id": 0, "notified": 1})))
finally:
    for did in C["dinners"]:
        DB.dinners.delete_one({"id": did})
    for vid in C["venues"]:
        DB.dinner_slots.delete_many({"_id": {"$regex": f"^{vid}\\|"}})
        DB.dinner_waitlist.delete_many({"venue_id": vid})
        DB.venues.delete_one({"id": vid, "name": {"$regex": "^TEST_"}})
    for uid in C["users"]:
        DB.users.delete_one({"id": uid, "full_name": {"$regex": "^TEST_"}})
    print("cleaned")
