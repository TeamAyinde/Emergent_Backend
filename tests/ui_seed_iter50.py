"""Iter50 UI seed: TEST_ admin + TEST_ shop owner (known passwords), a paid Pierre Hermé pickup, a past confirmed dinner. Run 'seed' or 'clean'."""
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, "/app/backend/tests")
import requests  # noqa: E402
from test_nocturne_iter49_dining_grade_pickup import API, DB, T, h, login  # noqa: E402

STATE = "/tmp/ui_seed_iter50.json"
LA = ZoneInfo("America/Los_Angeles")


def reg(name, role=None):
    em = f"test_{uuid.uuid4().hex[:6]}@example.com"
    r = requests.post(f"{API}/auth/register", json={"email": em, "password": "TestPass123!", "full_name": name, **({"role": role} if role else {})}, timeout=T)
    return em, r.json()["user"]["id"]


if sys.argv[1] == "seed":
    started = datetime.now(timezone.utc)
    aem, aid = reg("TEST_Admin")
    DB.users.update_one({"id": aid}, {"$set": {"role": "admin"}})
    oem, oid = reg("TEST_ShopOwner", "venue_owner")
    g = login("guest@nocturne.app", "GuestPass123!")
    ph = DB.partners.find_one({"name": "Pierre Hermé"}, {"_id": 0})
    D = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    o = requests.post(f"{API}/partners/{ph['id']}/pickup", headers=h(g), json={"date": D, "time": "15:00", "lines": [{"item_id": "m0", "qty": 1}]}, timeout=T).json()
    DB.pickups.update_one({"id": o["id"]}, {"$set": {"status": "requested", "paid": True}})
    past = datetime.now(LA) - timedelta(days=1)
    bestia = DB.venues.find_one({"name": "Bestia"}, {"_id": 0, "id": 1})
    did = f"TEST_{uuid.uuid4()}"
    DB.dinners.insert_one({"id": did, "venue_id": bestia["id"], "venue_name": "Bestia", "user_id": g["user"]["id"], "guest_name": "TEST_",
                           "party": 2, "date": past.date().isoformat(), "time": "19:00", "status": "confirmed", "created_at": started})
    st = {"admin_email": aem, "aid": aid, "owner_email": oem, "oid": oid, "pickup": o["id"], "pid": ph["id"], "did": did,
          "started": started.isoformat(), "guest_id": g["user"]["id"]}
    json.dump(st, open(STATE, "w"))
    print(json.dumps({k: st[k] for k in ("admin_email", "owner_email", "pickup", "pid", "did")}))
else:
    s = json.load(open(STATE))
    started = datetime.fromisoformat(s["started"])
    shops = [p["id"] for p in DB.partners.find({"name": {"$in": ["Pierre Hermé", "Ladurée Champs-Élysées"]}}, {"id": 1})]
    for o in DB.pickups.find({"user_id": s["guest_id"], "partner_id": {"$in": shops}, "created_at": {"$gte": started}}):
        if o["status"] != "cancelled":
            DB.pickup_slots.update_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
        DB.payment_transactions.delete_many({"user_id": s["guest_id"], "kind": "pickup", "payload.request_id": o["id"], "fulfilled": False})
        DB.pickups.delete_one({"id": o["id"]})
    DB.partners.update_one({"id": s["pid"], "owner_id": s["oid"]}, {"$unset": {"owner_id": ""}})
    DB.dinners.delete_one({"id": s["did"]})
    DB.feedback.delete_one({"_id": f"dinner-{s['did']}"})
    for u in (s["aid"], s["oid"]):
        DB.users.delete_one({"id": u, "full_name": {"$regex": "^TEST_"}})
    print("cleaned")
