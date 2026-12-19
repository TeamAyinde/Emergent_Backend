"""Iter49 edge probes: concurrent pickup slot cap, concurrent dinner dup, admin grade on pending venue, past-time today."""
import concurrent.futures as cf
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "/app/backend/tests")
import requests  # noqa: E402
from test_nocturne_iter49_dining_grade_pickup import API, DB, T, h, login, partner, seed_venue, good_reviews, restaurants, C  # noqa: E402
from conftest import admin_password  # noqa: E402

g = login("guest@nocturne.app", "GuestPass123!")
host = login("venue@nocturne.app", "VenuePass123!")
adm = login("admin@nocturne.app", admin_password())
D = (datetime.now(timezone.utc).date() + timedelta(days=5)).isoformat()
p = partner("Dominique Ansel Bakery")
created = []
try:
    def order(_):
        return requests.post(f"{API}/partners/{p['id']}/pickup", headers=h(g), json={"date": D, "time": "15:00", "items": "TEST_ race"}, timeout=T)
    with cf.ThreadPoolExecutor(12) as ex:
        res = list(ex.map(order, range(12)))
    ok = [r for r in res if r.status_code == 201]
    created += [r.json()["id"] for r in ok]
    print("concurrent pickup 201s:", len(ok), "codes:", sorted(r.status_code for r in res))
    bestia = DB.venues.find_one({"name": "Bestia"})
    def din(i):
        return requests.post(f"{API}/venues/{bestia['id']}/dinner", headers=h(g), json={"date": D, "time": "19:00", "party": 2}, timeout=T)
    with cf.ThreadPoolExecutor(6) as ex:
        dres = list(ex.map(din, range(6)))
    dok = [r.json()["id"] for r in dres if r.status_code == 201]
    print("concurrent dinner 201s:", len(dok))
    # past time today
    today = datetime.now(timezone.utc).date().isoformat()
    r = requests.post(f"{API}/venues/{bestia['id']}/dinner", headers=h(g), json={"date": today, "time": "00:30", "party": 2}, timeout=T)
    print("dinner today 00:30 (past):", r.status_code)
    if r.status_code == 201:
        dok.append(r.json()["id"])
    r = requests.post(f"{API}/partners/{p['id']}/pickup", headers=h(g), json={"date": today, "time": "08:00", "items": "TEST_ past"}, timeout=T)
    print("pickup today 08:00 (past):", r.status_code)
    if r.status_code == 201:
        created.append(r.json()["id"])
    # admin sets grade on a pending venue
    vid = seed_venue(host)
    good_reviews(vid)
    requests.put(f"{API}/host/venues/{vid}/info", headers=h(host), json={"health_grade": "A"}, timeout=T)
    r = requests.put(f"{API}/host/venues/{vid}/info", headers=h(adm), json={"health_grade": "A"}, timeout=T)
    print("admin PUT A on pending venue -> grade_verified:", r.json().get("grade_verified"), "on board:", vid in restaurants()[0])
finally:
    for i in created:
        DB.pickups.delete_one({"id": i})
    for i in dok if 'dok' in dir() else []:
        DB.dinners.delete_one({"id": i})
    for vid in C["venues"]:
        DB.venues.delete_one({"id": vid, "name": {"$regex": "^TEST_"}})
    for fid in C["feedback"]:
        DB.feedback.delete_one({"id": fid})
    print("cleaned")
