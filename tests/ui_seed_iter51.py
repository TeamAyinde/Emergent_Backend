"""Iter51 UI seed: TEST_ owner (restaurant venue + owns Pierre Hermé), paid pickup, past confirmed Bestia dinner, upcoming TEST_ table booking. 'seed' | 'clean'."""
import json
import sys
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, "/app/backend/tests")
import requests  # noqa: E402
from test_nocturne_iter49_dining_grade_pickup import API, DB, T, h, login  # noqa: E402

STATE = "/tmp/ui_seed_iter51.json"
LA = ZoneInfo("America/Los_Angeles")

if sys.argv[1] == "seed":
    started = datetime.now(timezone.utc)
    oem = f"test_{uuid.uuid4().hex[:6]}@example.com"
    r = requests.post(f"{API}/auth/register", json={"email": oem, "password": "TestPass123!", "full_name": "TEST_Owner51", "role": "venue_owner"}, timeout=T).json()
    oid, otok = r["user"]["id"], {"access_token": r["access_token"]}
    v = requests.post(f"{API}/host/venues", headers=h(otok), json={"name": f"TEST_Resto51_{uuid.uuid4().hex[:4]}", "city": "Los Angeles", "category": "Restaurant",
                      "image_url": "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"}, timeout=T).json()
    ph = DB.partners.find_one({"name": "Pierre Hermé"}, {"_id": 0})
    DB.partners.update_one({"id": ph["id"]}, {"$set": {"owner_id": oid}})
    g = login("guest@nocturne.app", "GuestPass123!")
    D = (datetime.now(LA).date() + timedelta(days=3)).isoformat()
    o = requests.post(f"{API}/partners/{ph['id']}/pickup", headers=h(g), json={"date": D, "time": "15:30", "lines": [{"item_id": "m0", "qty": 1}]}, timeout=T).json()
    DB.pickups.update_one({"id": o["id"]}, {"$set": {"status": "requested", "paid": True, "payment_session": "cs_test_TEST_ui51", "paid_at": started}})
    bestia = DB.venues.find_one({"name": "Bestia"}, {"_id": 0, "id": 1})
    did = f"TEST_{uuid.uuid4()}"
    DB.dinners.insert_one({"id": did, "venue_id": bestia["id"], "venue_name": "Bestia", "user_id": g["user"]["id"], "guest_name": "TEST_",
                           "party": 3, "date": (datetime.now(LA).date() - timedelta(days=2)).isoformat(), "time": "19:30", "status": "confirmed", "created_at": started})
    tid = f"TEST_{uuid.uuid4()}"
    DB.table_bookings.insert_one({"id": tid, "event_id": "TEST_noevent", "event_title": "TEST_ Party", "venue_name": "TEST_ Club", "table_id": "T9", "section": "VIP",
                                  "event_date": datetime.combine(date.fromisoformat(D), dtime(22, 0), tzinfo=LA).astimezone(timezone.utc),
                                  "user_id": g["user"]["id"], "user_name": "TEST_", "party_size": 4, "min_spend": 0, "platform_fee": 0, "total": 0,
                                  "status": "confirmed", "created_at": started})
    st = {"owner_email": oem, "oid": oid, "vid": v["id"], "pickup": o["id"], "pid": ph["id"], "did": did, "tid": tid, "bestia": bestia["id"], "menu": ph["menu"],
          "started": started.isoformat(), "guest_id": g["user"]["id"]}
    json.dump(st, open(STATE, "w"))
    print(json.dumps(st))
else:
    s = json.load(open(STATE))
    started = datetime.fromisoformat(s["started"])
    for o in DB.pickups.find({"user_id": s["guest_id"], "created_at": {"$gte": started}}):
        if o["status"] not in ("cancelled", "refunded"):
            DB.pickup_slots.update_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
        DB.payment_transactions.delete_many({"user_id": s["guest_id"], "kind": "pickup", "payload.request_id": o["id"], "fulfilled": False})
        DB.pickups.delete_one({"id": o["id"]})
        if not DB.pickups.find_one({"partner_id": o["partner_id"], "date": o["date"], "time": o["time"]}):
            DB.pickup_slots.delete_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": 0})
    for d in DB.dinners.find({"user_id": s["guest_id"], "venue_id": s["bestia"], "created_at": {"$gte": started}}):
        if d["status"] in ("requested", "confirmed") and d["id"] != s["did"]:
            DB.dinner_slots.update_one({"_id": f"{d['venue_id']}|{d['date']}|{d['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
        DB.dinner_slots.delete_one({"_id": f"{d['venue_id']}|{d['date']}|{d['time']}", "n": 0})
        DB.dinners.delete_one({"id": d["id"]})
    DB.partners.update_one({"id": s["pid"], "owner_id": s["oid"]}, {"$unset": {"owner_id": ""}, "$set": {"menu": s["menu"]}})
    DB.table_bookings.delete_one({"id": s["tid"]})
    DB.dinners.delete_many({"venue_id": s["vid"], "user_id": s["guest_id"], "created_at": {"$gte": started}})
    DB.dinner_slots.delete_many({"_id": {"$regex": f"^{s['vid']}\\|"}})
    DB.venues.delete_one({"id": s["vid"], "name": {"$regex": "^TEST_"}})
    DB.users.delete_one({"id": s["oid"], "full_name": {"$regex": "^TEST_"}})
    print("cleaned")
