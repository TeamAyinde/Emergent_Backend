"""Iteration 31 UI seed: TEST_ guest with security requests (deposit_paid + completed) and a TEST_ door event/ticket. Prints JSON."""
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
API = os.environ["EXPO_PUBLIC_BACKEND_URL"].rstrip("/") + "/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
F = "/tmp/iter31_seed.json"

if len(sys.argv) > 1 and sys.argv[1] == "cleanup":
    d = json.load(open(F))
    DB.security_requests.delete_many({"id": {"$in": d["sec"]}})
    DB.payment_transactions.delete_many({"user_id": d["uid"]})
    DB.tickets.delete_many({"id": d["tid"]})
    DB.events.delete_many({"id": {"$in": [d["eid"]] + d.get("extra_events", [])}})
    DB.users.delete_one({"id": d["uid"]})
    print("cleaned")
    sys.exit()

now = datetime.now(timezone.utc)
email = f"test_i31ui_{uuid.uuid4().hex[:6]}@nocturne.app"
u = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": "guest", "full_name": "TEST_ Door Guest",
                                               "membership_tier": "member", "marketing_opt_in": False}).json()
uid = u["user"]["id"]
DB.users.update_one({"id": uid}, {"$set": {"photo_url": "https://images.unsplash.com/photo-1494790108377-be9c29b29330?w=400",
                                           "bio": "TEST_ Loves house music", "city": "Miami", "ladies": True}})
H = {"Authorization": f"Bearer {u['access_token']}"}
v = requests.post(f"{API}/auth/login", json={"email": "venue@nocturne.app", "password": "VenuePass123!"}).json()
VH = {"Authorization": f"Bearer {v['access_token']}"}
prov = DB.venues.find_one({"category": "Private Security", "owner_id": v["user"]["id"]}, {"_id": 0})
sec = []
for status in ("deposit_paid", "completed"):
    body = {"provider_id": prov["id"], "date": (now + timedelta(days=4)).isoformat(), "location": f"TEST_ {status} St", "guards": 2, "hours": 4}
    rid = requests.post(f"{API}/security/requests", json=body, headers=H).json()["id"]
    DB.security_requests.update_one({"id": rid}, {"$set": {"status": status, "quote": {"price": 800.0, "message": None},
                                                            "deposit": {"amount": 200.0, "session_id": None, "paid_at": now}}})
    sec.append(rid)
venue = DB.venues.find_one({"owner_id": v["user"]["id"], "category": {"$ne": "Private Security"}, "id": {"$not": {"$regex": "^TEST_"}}}, {"_id": 0})
eid = f"TEST_{uuid.uuid4().hex[:10]}"
DB.events.insert_one({"id": eid, "title": "TEST_ I31 Door Night", "venue_id": venue["id"], "venue_name": venue["name"], "city": venue["city"],
                      "date": now + timedelta(hours=2), "price": 0, "tags": [], "tickets_sold": 1, "created_at": now, "min_level": "bronze",
                      "capacity": 50, "plus_one_limit": 7, "tables": [], "created_by": v["user"]["id"], "description": "TEST_",
                      "image_url": venue.get("image_url", ""), "summary_sent": True})
tid = str(uuid.uuid4())
DB.tickets.insert_one({"id": tid, "event_id": eid, "event_title": "TEST_ I31 Door Night", "event_date": now + timedelta(hours=2),
                       "venue_name": venue["name"], "user_id": uid, "promoter_id": None, "quantity": 1, "total_paid": 0.0, "credit_used": 0.0,
                       "platform_fee": 0.0, "promoter_earning": 0.0, "venue_share": 0.0, "checked_in": False, "ladies_free": True, "created_at": now})
gal = DB.venues.find_one({"gallery.1": {"$exists": True}}, {"_id": 0, "id": 1, "gallery": 1, "image_url": 1})
d = {"uid": uid, "email": email, "token": u["access_token"], "vtoken": v["access_token"], "sec": sec, "eid": eid, "tid": tid,
     "venue_id": venue["id"], "gallery_venue": gal and gal["id"], "gallery_n": gal and len({gal["image_url"], *gal["gallery"]})}
json.dump(d, open(F, "w"))
print(json.dumps({k: d[k] for k in d if "token" not in k}))
