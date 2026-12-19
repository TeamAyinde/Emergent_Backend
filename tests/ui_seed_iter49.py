"""Iter49 UI seed: TEST_ admin user, TEST_ pending-grade restaurant, TEST_ dinner request. Run with 'seed' or 'clean'."""
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "/app/backend/tests")
import requests  # noqa: E402
from test_nocturne_iter49_dining_grade_pickup import API, DB, T, h, login  # noqa: E402

STATE = "/tmp/ui_seed_iter49.json"
if sys.argv[1] == "seed":
    em = f"test_admin_{uuid.uuid4().hex[:6]}@example.com"
    r = requests.post(f"{API}/auth/register", json={"email": em, "password": "TestAdmin123!", "full_name": "TEST_Admin"}, timeout=T)
    uid = r.json()["user"]["id"]
    DB.users.update_one({"id": uid}, {"$set": {"role": "admin"}})
    host = login("venue@nocturne.app", "VenuePass123!")
    g = login("guest@nocturne.app", "GuestPass123!")
    vids = []
    for n in ("TEST_GradeUI_A", "TEST_GradeUI_B"):
        v = requests.post(f"{API}/host/venues", headers=h(host), json={"name": n, "city": "Los Angeles", "category": "Restaurant",
                          "image_url": "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"}, timeout=T).json()
        requests.put(f"{API}/host/venues/{v['id']}/info", headers=h(host), json={"health_grade": "A"}, timeout=T)
        vids.append(v["id"])
    D = (datetime.now(timezone.utc).date() + timedelta(days=6)).isoformat()
    dids = [requests.post(f"{API}/venues/{vids[0]}/dinner", headers=h(g), json={"date": D, "time": "20:00", "party": 5, "note": "TEST_ ui"}, timeout=T).json()["id"],
            requests.post(f"{API}/venues/{vids[1]}/dinner", headers=h(g), json={"date": D, "time": "21:00", "party": 3}, timeout=T).json()["id"]]
    json.dump({"admin_email": em, "uid": uid, "vids": vids, "dids": dids}, open(STATE, "w"))
    print(json.dumps({"admin_email": em, "vids": vids, "dids": dids}))
else:
    s = json.load(open(STATE))
    for vid in s["vids"]:
        DB.venues.delete_one({"id": vid, "name": {"$regex": "^TEST_"}})
    for d in s["dids"]:
        DB.dinners.delete_one({"id": d})
    DB.users.delete_one({"id": s["uid"], "full_name": "TEST_Admin"})
    DB.sessions.delete_many({"user_id": s["uid"]}) if "sessions" in DB.list_collection_names() else None
    print("cleaned")
